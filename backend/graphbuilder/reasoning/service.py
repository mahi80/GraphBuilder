"""Reasoning service: derivation runs with truth maintenance, conflict scans and decisions, packs, unknown terms."""

from __future__ import annotations

import importlib
import logging
import re
from collections import Counter, defaultdict
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import jobs
from ..db import Candidate, Job, audit, get_flag, new_id, now, session_scope, set_flag
from ..graph import get_graph_store
from ..graph.base import GraphEdge, GraphStore, Source, edge_id
from ..ontology import library
from ..ontology import service as onto_svc
from ..ontology.model import ClassDef, Ontology, RelationDef
from .conflicts import DERIVED_PREFIX, Disjointness, Found, Period, Snapshot, detect, is_derived, norm_period
from .models import (
    MAX_EXAMPLES,
    MAX_SUPPORT,
    ReasoningConflict,
    ReasoningDerived,
    ReasoningUnknownTerm,
    get_reasoning_settings,
)
from .rules import ChainResult, Fact, Rule, check_ontology, compile_rules, forward_chain

log = logging.getLogger(__name__)
LAST_RUN_FLAG = "reasoning_last_run"
LAST_SCAN_FLAG = "reasoning_last_scan"


class ReasoningError(ValueError):
    """A request the module refuses; `status` is the HTTP status the API answers with."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


# ── optional temporal module ─────────────────────────────────────────────────
def temporal_service() -> Any | None:
    """`graphbuilder.temporal.service` when that module is part of this deployment, else None."""
    try:
        return importlib.import_module("graphbuilder.temporal.service")
    except ImportError:
        return None


def edge_periods(s: Session, ws: str, edge_ids: list[str]) -> dict[str, list[Period]]:
    """Validity periods per edge from the temporal module: `temporal.service.edge_periods(s, ws, edge_ids)` ->
    {edge_id: [(valid_from, valid_to | None), ...]} (mappings with valid_from / valid_to are accepted too).
    Empty without that module."""
    fn = getattr(temporal_service(), "edge_periods", None)
    if fn is None or not edge_ids:
        return {}
    try:
        raw = fn(s, ws, edge_ids) or {}
        return {str(k): [norm_period(p) for p in v] for k, v in raw.items() if v}
    except Exception:   # another module's failure must not break a scan
        log.exception("temporal.service.edge_periods failed; scanning without validity periods")
        return {}


def record_decision(s: Session, ws: str, actor: str, action: str, target_id: str, details: dict[str, Any]) -> str:
    """Write a decision to the temporal decision ledger when present, else to the audit log. Returns where it went.

    The ledger has a fixed list of actions: a decision that retracted a derived fact is recorded as `retract`, any
    other as `correct`; `after.decision` carries this module's own action name."""
    fn = getattr(temporal_service(), "ledger_append", None)
    if fn is not None:
        try:
            with s.begin_nested():       # a refused ledger row must not take the decision down with it
                fn(s, ws, actor, "retract" if details.get("retracted_edges") else "correct", "conflict", target_id,
                   before=None, after={"decision": action, **details}, note=str(details.get("note", ""))[:500])
            return "ledger"
        except Exception:
            log.exception("temporal.service.ledger_append failed; recording the decision in the audit log")
    audit(s, ws, actor, action, "conflict", target_id, **details)
    return "audit"


# ── graph snapshot ───────────────────────────────────────────────────────────
def load_graph(store: GraphStore, ws: str, max_nodes: int | None = None) -> Snapshot:
    limit = max_nodes or get_reasoning_settings().max_nodes
    sub = store.export(ws, limit)
    return Snapshot(nodes={n.id: n for n in sub.nodes}, edges=list(sub.edges), truncated=len(sub.nodes) >= limit)


def rules_for(s: Session, ws: str) -> tuple[int, Ontology, list[Rule]]:
    version, onto = onto_svc.get_active(s, ws)
    return version, onto, compile_rules(onto)


def describe_rules(s: Session, ws: str) -> dict[str, Any]:
    version, onto, rules = rules_for(s, ws)
    return {"enabled": get_reasoning_settings().enabled, "ontology_version": version,
            "rules": [r.as_dict() for r in rules],
            "findings": [f.model_dump() for f in check_ontology(onto)]}


def status(s: Session, ws: str) -> dict[str, Any]:
    st = get_reasoning_settings()
    derived = Counter(s.scalars(select(ReasoningDerived.status).where(ReasoningDerived.workspace_id == ws)))
    conflicts = Counter(s.scalars(select(ReasoningConflict.status).where(ReasoningConflict.workspace_id == ws)))
    return {"enabled": st.enabled, "max_derived": st.max_derived, "max_rounds": st.max_rounds, "max_nodes": st.max_nodes,
            "temporal": temporal_service() is not None, "rules": len(rules_for(s, ws)[2]),
            "derived": {"active": derived.get("active", 0), "retracted": derived.get("retracted", 0)},
            "conflicts": dict(conflicts), "last_run": get_flag(s, ws, LAST_RUN_FLAG),
            "last_scan": get_flag(s, ws, LAST_SCAN_FLAG)}


# ── derivation ───────────────────────────────────────────────────────────────
def _blocker(onto: Ontology, snap: Snapshot, asserted: set[Fact]):
    """Why a candidate derived fact contradicts the asserted facts (None when it does not)."""
    out: dict[tuple[str, str], set[str]] = defaultdict(set)
    inn: dict[tuple[str, str], set[str]] = defaultdict(set)
    for a, r, b in asserted:
        out[(a, r)].add(b)
        inn[(r, b)].add(a)
    dis = Disjointness(onto)

    def name(nid: str) -> str:
        n = snap.nodes.get(nid)
        return n.name if n else nid

    def why(f: Fact) -> str | None:
        a, r, b = f
        rdef = onto.rel(r)
        if rdef is None:  # pragma: no cover - rules only produce known relations
            return None
        if rdef.asymmetric and (b, r, a) in asserted:
            return f"'{r}' is asymmetric and '{name(b)} {r} {name(a)}' is asserted"
        if rdef.functional and out.get((a, r)):
            other = sorted(out[(a, r)])[0]
            return f"'{r}' is functional and '{name(a)} {r} {name(other)}' is asserted"
        if rdef.inverse_functional and inn.get((r, b)):
            other = sorted(inn[(r, b)])[0]
            return f"'{r}' is inverse-functional and '{name(other)} {r} {name(b)}' is asserted"
        for nid, want, role in ((a, rdef.domain, "domain"), (b, rdef.range, "range")):
            node = snap.nodes.get(nid)
            pair = dis.reason(node.class_name, want) if node else None
            if pair:
                return (f"'{name(nid)}' is a {node.class_name}, which is disjoint with the {role} {want} of '{r}'")
        return None

    return why


def _fact_dict(ws: str, f: Fact, snap: Snapshot, derived: bool) -> dict[str, Any]:
    s_, t_ = snap.nodes.get(f[0]), snap.nodes.get(f[2])
    return {"edge_id": edge_id(ws, f[0], f[1], f[2]), "source": f[0], "source_name": s_.name if s_ else f[0],
            "relation": f[1], "target": f[2], "target_name": t_.name if t_ else f[2], "derived": derived}


def _because(support: list[dict[str, Any]]) -> list[str]:
    return [f"{x['source_name']} {x['relation']} {x['target_name']}" for x in support]


def explanation(row: dict[str, Any], rule_text: dict[str, str]) -> dict[str, Any]:
    """Why a derived fact holds: the rule in plain language and the supporting facts by name."""
    because = _because(row["support"])
    text = rule_text.get(row["rule"], row["rule"])
    return {"rule": row["rule"], "rule_text": text, "because": because,
            "text": f"{row['source_name']} {row['relation']} {row['target_name']} because "
                    f"{' and '.join(because) or 'of rule ' + row['rule']} (rule: {text})"}


def _row_dict(r: ReasoningDerived) -> dict[str, Any]:
    return {"id": r.id, "edge_id": r.edge_id, "source": r.source, "source_name": r.source_name, "relation": r.relation,
            "target": r.target, "target_name": r.target_name, "rule": r.rule, "support": r.support, "run_id": r.run_id,
            "status": r.status, "retract_reason": r.retract_reason, "derived_at": r.created_at,
            "updated_at": r.updated_at}


def _edge_for(ws: str, d: dict[str, Any], conf: float, view: str, text: str, run_id: str) -> GraphEdge:
    when = now().isoformat()
    kw: dict[str, Any] = {}
    if "properties" in GraphEdge.model_fields:   # stores that keep edge properties get the full derivation record
        kw["properties"] = {"derived": True, "derived_by": d["rule"], "derived_at": when,
                            "derived_from": [x["edge_id"] for x in d["support"]][:MAX_SUPPORT]}
    return GraphEdge(id=d["edge_id"], source=d["source"], target=d["target"], relation=d["relation"], view=view,
                     confidence=conf, sources=[Source(candidate_id=f"{DERIVED_PREFIX}{run_id}", evidence=text[:1000],
                                                      confidence=conf, approved_by=f"reasoner:{d['rule']}")], **kw)


def run(s: Session, store: GraphStore, ws: str, actor: str, *, dry_run: bool = False,
        run_id: str | None = None) -> dict[str, Any]:
    """Recompute everything the axioms entail from the asserted edges and bring the graph in line: add what is new,
    retract what no longer holds (truth maintenance by recompute-and-diff). Asserted edges are never touched."""
    st = get_reasoning_settings()
    run_id = run_id or new_id()
    version, onto, rules = rules_for(s, ws)
    snap = load_graph(store, ws, st.max_nodes)
    by_id = {e.id: e for e in snap.edges}
    asserted_edges = {e.id: e for e in snap.edges if not is_derived(e)}
    asserted = {(e.source, e.relation, e.target) for e in asserted_edges.values()}
    res: ChainResult = forward_chain(asserted, rules, max_derived=st.max_derived, max_rounds=st.max_rounds,
                                     blocker=_blocker(onto, snap, asserted))
    rule_text = {r.id: r.text for r in rules}

    new: dict[str, dict[str, Any]] = {}
    for f, d in res.derived.items():
        support = [_fact_dict(ws, x, snap, x in res.derived) for x in d.support][:MAX_SUPPORT]
        new[edge_id(ws, *f)] = {**_fact_dict(ws, f, snap, True), "rule": d.rule, "support": support}
    blocked = {edge_id(ws, *f): b.reason for f, b in res.blocked.items()}

    rows = {r.edge_id: r for r in s.scalars(select(ReasoningDerived).where(ReasoningDerived.workspace_id == ws))}
    active = {eid: r for eid, r in rows.items() if r.status == "active"}
    stray = [e for e in snap.edges if is_derived(e) and e.id not in new and e.id not in active]

    # what to retract: with a complete result, everything it no longer contains; after a cap, only what is provably
    # stale (now asserted, contradicted, or resting on a fact that is gone)
    retract: dict[str, str] = {}
    for eid in active:
        if eid in asserted_edges:
            retract[eid] = "now an asserted fact"
        elif eid in blocked:
            retract[eid] = f"contradicts an asserted fact: {blocked[eid]}"
        elif eid not in new and res.capped is None:
            retract[eid] = "its supporting facts no longer hold"
    if res.capped is not None:
        changed = True
        while changed:
            changed = False
            holds = set(asserted_edges) | set(new) | (set(active) - set(retract))
            for eid, r in active.items():
                if eid not in new and eid not in retract and any(x["edge_id"] not in holds for x in r.support):
                    retract[eid] = "its supporting facts no longer hold"
                    changed = True
    add = [eid for eid in new if eid not in active or eid not in by_id]
    by_rule = Counter(d["rule"] for d in new.values())
    out: dict[str, Any] = {
        "run_id": run_id, "dry_run": dry_run, "ontology_version": version, "rules": len(rules),
        "asserted_facts": len(asserted), "derived_total": len(new), "added": len(add),
        "retracted": len(retract) + len(stray), "unchanged": len(new) - len(add), "blocked": len(blocked),
        "rounds": res.rounds, "capped": res.capped, "truncated": snap.truncated, "by_rule": dict(by_rule),
        "self_loops_skipped": res.self_loops_skipped, "write_errors": 0,
        "sample": [new[eid] | {"explanation": explanation(new[eid], rule_text)} for eid in add[:10]],
        "retract_sample": [{"edge_id": eid, "fact": f"{active[eid].source_name} {active[eid].relation} "
                                                    f"{active[eid].target_name}", "reason": why}
                           for eid, why in list(retract.items())[:10]],
        "blocked_sample": [{"fact": " ".join(_because([_fact_dict(ws, f, snap, True)])), "rule": b.rule,
                            "reason": b.reason} for f, b in list(res.blocked.items())[:10]],
    }
    if res.capped:
        limit = st.max_derived if res.capped == "max_derived" else st.max_rounds
        out["warning"] = (f"stopped at the {res.capped} limit ({limit}); the result is incomplete. Raise "
                          f"GB_REASONING_{res.capped.upper()} or review transitive / chain axioms.")
    if dry_run:
        return out

    for eid in add:
        d = new[eid]
        row = rows.get(eid)
        if eid not in by_id:
            conf = min([by_id[x["edge_id"]].confidence for x in d["support"] if x["edge_id"] in by_id] or [1.0])
            rdef = onto.rel(d["relation"])
            try:
                store.upsert_edge(ws, _edge_for(ws, d, conf, rdef.view if rdef else "entity",
                                                f"Derived: {explanation(d, rule_text)['text']}", run_id))
            except KeyError:            # an endpoint vanished between the read and the write
                out["write_errors"] += 1
                continue
        if row is None:
            row = ReasoningDerived(workspace_id=ws, edge_id=eid)
            s.add(row)
            rows[eid] = row
        row.source, row.relation, row.target = d["source"], d["relation"], d["target"]
        row.source_name, row.target_name = d["source_name"][:500], d["target_name"][:500]
        row.rule, row.support, row.run_id = d["rule"], d["support"], run_id
        row.status, row.retract_reason, row.created_at = "active", "", now()
    for eid, r in active.items():        # still holds: keep the explanation current
        if eid in new and eid not in add and (r.rule != new[eid]["rule"] or r.support != new[eid]["support"]):
            r.rule, r.support = new[eid]["rule"], new[eid]["support"]
    for eid, why in retract.items():
        _retract_row(store, ws, active[eid], by_id.get(eid), why)
    for e in stray:                      # derived edges nothing accounts for (e.g. after a database restore)
        store.delete_edge(ws, e.id)
    out["added"] -= out["write_errors"]
    summary = {k: out[k] for k in ("run_id", "added", "retracted", "derived_total", "blocked", "rounds", "capped",
                                   "truncated", "write_errors")}
    audit(s, ws, actor, "reasoning.run", "workspace", ws, **summary)
    set_flag(s, ws, LAST_RUN_FLAG, {**summary, "at": now().isoformat(), "by": actor})
    return out


def _retract_row(store: GraphStore, ws: str, row: ReasoningDerived, edge: GraphEdge | None, why: str) -> bool:
    """Mark a derived fact retracted and delete its edge - unless the edge has since become an asserted fact."""
    deleted = False
    if edge is not None and is_derived(edge):
        deleted = store.delete_edge(ws, row.edge_id)
    row.status, row.retract_reason = "retracted", why
    return deleted


def _current_edge(store: GraphStore, ws: str, row: ReasoningDerived) -> GraphEdge | None:
    sub = store.neighborhood(ws, [row.source], depth=1, relations={row.relation}, limit=10_000)
    return next((e for e in sub.edges if e.id == row.edge_id), None)


def retract_edge(s: Session, store: GraphStore, ws: str, eid: str, why: str) -> bool:
    """Retract one derived fact by edge id. Returns False when it is not an active derived fact."""
    row = s.scalars(select(ReasoningDerived).where(ReasoningDerived.workspace_id == ws, ReasoningDerived.edge_id == eid,
                                                   ReasoningDerived.status == "active")).first()
    if row is None:
        return False
    _retract_row(store, ws, row, _current_edge(store, ws, row), why)
    return True


def retract_all(s: Session, store: GraphStore, ws: str, actor: str) -> dict[str, int]:
    """Remove every derived fact of the workspace (asserted facts stay)."""
    snap = load_graph(store, ws)
    by_id = {e.id: e for e in snap.edges}
    rows = s.scalars(select(ReasoningDerived).where(ReasoningDerived.workspace_id == ws,
                                                    ReasoningDerived.status == "active")).all()
    deleted = sum(_retract_row(store, ws, r, by_id.get(r.edge_id) or _current_edge(store, ws, r),
                               f"all derived facts retracted by {actor}") for r in rows)
    known = {r.edge_id for r in rows}
    for e in snap.edges:
        if is_derived(e) and e.id not in known:
            deleted += store.delete_edge(ws, e.id)
    audit(s, ws, actor, "reasoning.retract_all", "workspace", ws, retracted=len(rows), edges_deleted=deleted)
    return {"retracted": len(rows), "edges_deleted": deleted}


def list_derived(s: Session, ws: str, *, rule: str = "", status_: str = "active", limit: int = 100) -> dict[str, Any]:
    q = select(ReasoningDerived).where(ReasoningDerived.workspace_id == ws)
    if status_:
        q = q.where(ReasoningDerived.status == status_)
    if rule:
        q = q.where(ReasoningDerived.rule == rule)
    rows = s.scalars(q.order_by(ReasoningDerived.created_at.desc(), ReasoningDerived.edge_id).limit(limit + 1)).all()
    rule_text = {r.id: r.text for r in rules_for(s, ws)[2]}
    items = [_row_dict(r) | {"explanation": explanation(_row_dict(r), rule_text)} for r in rows[:limit]]
    return {"items": items, "truncated": len(rows) > limit}


def run_if_enabled(s: Session, ws: str, actor: str) -> str | None:
    """Hook for the pipeline: queue a derivation run after facts were approved, when GB_REASONING=on. Returns the
    job id, or None when reasoning is off. (WIRING NEEDED: not called by the pipeline yet.)"""
    if not get_reasoning_settings().enabled:
        return None
    return jobs.enqueue(s, ws, "reasoning_run", {"dry_run": False}, actor).id


def job_reasoning_run(job: Job) -> dict[str, Any]:
    with session_scope() as s:
        return run(s, get_graph_store(), job.workspace_id, job.created_by or "system",
                   dry_run=bool(job.params.get("dry_run")), run_id=job.id)


# ── conflicts ────────────────────────────────────────────────────────────────
def _typings(s: Session, ws: str, node_ids: set[str]) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Classes each entity was approved as, with the candidates that say so."""
    out: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    q = select(Candidate.id, Candidate.entity_id, Candidate.payload, Candidate.document_id, Candidate.chunk_id,
               Candidate.evidence).where(Candidate.workspace_id == ws, Candidate.kind == "entity",
                                         Candidate.status == "approved", Candidate.entity_id.is_not(None))
    for cid, eid, payload, doc, chunk, evidence in s.execute(q):
        cls = (payload or {}).get("class_name")
        if eid in node_ids and cls:
            out[eid][cls].append({"candidate_id": cid, "document_id": doc or "", "chunk_id": chunk or "",
                                  "evidence": (evidence or "")[:300]})
    return {k: dict(v) for k, v in out.items()}


def _conflict_dict(c: ReasoningConflict) -> dict[str, Any]:
    return {"id": c.id, "kind": c.kind, "status": c.status, "summary": c.summary, "facts": c.facts,
            "choices": c.choices, "resolution": c.resolution, "action": c.action, "note": c.note,
            "resolved_by": c.resolved_by, "resolved_at": c.resolved_at, "created_at": c.created_at,
            "last_seen_at": c.last_seen_at}


def scan_conflicts(s: Session, store: GraphStore, ws: str, actor: str, scan_id: str | None = None) -> dict[str, Any]:
    """Find contradictions and store them. A conflict found again keeps its row (and its decision); an open one
    that is no longer found becomes `cleared`."""
    scan_id = scan_id or new_id()
    _, onto = onto_svc.get_active(s, ws)
    snap = load_graph(store, ws)
    temporal = temporal_service() is not None
    periods = edge_periods(s, ws, [e.id for e in snap.edges]) if temporal else {}
    found: list[Found] = detect(onto, snap, typings=_typings(s, ws, set(snap.nodes)), periods=periods,
                                temporal=temporal)
    rows = {c.fingerprint: c for c in s.scalars(select(ReasoningConflict)
                                                .where(ReasoningConflict.workspace_id == ws))}
    new = 0
    for f in found:
        row = rows.get(f.fingerprint)
        if row is None:
            row = ReasoningConflict(workspace_id=ws, kind=f.kind, fingerprint=f.fingerprint, status="open")
            s.add(row)
            new += 1
        elif row.status == "cleared":
            row.status = "open"
            new += 1
        if row.status == "open":
            row.summary, row.facts, row.choices = f.summary, f.facts, f.choices
        row.scan_id, row.last_seen_at = scan_id, now()
    seen = {f.fingerprint for f in found}
    cleared = 0
    for fp, row in rows.items():
        if fp not in seen and row.status == "open":
            row.status, cleared = "cleared", cleared + 1
    out = {"scan_id": scan_id, "found": len(found), "new": new, "cleared": cleared, "temporal": temporal,
           "truncated": snap.truncated, "by_kind": dict(Counter(f.kind for f in found))}
    audit(s, ws, actor, "reasoning.conflict_scan", "workspace", ws, **out)
    set_flag(s, ws, LAST_SCAN_FLAG, {**out, "at": now().isoformat(), "by": actor})
    return out


def job_conflict_scan(job: Job) -> dict[str, Any]:
    with session_scope() as s:
        return scan_conflicts(s, get_graph_store(), job.workspace_id, job.created_by or "system", scan_id=job.id)


def list_conflicts(s: Session, ws: str, *, kind: str = "", status_: str = "", limit: int = 200) -> dict[str, Any]:
    q = select(ReasoningConflict).where(ReasoningConflict.workspace_id == ws)
    if kind:
        q = q.where(ReasoningConflict.kind == kind)
    if status_:
        q = q.where(ReasoningConflict.status == status_)
    rows = s.scalars(q.order_by(ReasoningConflict.created_at.desc(), ReasoningConflict.id).limit(limit + 1)).all()
    return {"items": [_conflict_dict(c) for c in rows[:limit]], "truncated": len(rows) > limit}


def resolve_conflict(s: Session, store: GraphStore, ws: str, conflict_id: str, actor: str, choice: str,
                     note: str = "", periods: dict[str, Any] | None = None) -> dict[str, Any]:
    """Record a reviewer's decision. The graph changes only when the losing fact is a derived one (it is
    retracted). For an asserted fact the answer says what the reviewer has to do (which candidates to reject)."""
    c = s.get(ReasoningConflict, conflict_id)
    if c is None or c.workspace_id != ws:
        raise ReasoningError("conflict not found", 404)
    if c.status != "open":
        raise ReasoningError(f"this conflict is already {c.status}", 409)
    if choice not in c.choices:
        raise ReasoningError(f"'{choice}' is not available for this conflict; choose one of: {', '.join(c.choices)}")
    by_label = {f["label"]: f for f in c.facts}
    losing = {"keep_a": ["B"], "keep_b": ["A"], "remove": ["A"]}.get(choice, [])
    action: dict[str, Any] = {"retracted_edges": [], "reject_candidates": [], "asserted_edges": [], "todo": []}
    for label in losing:
        f = by_label.get(label)
        if f is None:  # pragma: no cover - choices are built from the facts
            continue
        if f.get("derived") and f.get("edge_id"):
            if retract_edge(s, store, ws, f["edge_id"], f"conflict {c.id} resolved: {choice}"):
                action["retracted_edges"].append(f["edge_id"])
            continue
        action["reject_candidates"] += f.get("candidate_ids", [])
        if f.get("type") == "typing":
            action["todo"].append(f"Reject the candidates that type '{f['name']}' as {f['class_name']} "
                                  "(or correct their class) in review.")
        else:
            action["asserted_edges"].append(f["edge_id"])
            what = f"{f['source_name']} {f['relation']} {f['target_name']}"
            action["todo"].append(f"Reject the candidates behind the asserted fact '{what}' in review; "
                                  "asserted facts are not deleted automatically.")
    if choice == "keep_both":
        action["periods"] = periods or {}
        action["todo"].append("Give each fact a validity period so that they no longer overlap."
                              if not periods else "Apply the given validity periods to the facts.")
    c.status = "ignored" if choice == "ignore" else "resolved"
    c.resolution, c.note, c.action = choice, note[:2000], action
    c.resolved_by, c.resolved_at = actor, now()
    action["recorded_in"] = record_decision(s, ws, actor, "reasoning.conflict_resolved", c.id, {
        "kind": c.kind, "choice": choice, "note": note[:500], "summary": c.summary[:500],
        "retracted_edges": action["retracted_edges"], "reject_candidates": action["reject_candidates"]})
    c.action = dict(action)
    return _conflict_dict(c)


# ── built-in ontology packs ──────────────────────────────────────────────────
def list_builtin_packs() -> list[dict[str, Any]]:
    out = []
    for p in library.builtin_packs():
        _, onto = library.load_builtin(p["id"])
        out.append({k: p.get(k) for k in ("id", "name", "domain", "publisher", "license", "license_note", "homepage",
                                          "source_iri", "description")}
                   | {"builtin": True, "classes": len(onto.classes), "relations": len(onto.relations),
                      "axioms": len(compile_rules(onto))})
    return out


# ── unknown terms ────────────────────────────────────────────────────────────
def _term_dict(t: ReasoningUnknownTerm) -> dict[str, Any]:
    return {"id": t.id, "term": t.term, "kind": t.kind, "count": t.count, "examples": t.examples, "status": t.status,
            "promoted_version": t.promoted_version, "created_at": t.created_at, "updated_at": t.updated_at}


def count_unknown_term(s: Session, ws: str, term: str, kind: str, example: str = "", n: int = 1) -> dict[str, Any] | None:
    """Count one sighting of a class / relation name the ontology does not have.

    For the extraction pipeline (WIRING NEEDED: call it where an extracted entity or relation is dropped for an
    unknown class or relation, e.g. `count_unknown_term(s, ws, payload["class_name"], "class", evidence)`).
    `kind` is "class" or "relation"; `example` is a short text snippet kept for the reviewer (up to 5 per term).
    Ignored and promoted terms keep counting but keep their status. Returns the row, or None for an empty term."""
    term = (term or "").strip()[:200]
    if not term:
        return None
    if kind not in ("class", "relation"):
        raise ReasoningError("kind must be 'class' or 'relation'")
    row = s.scalars(select(ReasoningUnknownTerm).where(
        ReasoningUnknownTerm.workspace_id == ws, ReasoningUnknownTerm.kind == kind,
        ReasoningUnknownTerm.term == term)).first()
    if row is None:
        row = ReasoningUnknownTerm(workspace_id=ws, term=term, kind=kind, count=0, examples=[], status="seen")
        s.add(row)
    row.count = (row.count or 0) + max(n, 1)
    example = (example or "").strip()[:300]
    if example and example not in row.examples and len(row.examples) < MAX_EXAMPLES:
        row.examples = [*row.examples, example]
    s.flush()
    return _term_dict(row)


def list_unknown_terms(s: Session, ws: str, *, status_: str = "", kind: str = "", limit: int = 200) -> list[dict[str, Any]]:
    q = select(ReasoningUnknownTerm).where(ReasoningUnknownTerm.workspace_id == ws)
    if status_:
        q = q.where(ReasoningUnknownTerm.status == status_)
    if kind:
        q = q.where(ReasoningUnknownTerm.kind == kind)
    return [_term_dict(t) for t in s.scalars(q.order_by(ReasoningUnknownTerm.count.desc(),
                                                        ReasoningUnknownTerm.term).limit(limit))]


def _cased(term: str, upper: bool) -> str:
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", term) if p]
    out = "".join(p[0].upper() + p[1:] for p in parts)
    if not out or not out[0].isalpha():
        out = ("C" if upper else "r") + out
    return out if upper else out[0].lower() + out[1:]


def _term(s: Session, ws: str, term_id: str) -> ReasoningUnknownTerm:
    t = s.get(ReasoningUnknownTerm, term_id)
    if t is None or t.workspace_id != ws:
        raise ReasoningError("unknown term not found", 404)
    return t


def promote_unknown_term(s: Session, ws: str, term_id: str, actor: str, *, name: str = "", parent: str | None = None,
                         domain: str | None = None, range_: str | None = None, description: str = "",
                         view: str = "entity") -> dict[str, Any]:
    """Add the term to the ontology as a new version (class: optional parent; relation: domain and range)."""
    t = _term(s, ws, term_id)
    if t.status == "promoted":
        raise ReasoningError("this term was already promoted", 409)
    _, cur = onto_svc.get_active(s, ws)
    name = name.strip() or _cased(t.term, upper=t.kind == "class")
    desc = description or f"Promoted from {t.count} unknown-term sightings in extraction."
    try:
        if t.kind == "class":
            if cur.cls(name) is not None:
                raise ReasoningError(f"class '{name}' already exists in the ontology", 409)
            new = Ontology(name=cur.name, namespace=cur.namespace, description=cur.description,
                           classes=[*cur.classes, ClassDef(name=name, parent=parent or None, description=desc)],
                           relations=cur.relations)
        else:
            if cur.rel(name) is not None:
                raise ReasoningError(f"relation '{name}' already exists in the ontology", 409)
            if not domain or not range_:
                raise ReasoningError("a relation needs a domain and a range class")
            new = Ontology(name=cur.name, namespace=cur.namespace, description=cur.description, classes=cur.classes,
                           relations=[*cur.relations, RelationDef(name=name, domain=domain, range=range_,
                                                                  description=desc, view=view)])  # type: ignore[arg-type]
    except ReasoningError:
        raise
    except ValueError as e:              # pydantic validation: bad name, unknown parent / domain / range
        msg = "; ".join(str(x.get("msg", "")).removeprefix("Value error, ") for x in getattr(e, "errors", lambda: [])())
        raise ReasoningError(msg or str(e)) from e
    version = onto_svc.save_version(s, ws, new, actor, f"promoted unknown {t.kind}: {t.term} -> {name}")
    t.status, t.promoted_version = "promoted", version
    audit(s, ws, actor, "reasoning.unknown_term_promoted", "unknown_term", t.id, term=t.term, kind=t.kind, name=name,
          version=version)
    return _term_dict(t) | {"name": name, "version": version}


def ignore_unknown_term(s: Session, ws: str, term_id: str, actor: str) -> dict[str, Any]:
    t = _term(s, ws, term_id)
    if t.status == "promoted":
        raise ReasoningError("this term was already promoted", 409)
    t.status = "ignored"
    audit(s, ws, actor, "reasoning.unknown_term_ignored", "unknown_term", t.id, term=t.term, kind=t.kind)
    return _term_dict(t)


jobs.HANDLERS["reasoning_run"] = job_reasoning_run
jobs.HANDLERS["conflict_scan"] = job_conflict_scan
