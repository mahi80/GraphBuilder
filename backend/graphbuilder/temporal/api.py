"""Temporal API: as-of queries on two timelines, fact history, changes between dates, corrections, retractions,
backfill, and the decision ledger. Contract: docs/features/temporal.md."""

from __future__ import annotations

import datetime as dt
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import jobs
from ..api import store_dep, workspace
from ..auth import Principal, require
from ..db import Job, audit, get_session, session_scope
from ..graph.base import GraphStore
from ..llm import get_llm
from ..ontology import service as onto_svc
from . import service as svc

router = APIRouter(prefix="/api", tags=["temporal"])


def _time(value: str | None, field: str) -> dt.datetime | None:
    if value is None or not value.strip():
        return None
    try:
        return svc.parse_time(value)
    except ValueError as e:
        raise HTTPException(422, f"{field} is not a date or time; use ISO format such as 2025-03-01 or "
                                 "2025-03-01T12:00:00Z") from e


# ── queries ──────────────────────────────────────────────────────────────────
@router.get("/workspaces/{ws}/temporal/as-of")
def temporal_as_of(valid_at: str | None = None, known_at: str | None = None, class_name: str | None = None,
                   q: str | None = None, kind: Literal["entity", "relation"] | None = None,
                   product: str | None = None, version: str | None = None,
                   limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0),
                   ws: str = Depends(workspace), s: Session = Depends(get_session),
                   _: Principal = Depends(require("viewer"))):
    return svc.as_of(s, ws, valid_at=_time(valid_at, "valid_at"), known_at=_time(known_at, "known_at"),
                     class_name=class_name, q=q, kind=kind, product=product, version=version, limit=limit,
                     offset=offset)


@router.get("/workspaces/{ws}/temporal/history/{element_id}")
def temporal_history(element_id: str, ws: str = Depends(workspace), s: Session = Depends(get_session),
                     _: Principal = Depends(require("viewer"))):
    versions = svc.history(s, ws, element_id)
    if not versions:
        raise HTTPException(404, "no versions recorded for this fact")
    return {"element_id": element_id, "versions": versions}


@router.get("/workspaces/{ws}/temporal/changes")
def temporal_changes(since: str, until: str | None = None, by: Literal["recorded", "valid"] = "recorded",
                     limit: int = Query(200, ge=1, le=1000), ws: str = Depends(workspace),
                     s: Session = Depends(get_session), _: Principal = Depends(require("viewer"))):
    start = _time(since, "since")
    if start is None:
        raise HTTPException(422, "since is required")
    try:
        return svc.changes(s, ws, start, _time(until, "until"), by=by, limit=limit)
    except svc.TemporalError as e:
        raise HTTPException(e.status, str(e)) from e


@router.get("/workspaces/{ws}/temporal/neighborhood")
def temporal_neighborhood(ids: str, valid_at: str | None = None, known_at: str | None = None,
                          depth: int = Query(1, ge=0, le=3), limit: int = Query(300, ge=1, le=2000),
                          ws: str = Depends(workspace), s: Session = Depends(get_session),
                          _: Principal = Depends(require("viewer"))):
    return svc.neighborhood_as_of(s, ws, [i.strip() for i in ids.split(",") if i.strip()],
                                  valid_at=_time(valid_at, "valid_at"), known_at=_time(known_at, "known_at"),
                                  depth=depth, limit=limit)


# ── changes ──────────────────────────────────────────────────────────────────
class CorrectIn(BaseModel):
    element_id: str
    payload: dict[str, Any] = Field(default_factory=dict)   # patch: name, class_name, aliases, properties{k: v|null}
    valid_from: str | None = None
    valid_to: str | None = None                             # explicit null = open-ended again
    reason_note: str = ""


class RetractIn(BaseModel):
    element_id: str
    reason_note: str = ""


@router.post("/workspaces/{ws}/temporal/correct")
def temporal_correct(body: CorrectIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
                     store: GraphStore = Depends(store_dep), p: Principal = Depends(require("reviewer"))):
    _, onto = onto_svc.get_active(s, ws)
    try:
        v = svc.correct(s, store, onto, ws, body.element_id, p.sub, patch=body.payload,
                        valid_from=_time(body.valid_from, "valid_from"), valid_to=_time(body.valid_to, "valid_to"),
                        clear_valid_to="valid_to" in body.model_fields_set and body.valid_to is None,
                        note=body.reason_note, llm=get_llm())
    except svc.TemporalError as e:
        raise HTTPException(e.status, str(e)) from e
    audit(s, ws, p.sub, "temporal.correct", v.kind, body.element_id, version_id=v.id, supersedes_id=v.supersedes_id,
          note=body.reason_note)
    return svc.version_out(v)


@router.post("/workspaces/{ws}/temporal/retract")
def temporal_retract(body: RetractIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
                     store: GraphStore = Depends(store_dep), p: Principal = Depends(require("reviewer"))):
    try:
        markers = svc.retract(s, store, ws, body.element_id, p.sub, body.reason_note)
    except svc.TemporalError as e:
        raise HTTPException(e.status, str(e)) from e
    audit(s, ws, p.sub, "temporal.retract", markers[0].kind, body.element_id, retracted=len(markers),
          note=body.reason_note)
    return {"retracted": [m.element_id for m in markers], "versions": [svc.version_out(m) for m in markers]}


def run_backfill(job: Job) -> dict[str, Any]:
    with session_scope() as s:
        res = svc.backfill(s, job.workspace_id, job.created_by or "system")
        audit(s, job.workspace_id, job.created_by or "system", "temporal.backfill", "workspace", job.workspace_id,
              **res)
    return res


jobs.HANDLERS["temporal_backfill"] = run_backfill


@router.post("/workspaces/{ws}/temporal/backfill")
def temporal_backfill(background: bool = False, ws: str = Depends(workspace), s: Session = Depends(get_session),
                      p: Principal = Depends(require("admin"))):
    """First versions for facts approved before this module existed. `background=true` queues it as a job."""
    if background:
        return {"job_id": jobs.enqueue(s, ws, "temporal_backfill", {}, p.sub).id}
    res = svc.backfill(s, ws, p.sub)
    audit(s, ws, p.sub, "temporal.backfill", "workspace", ws, **res)
    return res


# ── decision ledger (read-only: there are no update or delete routes) ────────
@router.get("/workspaces/{ws}/ledger")
def ledger(subject_id: str | None = None, action: str | None = None, actor: str | None = None,
           since: str | None = None, before_seq: int | None = Query(None, ge=1),
           limit: int = Query(100, ge=1, le=1000), ws: str = Depends(workspace), s: Session = Depends(get_session),
           _: Principal = Depends(require("viewer"))):
    if action and action not in svc.ACTIONS:
        raise HTTPException(422, f"unknown action '{action}'; use one of: {', '.join(svc.ACTIONS)}")
    return svc.ledger_list(s, ws, subject_id=subject_id, action=action, actor=actor, since=_time(since, "since"),
                           before_seq=before_seq, limit=limit)


@router.get("/workspaces/{ws}/ledger/verify")
def ledger_verify(ws: str = Depends(workspace), s: Session = Depends(get_session),
                  _: Principal = Depends(require("admin"))):
    return svc.ledger_verify(s, ws)
