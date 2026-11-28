"""Text-to-SQL routes (under /api/workspaces/{ws}/text2sql): semantic layer, ask / plan, history, evaluation."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..api import workspace
from ..auth import Principal, require
from ..db import MappingProject, audit, get_session, now
from . import text2sql as t2s
from .text2sql_models import (
    AskIn,
    BootstrapIn,
    CertifyIn,
    EvalIn,
    FeedbackIn,
    MeasureIn,
    MeasurePatch,
    MeasureProposal,
    PlanIn,
    T2SMeasure,
    T2SRun,
    T2STerm,
    TermIn,
    TermPatch,
)

router = APIRouter(prefix="/api", tags=["text2sql"])
BASE = "/workspaces/{ws}/text2sql"


def _project(s: Session, ws: str, pid: str) -> MappingProject:
    p = s.get(MappingProject, pid)
    if p is None or p.workspace_id != ws:
        raise HTTPException(404, "mapping project not found")
    return p


def _owned(s: Session, ws: str, model: type, oid: str, what: str) -> Any:
    row = s.get(model, oid)
    if row is None or row.workspace_id != ws:
        raise HTTPException(404, f"{what} not found")
    return row


# ── semantic layer ───────────────────────────────────────────────────────────

@router.post(BASE + "/bootstrap")
def bootstrap(body: BootstrapIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
              p: Principal = Depends(require("editor"))):
    """Create terms from the mapping and column comments, and draft measures (never certified automatically)."""
    proj = _project(s, ws, body.project_id)
    res = t2s.bootstrap(s, ws, proj, p.sub, use_llm=body.llm)
    audit(s, ws, p.sub, "text2sql.bootstrap", "mapping", proj.id, terms_created=res["terms_created"],
          measures_drafted=res["measures_drafted"], llm=body.llm)
    return res


@router.get(BASE + "/semantic")
def semantic(project_id: str, ws: str = Depends(workspace), s: Session = Depends(get_session),
             _: Principal = Depends(require("viewer"))):
    """The whole layer for one mapping project: terms, measures and the join paths plans may use."""
    layer = t2s.load_layer(s, _project(s, ws, project_id))
    return {"project_id": project_id, "dialect": layer.dialect or "generic",
            "tables": [{"table": t.name, "key": t.key, "class_name": t.class_name, "columns": t.columns,
                        "primary_key": t.pk} for t in layer.tables.values()],
            "terms": [t2s.term_out(t) for t in layer.terms.values()],
            "measures": [t2s.measure_out(m) for m in layer.measures.values()],
            "joins": [e.out() for e in layer.edges]}


@router.post(BASE + "/terms", status_code=201)
def create_term(body: TermIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
                p: Principal = Depends(require("editor"))):
    layer = t2s.load_layer(s, _project(s, ws, body.project_id))
    try:
        term = t2s.new_term(layer, ws, p.sub, **body.model_dump(exclude={"project_id"}))
    except t2s.T2SError as e:
        raise HTTPException(422, str(e)) from e
    s.add(term)
    s.flush()
    audit(s, ws, p.sub, "text2sql.term.create", "t2s_term", term.id, key=term.key)
    return t2s.term_out(term)


@router.put(BASE + "/terms/{tid}")
def update_term(tid: str, body: TermPatch, ws: str = Depends(workspace), s: Session = Depends(get_session),
                p: Principal = Depends(require("editor"))):
    term: T2STerm = _owned(s, ws, T2STerm, tid, "term")
    if body.name is not None:
        term.name = body.name.strip()
    if body.description is not None:
        term.description = body.description
    if body.synonyms is not None or body.name is not None:
        term.synonyms = t2s._clean_synonyms(term.synonyms if body.synonyms is None else body.synonyms, term.name)
    term.embedding, term.updated_at = None, now()
    audit(s, ws, p.sub, "text2sql.term.update", "t2s_term", term.id, key=term.key)
    return t2s.term_out(term)


@router.delete(BASE + "/terms/{tid}", status_code=204)
def delete_term(tid: str, ws: str = Depends(workspace), s: Session = Depends(get_session),
                p: Principal = Depends(require("editor"))):
    term: T2STerm = _owned(s, ws, T2STerm, tid, "term")
    s.delete(term)
    audit(s, ws, p.sub, "text2sql.term.delete", "t2s_term", tid, key=term.key)


@router.post(BASE + "/measures", status_code=201)
def create_measure(body: MeasureIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
                   p: Principal = Depends(require("editor"))):
    """A new measure is always a draft; a reviewer certifies it."""
    layer = t2s.load_layer(s, _project(s, ws, body.project_id))
    try:
        m = t2s._new_measure(layer, ws, p.sub, MeasureProposal(name=body.name, description=body.description,
                                                               expression=body.expression, filters=body.filters,
                                                               grain=body.grain),
                             source="manual", table=body.table, synonyms=body.synonyms)
    except t2s.T2SError as e:
        raise HTTPException(422, str(e)) from e
    s.add(m)
    s.flush()
    audit(s, ws, p.sub, "text2sql.measure.create", "t2s_measure", m.id, key=m.key, expression=m.expression)
    return t2s.measure_out(m)


@router.put(BASE + "/measures/{mid}")
def update_measure(mid: str, body: MeasurePatch, ws: str = Depends(workspace), s: Session = Depends(get_session),
                   p: Principal = Depends(require("editor"))):
    """Changing what a measure computes (expression, filters, table) returns it to draft."""
    m: T2SMeasure = _owned(s, ws, T2SMeasure, mid, "measure")
    expression = m.expression if body.expression is None else body.expression.strip()
    filters = list(m.filters or []) if body.filters is None else body.filters
    table = m.table if body.table is None else body.table
    changed = (expression, filters, table) != (m.expression, list(m.filters or []), m.table)
    if changed:
        layer = t2s.load_layer(s, _project(s, ws, m.project_id))
        try:
            parsed = t2s.parse_measure(layer, expression, filters, table)
        except t2s.T2SError as e:
            raise HTTPException(422, str(e)) from e
        m.expression, m.filters = expression, filters
        m.table = layer.table(table).name if table else (next(iter(parsed.tables)) if len(parsed.tables) == 1 else "")
        if m.status == "certified":
            m.status, m.certified_by, m.certified_at = "draft", "", None
    for f in ("description", "grain"):
        if getattr(body, f) is not None:
            setattr(m, f, getattr(body, f))
    if body.name is not None:
        m.name = body.name.strip()          # the key stays: saved plans and examples keep working
    if body.synonyms is not None or body.name is not None:
        m.synonyms = t2s._clean_synonyms(m.synonyms if body.synonyms is None else body.synonyms, m.name)
    m.embedding, m.updated_at = None, now()
    audit(s, ws, p.sub, "text2sql.measure.update", "t2s_measure", m.id, key=m.key, definition_changed=changed)
    return t2s.measure_out(m)


@router.post(BASE + "/measures/{mid}/certify")
def certify_measure(mid: str, body: CertifyIn | None = None, ws: str = Depends(workspace),
                    s: Session = Depends(get_session), p: Principal = Depends(require("reviewer"))):
    m: T2SMeasure = _owned(s, ws, T2SMeasure, mid, "measure")
    certified = body.certified if body else True
    if certified:
        layer = t2s.load_layer(s, _project(s, ws, m.project_id))
        try:
            t2s.parse_measure(layer, m.expression, list(m.filters or []), m.table)
        except t2s.T2SError as e:
            raise HTTPException(422, f"this measure no longer fits the mapping: {e}") from e
        m.status, m.certified_by, m.certified_at = "certified", p.sub, now()
    else:
        m.status, m.certified_by, m.certified_at = "draft", "", None
    m.updated_at = now()
    audit(s, ws, p.sub, "text2sql.measure.certify" if certified else "text2sql.measure.uncertify", "t2s_measure",
          m.id, key=m.key, expression=m.expression)
    return t2s.measure_out(m)


@router.delete(BASE + "/measures/{mid}", status_code=204)
def delete_measure(mid: str, ws: str = Depends(workspace), s: Session = Depends(get_session),
                   p: Principal = Depends(require("editor"))):
    m: T2SMeasure = _owned(s, ws, T2SMeasure, mid, "measure")
    s.delete(m)
    audit(s, ws, p.sub, "text2sql.measure.delete", "t2s_measure", mid, key=m.key)


# ── answering ────────────────────────────────────────────────────────────────

@router.post(BASE + "/ask")
def ask(body: AskIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
        p: Principal = Depends(require("viewer"))):
    proj = _project(s, ws, body.project_id)
    try:
        return t2s.answer(s, ws, proj, p.sub, question=body.question, max_rows=body.max_rows, dry_run=body.dry_run)
    except t2s.T2SError as e:
        raise HTTPException(400, str(e)) from e


@router.post(BASE + "/plan")
def run_plan(body: PlanIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
             p: Principal = Depends(require("viewer"))):
    """Verify, compile and run a plan you wrote yourself — the deterministic part, without a language model."""
    proj = _project(s, ws, body.project_id)
    try:
        return t2s.answer(s, ws, proj, p.sub, question=body.question, plan=body.plan, max_rows=body.max_rows,
                          dry_run=body.dry_run, origin="plan")
    except t2s.T2SError as e:
        raise HTTPException(400, str(e)) from e


# ── history and feedback ─────────────────────────────────────────────────────

@router.get(BASE + "/runs")
def list_runs(project_id: str | None = None, feedback: str | None = Query(None, pattern="^(up|down)$"),
              limit: int = Query(50, ge=1, le=500), ws: str = Depends(workspace), s: Session = Depends(get_session),
              _: Principal = Depends(require("viewer"))):
    q = select(T2SRun).where(T2SRun.workspace_id == ws)
    if project_id:
        q = q.where(T2SRun.project_id == project_id)
    if feedback:
        q = q.where(T2SRun.feedback == feedback)
    return [t2s.run_out(r) for r in s.scalars(q.order_by(T2SRun.created_at.desc()).limit(limit))]


@router.get(BASE + "/runs/{rid}")
def get_run(rid: str, ws: str = Depends(workspace), s: Session = Depends(get_session),
            _: Principal = Depends(require("viewer"))):
    return t2s.run_out(_owned(s, ws, T2SRun, rid, "run"), full=True)


@router.post(BASE + "/runs/{rid}/feedback")
def feedback_run(rid: str, body: FeedbackIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
                 p: Principal = Depends(require("viewer"))):
    """Thumbs up / down. Executed runs marked "up" become examples shown to the planner for similar questions."""
    r: T2SRun = _owned(s, ws, T2SRun, rid, "run")
    r.feedback, r.feedback_by, r.feedback_note = body.rating, p.sub if body.rating else "", body.note
    audit(s, ws, p.sub, "text2sql.feedback", "t2s_run", r.id, rating=body.rating)
    return t2s.run_out(r, full=True) | {"example": r.feedback == "up" and r.executed and r.origin != "eval"
                                        and bool(r.question.strip())}


# ── evaluation ───────────────────────────────────────────────────────────────

@router.post(BASE + "/eval")
def run_eval(body: EvalIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
             p: Principal = Depends(require("admin"))):
    proj = _project(s, ws, body.project_id)
    try:
        res = t2s.evaluate(s, ws, proj, [i.model_dump() for i in body.items], p.sub, max_rows=body.max_rows)
    except t2s.T2SError as e:
        raise HTTPException(400, str(e)) from e
    audit(s, ws, p.sub, "text2sql.eval", "mapping", proj.id, items=res["total"], accuracy=res["accuracy"],
          silent_errors=res["silent_errors"], coverage=res["coverage"])
    return res
