"""Governance: approve / reject / edit candidates. Only approved facts reach the graph."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import Candidate, EntityIndex, audit, now
from ..graph.base import GraphEdge, GraphNode, GraphStore, Source, edge_id, node_id
from ..llm.base import LLM
from ..ontology.model import Ontology
from ..ontology.validate import validate_entity, validate_relation
from ..temporal import service as temporal
from .extract import class_root
from .normalize import normalize_name

log = logging.getLogger(__name__)


class ReviewError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _source(c: Candidate, actor: str) -> Source:
    return Source(candidate_id=c.id, document_id=c.document_id or "", chunk_id=c.chunk_id or "",
                  evidence=(c.evidence or "")[:500], confidence=c.confidence, approved_by=actor)


def apply_edits(s: Session, onto: Ontology, ws: str, c: Candidate, edits: dict[str, Any]) -> None:
    """Edit a pending candidate's payload; re-validates and (for entities) re-derives the node id."""
    if c.status != "pending":
        raise ReviewError("only pending candidates can be edited", 409)
    payload = {**c.payload}
    if c.kind == "entity":
        for k in ("class_name", "name", "properties", "aliases"):
            if k in edits:
                payload[k] = edits[k]
        props, errors = validate_entity(onto, payload["class_name"], payload["name"], payload.get("properties") or {})
        payload["properties"] = props
        if not errors and ("name" in edits or "class_name" in edits):
            c.entity_id = node_id(ws, class_root(onto, payload["class_name"]), normalize_name(payload["name"]))
            c.resolved_existing = s.get(EntityIndex, c.entity_id) is not None
    else:
        if "relation" in edits:
            payload["relation"] = edits["relation"]
        if "swap" in edits and edits["swap"]:
            payload["source"], payload["target"] = payload["target"], payload["source"]
        errors = validate_relation(onto, payload["source"]["class_name"], payload["relation"],
                                   payload["target"]["class_name"])
        rdef = onto.rel(payload["relation"])
        payload["view"] = rdef.view if rdef else "entity"
        c.entity_id = edge_id(ws, payload["source"]["entity_id"], payload["relation"], payload["target"]["entity_id"])
    c.payload = payload
    c.errors = errors


def _index_entity(s: Session, ws: str, node: GraphNode, llm: LLM | None) -> None:
    row = s.get(EntityIndex, node.id)
    search_text = " ".join([node.name, *node.aliases, node.class_name,
                            *[f"{k} {v}" for k, v in node.properties.items()]])
    if row is None:
        row = EntityIndex(id=node.id, workspace_id=ws, class_name=node.class_name, name=node.name,
                          norm=normalize_name(node.name), aliases=node.aliases, search_text=search_text)
        s.add(row)
    else:
        row.aliases = node.aliases
        row.search_text = search_text
    if llm is not None:
        try:
            emb = llm.embed([search_text])
            if emb:
                row.embedding = emb[0]
        except Exception:  # embeddings are best-effort
            log.warning("embedding failed for %s", node.id, exc_info=True)


def approve(
    s: Session, store: GraphStore, onto: Ontology, ws: str, c: Candidate, actor: str,
    *, cascade: bool = False, note: str = "", llm: LLM | None = None, auto: bool = False,
) -> Candidate:
    if c.status == "approved":
        return c
    if c.status != "pending":
        raise ReviewError(f"candidate is {c.status}", 409)
    # re-validate against the *current* ontology (it may have changed since extraction)
    if c.kind == "entity":
        p = c.payload
        props, errors = validate_entity(onto, p["class_name"], p["name"], p.get("properties") or {})
        if errors:
            c.errors = errors
            raise ReviewError("; ".join(errors), 422)
        node = store.upsert_node(ws, GraphNode(
            id=c.entity_id, class_name=p["class_name"], name=p["name"], properties=props,
            aliases=p.get("aliases") or [], sources=[_source(c, actor)],
        ))
        _index_entity(s, ws, node, llm)
    else:
        p = c.payload
        errors = validate_relation(onto, p["source"]["class_name"], p["relation"], p["target"]["class_name"])
        if errors:
            c.errors = errors
            raise ReviewError("; ".join(errors), 422)
        src_id, tgt_id = p["source"]["entity_id"], p["target"]["entity_id"]
        present = {n.id for n in store.get_nodes(ws, [src_id, tgt_id])}
        missing = [x for x in (src_id, tgt_id) if x not in present]
        if missing:
            if not cascade:
                raise ReviewError("relation endpoints are not in the graph yet; approve them first "
                                  "or use cascade=true", 409)
            for eid in missing:
                ec = s.scalars(select(Candidate).where(
                    Candidate.workspace_id == ws, Candidate.kind == "entity",
                    Candidate.entity_id == eid, Candidate.status == "pending",
                ).limit(1)).first()
                if ec is None:
                    raise ReviewError(f"no pending candidate for endpoint {eid}", 409)
                approve(s, store, onto, ws, ec, actor, note="cascade", llm=llm, auto=auto)
        rdef = onto.rel(p["relation"])
        store.upsert_edge(ws, GraphEdge(
            id=c.entity_id, source=src_id, target=tgt_id, relation=p["relation"],
            view=rdef.view if rdef else "entity", confidence=c.confidence, sources=[_source(c, actor)],
        ))
    c.status, c.reviewer, c.reviewed_at, c.review_note, c.errors = "approved", actor, now(), note, []
    audit(s, ws, actor, "candidate.auto_approve" if auto else "candidate.approve", c.kind, c.id,
          entity_id=c.entity_id, note=note)
    temporal.record_approvals(s, ws, [c], actor, note)       # bitemporal version + decision ledger
    return c


def approve_batch(s: Session, store: GraphStore, onto: Ontology, ws: str, cands: list[Candidate], actor: str,
                  *, auto: bool = True, note: str = "", llm: LLM | None = None) -> dict[str, str]:
    """Approve many pending candidates with one parallel graph write (`store.upsert_many`).

    Same validation, provenance, entity index and audit as `approve`, without one graph round trip per fact.
    Relation endpoints must already be in the graph or be entities of this batch (no cascade lookups); a relation
    whose endpoint failed stays pending with the error. Returns {candidate id: error} for what was not approved.
    Graph failures other than missing endpoints raise, so the caller's transaction rolls back and can retry.
    """
    failed: dict[str, str] = {}
    ents = [c for c in cands if c.kind == "entity" and c.status == "pending"]
    rels = [c for c in cands if c.kind != "entity" and c.status == "pending"]
    # cascade, in one query: pending entity candidates outside the batch that these relations need
    have = {c.entity_id for c in ents}
    need = sorted({c.payload[k]["entity_id"] for c in rels for k in ("source", "target")} - have)
    for i in range(0, len(need), 500):
        for c in s.scalars(select(Candidate).where(Candidate.workspace_id == ws, Candidate.kind == "entity",
                                                   Candidate.status == "pending",
                                                   Candidate.entity_id.in_(need[i:i + 500]))):
            if c.entity_id not in have:
                have.add(c.entity_id)
                ents.append(c)
    nodes: list[GraphNode] = []
    ok_ents: list[Candidate] = []
    for c in ents:
        p = c.payload
        props, errors = validate_entity(onto, p["class_name"], p["name"], p.get("properties") or {})
        if errors:
            c.errors, failed[c.id] = errors, "; ".join(errors)
            continue
        nodes.append(GraphNode(id=c.entity_id, class_name=p["class_name"], name=p["name"], properties=props,
                               aliases=p.get("aliases") or [], sources=[_source(c, actor)]))
        ok_ents.append(c)
    edges: list[GraphEdge] = []
    ok_rels: list[Candidate] = []
    for c in rels:
        p = c.payload
        errors = validate_relation(onto, p["source"]["class_name"], p["relation"], p["target"]["class_name"])
        if errors:
            c.errors, failed[c.id] = errors, "; ".join(errors)
            continue
        rdef = onto.rel(p["relation"])
        edges.append(GraphEdge(id=c.entity_id, source=p["source"]["entity_id"], target=p["target"]["entity_id"],
                               relation=p["relation"], view=rdef.view if rdef else "entity",
                               confidence=c.confidence, sources=[_source(c, actor)]))
        ok_rels.append(c)
    written, edge_errors = store.upsert_many(ws, nodes, edges)
    stamp = now()
    for c in ok_ents:
        _index_entity(s, ws, written.get(c.entity_id) or next(n for n in nodes if n.id == c.entity_id), llm)
    for c in ok_rels:
        if c.entity_id in edge_errors:
            msg = "relation endpoints are not in the graph"
            c.errors, failed[c.id] = [msg], msg
    for c in ok_ents + ok_rels:
        if c.id in failed:
            continue
        c.status, c.reviewer, c.reviewed_at, c.review_note, c.errors = "approved", actor, stamp, note, []
        audit(s, ws, actor, "candidate.auto_approve" if auto else "candidate.approve", c.kind, c.id,
              entity_id=c.entity_id, note=note)
    temporal.record_approvals(s, ws, [c for c in ok_ents + ok_rels if c.id not in failed], actor, note)
    return failed


def reject(s: Session, ws: str, c: Candidate, actor: str, note: str = "") -> Candidate:
    if c.status != "pending":
        raise ReviewError(f"candidate is {c.status}", 409)
    c.status, c.reviewer, c.reviewed_at, c.review_note = "rejected", actor, now(), note
    audit(s, ws, actor, "candidate.reject", c.kind, c.id, note=note)
    temporal.record_reject(s, ws, c, actor, note)
    return c


def auto_approve(s: Session, store: GraphStore, onto: Ontology, ws: str, cands: list[Candidate],
                 threshold: float | None, llm: LLM | None) -> int:
    if threshold is None:
        return 0
    n = 0
    ordered = sorted(cands, key=lambda c: 0 if c.kind == "entity" else 1)
    for c in ordered:
        if c.status == "pending" and not c.errors and c.evidence_verified and c.confidence >= threshold:
            try:
                approve(s, store, onto, ws, c, "system:auto", llm=llm, auto=True)
                n += 1
            except ReviewError:
                continue
    return n


def rebuild_graph(s: Session, store: GraphStore, onto: Ontology, ws: str, *, clear: bool = False,
                  llm: LLM | None = None) -> dict[str, int]:
    """Replay every approved fact from the relational store into the graph (disaster recovery / migration).

    Postgres keeps the full governed history, so the graph can always be rebuilt: after a lost Gremlin volume,
    when moving from the local Gremlin Server to Neptune, or when switching clouds. Idempotent."""
    if clear:
        store.clear(ws)
    out = {"nodes": 0, "edges": 0, "skipped": 0}
    page = 2000                                          # streamed: millions of facts never sit in memory at once

    def pages(kind: str):
        last = ""
        while True:
            rows = s.scalars(select(Candidate).where(
                Candidate.workspace_id == ws, Candidate.status == "approved", Candidate.kind == kind,
                Candidate.id > last).order_by(Candidate.id).limit(page)).all()
            if not rows:
                return
            yield rows
            last = rows[-1].id

    for rows in pages("entity"):
        nodes = []
        for c in rows:
            p = c.payload
            props, errors = validate_entity(onto, p["class_name"], p["name"], p.get("properties") or {})
            if errors:   # ontology changed since approval: keep the fact, drop properties that no longer validate
                props = {}
            nodes.append(GraphNode(id=c.entity_id, class_name=p["class_name"], name=p["name"], properties=props,
                                   aliases=p.get("aliases") or [], sources=[_source(c, c.reviewer or "system")]))
        store.bulk_upsert(ws, nodes, [])
        for n in {x.id: x for x in nodes}.values():
            _index_entity(s, ws, n, llm)
        s.flush()
        out["nodes"] += len(nodes)
    for rows in pages("relation"):
        edges = []
        for c in rows:
            p = c.payload
            rdef = onto.rel(p["relation"])
            edges.append(GraphEdge(id=c.entity_id, source=p["source"]["entity_id"], target=p["target"]["entity_id"],
                                   relation=p["relation"], view=rdef.view if rdef else p.get("view", "entity"),
                                   confidence=c.confidence, sources=[_source(c, c.reviewer or "system")]))
        res = store.bulk_upsert(ws, [], edges)
        out["edges"] += res["edges"]
        out["skipped"] += res["edge_errors"]
    temporal.record_rebuild(s, store, ws)                     # manual corrections outlive a rebuild
    return out
