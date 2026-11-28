"""Bitemporal fact versions and the decision ledger.

PostgreSQL / SQLite is the system of record for time; the graph store keeps only the current state.

Public functions other modules call:
  ledger_append(s, ws, actor, action, subject_type, subject_id, before=None, after=None, note="") -> LedgerEntry
  record_approvals(s, ws, candidates, actor, note="")   (called by pipeline/review.py after approve / approve_batch)
  record_reject(s, ws, candidate, actor, note="")       (called by pipeline/review.py after reject)
  record_rebuild(s, store, ws)                          (called by pipeline/review.py at the end of rebuild_graph)
  edge_periods(s, ws, element_ids) -> {id: [(valid_from, valid_to)]}   (current belief; used by reasoning)
  correct(...), retract(...), backfill(...), as_of(...), history(...), changes(...), neighborhood_as_of(...)
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
from collections.abc import Iterable
from typing import Any

from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import Session

from ..db import Candidate, EntityIndex, ExternalChunk, new_id, now
from ..graph.base import GraphNode, GraphStore, merge_aliases
from ..llm.base import LLM
from ..ontology.model import Ontology
from ..ontology.validate import validate_entity
from ..pipeline.normalize import normalize_name
from .models import FactVersion, LedgerEntry

log = logging.getLogger(__name__)

ACTIONS = ("approve", "reject", "correct", "retract", "merge", "unmerge", "derive", "ontology_change", "config_change")
REASONS = ("asserted", "corrected", "retracted", "derived")
FROM_KEYS = {"validfrom", "effectivedate", "effectivefrom", "asof", "startdate"}
TO_KEYS = {"validto", "validuntil", "effectiveto", "enddate", "expirydate", "expirationdate"}
DOC_KEYS = {"documentdate", "docdate", "publishedat", "publicationdate"}
GENESIS = ""                 # prev_hash of the first ledger row of a workspace
REPLACE_EDGE_LIMIT = 50_000  # a renamed node is re-created in the graph; refuse beyond this many neighbours
_IN = 500                    # ids per IN (...) list


class TemporalError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ── time helpers ─────────────────────────────────────────────────────────────
def utc(d: dt.datetime) -> dt.datetime:
    """Aware UTC datetime (SQLite hands back naive values, which were stored as UTC)."""
    return d.replace(tzinfo=dt.UTC) if d.tzinfo is None else d.astimezone(dt.UTC)


def iso(d: dt.datetime | None) -> str | None:
    return utc(d).isoformat() if d is not None else None


_PARTIAL = re.compile(r"^(\d{4})(?:-(\d{1,2}))?$")


def parse_time(value: Any) -> dt.datetime:
    """ISO date or datetime (also `2024`, `2024-03`, trailing `Z`); dates mean midnight UTC. Raises ValueError."""
    if isinstance(value, dt.datetime):
        return utc(value)
    if isinstance(value, dt.date):
        return dt.datetime(value.year, value.month, value.day, tzinfo=dt.UTC)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"not a date: {value!r}")
    v = value.strip()
    m = _PARTIAL.match(v)
    if m:
        return dt.datetime(int(m.group(1)), int(m.group(2) or 1), 1, tzinfo=dt.UTC)
    return utc(dt.datetime.fromisoformat(v))


def _try_time(value: Any) -> dt.datetime | None:
    try:
        return parse_time(value)
    except (ValueError, TypeError, OverflowError):
        return None


def _stated(payload: dict[str, Any], keys: set[str]) -> dt.datetime | None:
    """First parseable date under one of `keys`, in the payload itself and then in its properties."""
    props = payload.get("properties")
    for d in (payload, props if isinstance(props, dict) else {}):
        for k, v in d.items():
            if re.sub(r"[_\-\s]", "", str(k)).lower() in keys and (t := _try_time(v)) is not None:
                return t
    return None


def stated_validity(payload: dict[str, Any]) -> tuple[dt.datetime | None, dt.datetime | None]:
    """(valid_from, valid_to) a candidate states about itself; the document date is the fallback for valid_from."""
    return _stated(payload, FROM_KEYS) or _stated(payload, DOC_KEYS), _stated(payload, TO_KEYS)


# ── ledger ───────────────────────────────────────────────────────────────────
def _plain(value: Any) -> Any:
    """JSON-safe copy (what the database will hand back), so the stored hash can be recomputed later."""
    return None if value is None else json.loads(json.dumps(value, default=str, ensure_ascii=False))


def _canonical(seq: int, ws: str, at: dt.datetime, actor: str, action: str, subject_type: str, subject_id: str,
               before: Any, after: Any, note: str) -> str:
    return json.dumps({"seq": seq, "workspace_id": ws, "at": utc(at).isoformat(timespec="microseconds"),
                       "actor": actor, "action": action, "subject_type": subject_type, "subject_id": subject_id,
                       "before": before, "after": after, "note": note},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


def row_hash(prev_hash: str, canonical: str) -> str:
    return hashlib.sha256((prev_hash + canonical).encode()).hexdigest()


def _entry_hash(e: LedgerEntry) -> str:
    return row_hash(e.prev_hash, _canonical(e.seq, e.workspace_id, e.at, e.actor, e.action, e.subject_type,
                                            e.subject_id, e.before, e.after, e.note))


def _ledger_head(s: Session, ws: str) -> tuple[int, str]:
    if s.get_bind().dialect.name == "postgresql":  # pragma: no cover - serialises appenders of one workspace
        s.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"temporal_ledger:{ws}"})
    row = s.execute(select(LedgerEntry.seq, LedgerEntry.hash).where(LedgerEntry.workspace_id == ws)
                    .order_by(LedgerEntry.seq.desc()).limit(1)).first()
    return (row[0], row[1]) if row else (0, GENESIS)


def ledger_append_many(s: Session, ws: str, entries: Iterable[dict[str, Any]]) -> list[LedgerEntry]:
    """Append several rows with one head lookup. Each entry: actor, action, subject_type, subject_id and
    optional before, after, note, at."""
    entries = list(entries)
    if not entries:
        return []
    for e in entries:
        if e["action"] not in ACTIONS:
            raise ValueError(f"unknown ledger action '{e['action']}' (use one of: {', '.join(ACTIONS)})")
    seq, prev = _ledger_head(s, ws)
    stamp = now()
    rows = []
    for e in entries:
        seq += 1
        at = utc(e.get("at") or stamp)
        before, after = _plain(e.get("before")), _plain(e.get("after"))
        actor, stype, sid = str(e.get("actor") or "")[:200], str(e.get("subject_type") or "")[:30], \
            str(e.get("subject_id") or "")[:200]
        note = str(e.get("note") or "")
        h = row_hash(prev, _canonical(seq, ws, at, actor, e["action"], stype, sid, before, after, note))
        rows.append(LedgerEntry(seq=seq, workspace_id=ws, at=at, actor=actor, action=e["action"], subject_type=stype,
                                subject_id=sid, before=before, after=after, note=note, prev_hash=prev, hash=h))
        prev = h
    s.add_all(rows)
    s.flush()
    return rows


def ledger_append(s: Session, ws: str, actor: str, action: str, subject_type: str, subject_id: str,
                  before: Any = None, after: Any = None, note: str = "") -> LedgerEntry:
    """Append one decision to the workspace's hash-chained ledger (inside the caller's transaction).

    action: approve | reject | correct | retract | merge | unmerge | derive | ontology_change | config_change.
    before / after: small JSON-serialisable dicts (or None). Raises ValueError for an unknown action."""
    return ledger_append_many(s, ws, [{"actor": actor, "action": action, "subject_type": subject_type,
                                       "subject_id": subject_id, "before": before, "after": after, "note": note}])[0]


def ledger_out(e: LedgerEntry) -> dict[str, Any]:
    return {"seq": e.seq, "workspace_id": e.workspace_id, "at": iso(e.at), "actor": e.actor, "action": e.action,
            "subject_type": e.subject_type, "subject_id": e.subject_id, "before": e.before, "after": e.after,
            "note": e.note, "prev_hash": e.prev_hash, "hash": e.hash}


def ledger_list(s: Session, ws: str, *, subject_id: str | None = None, action: str | None = None,
                actor: str | None = None, since: dt.datetime | None = None, before_seq: int | None = None,
                limit: int = 100) -> dict[str, Any]:
    conds = [LedgerEntry.workspace_id == ws]
    if subject_id:
        conds.append(LedgerEntry.subject_id == subject_id)
    if action:
        conds.append(LedgerEntry.action == action)
    if actor:
        conds.append(LedgerEntry.actor == actor)
    if since is not None:
        conds.append(LedgerEntry.at >= utc(since))
    total = s.scalar(select(func.count()).select_from(LedgerEntry).where(*conds)) or 0
    if before_seq is not None:
        conds.append(LedgerEntry.seq < before_seq)
    rows = s.scalars(select(LedgerEntry).where(*conds).order_by(LedgerEntry.seq.desc()).limit(limit)).all()
    return {"total": total, "entries": [ledger_out(e) for e in rows],
            "next_before_seq": rows[-1].seq if len(rows) == limit and rows[-1].seq > 1 else None}


def ledger_verify(s: Session, ws: str, page: int = 2000) -> dict[str, Any]:
    """Recompute the chain from the first row; report the first row that does not fit."""
    checked, prev, last_seq = 0, GENESIS, 0
    broken: dict[str, Any] | None = None
    while broken is None:
        rows = s.scalars(select(LedgerEntry).where(LedgerEntry.workspace_id == ws, LedgerEntry.seq > last_seq)
                         .order_by(LedgerEntry.seq).limit(page)).all()
        if not rows:
            break
        for e in rows:
            if e.seq != last_seq + 1:
                broken = {"seq": e.seq, "problem": f"row {last_seq + 1} is missing (rows were deleted)"}
            elif e.prev_hash != prev:
                broken = {"seq": e.seq, "problem": "prev_hash does not match the previous row "
                                                   "(a row was changed, removed or inserted)"}
            elif _entry_hash(e) != e.hash:
                broken = {"seq": e.seq, "problem": "content does not match its hash (the row was changed)"}
            if broken:
                break
            checked, prev, last_seq = checked + 1, e.hash, e.seq
    return {"ok": broken is None, "checked": checked, "head_seq": last_seq, "head_hash": prev,
            "first_broken": broken}


# ── fact versions: snapshots ─────────────────────────────────────────────────
def _props(p: dict[str, Any]) -> dict[str, Any]:
    props = p.get("properties")
    return {k: v for k, v in props.items() if v is not None} if isinstance(props, dict) else {}


def snapshot(c: Candidate) -> dict[str, Any]:
    """What a candidate says, in the shape stored in a version payload."""
    p = c.payload or {}
    if c.kind == "entity":
        name = str(p.get("name") or "")
        return {"class_name": p.get("class_name") or "", "name": name,
                "aliases": merge_aliases([], list(p.get("aliases") or []), name), "properties": _props(p)}

    def end(x: dict[str, Any]) -> dict[str, Any]:
        return {"id": x.get("entity_id") or "", "name": x.get("name") or "", "class_name": x.get("class_name") or ""}

    return {"relation": p.get("relation") or "", "source": end(p.get("source") or {}),
            "target": end(p.get("target") or {}), "view": p.get("view") or "entity", "properties": _props(p)}


def merged_payload(kind: str, old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """An element approved again: the graph keeps the first name/class, adds properties and aliases. Same here."""
    if kind == "entity":
        return {"class_name": old.get("class_name") or new["class_name"], "name": old.get("name") or new["name"],
                "aliases": merge_aliases(list(old.get("aliases") or []), [new["name"], *new["aliases"]],
                                         old.get("name") or new["name"]),
                "properties": {**(old.get("properties") or {}), **new["properties"]}}
    return {**old, "properties": {**(old.get("properties") or {}), **new["properties"]}}


def _columns(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    if kind == "entity":
        return {"class_name": str(payload.get("class_name") or "")[:100], "name": str(payload.get("name") or "")[:500],
                "source_id": None, "target_id": None}
    src, tgt = payload.get("source") or {}, payload.get("target") or {}
    return {"class_name": str(payload.get("relation") or "")[:100],
            "name": f"{src.get('name', '')} {payload.get('relation', '')} {tgt.get('name', '')}"[:500],
            "source_id": src.get("id") or None, "target_id": tgt.get("id") or None}


def version_out(v: FactVersion) -> dict[str, Any]:
    return {"id": v.id, "element_id": v.element_id, "kind": v.kind, "class_name": v.class_name, "name": v.name,
            "payload": v.payload, "valid_from": iso(v.valid_from), "valid_to": iso(v.valid_to),
            "recorded_at": iso(v.recorded_at), "retired_at": iso(v.retired_at), "supersedes_id": v.supersedes_id,
            "superseded_by_id": v.superseded_by_id, "reason": v.reason, "manual": v.manual, "actor": v.actor,
            "candidate_id": v.candidate_id, "product": v.product, "version": v.version, "note": v.note,
            "current": v.retired_at is None}


def current_versions(s: Session, ws: str, element_ids: Iterable[str]) -> dict[str, FactVersion]:
    """The currently believed version of each element (one query per 500 ids)."""
    ids = sorted({i for i in element_ids if i})
    out: dict[str, FactVersion] = {}
    for i in range(0, len(ids), _IN):
        for v in s.scalars(select(FactVersion).where(FactVersion.workspace_id == ws, FactVersion.retired_at.is_(None),
                                                     FactVersion.element_id.in_(ids[i:i + _IN]))):
            out[v.element_id] = v
    return out


def edge_periods(s: Session, ws: str, edge_ids: list[str]) -> dict[str, list[tuple[dt.datetime, dt.datetime | None]]]:
    """{element id: [(valid_from, valid_to)]} for what is believed now (used by the reasoning module's conflict
    scan; works for node ids too). Elements without a version are left out."""
    return {eid: [(utc(v.valid_from), utc(v.valid_to) if v.valid_to else None)]
            for eid, v in current_versions(s, ws, edge_ids).items()}


def _scope_tags(s: Session, ws: str, cands: list[Candidate]) -> dict[str, tuple[str, str]]:
    """{chunk id: (product, version)} from the imported RAG chunks, where a chunk belongs to exactly one."""
    chunk_ids = sorted({c.chunk_id for c in cands if c.chunk_id})
    seen: dict[str, set[tuple[str, str]]] = {}
    for i in range(0, len(chunk_ids), _IN):
        for cid, product, version in s.execute(
                select(ExternalChunk.chunk_id, ExternalChunk.product, ExternalChunk.version)
                .where(ExternalChunk.workspace_id == ws, ExternalChunk.chunk_id.in_(chunk_ids[i:i + _IN])).distinct()):
            seen.setdefault(cid, set()).add((product or "", version or ""))
    out: dict[str, tuple[str, str]] = {}
    for cid, tags in seen.items():
        products, versions = {t[0] for t in tags}, {t[1] for t in tags}
        out[cid] = (products.pop() if len(products) == 1 else "", versions.pop() if len(versions) == 1 else "")
    return out


def _tags(c: Candidate, scope: dict[str, tuple[str, str]]) -> tuple[str, str]:
    p = c.payload or {}
    props = p.get("properties") if isinstance(p.get("properties"), dict) else {}
    chunk = scope.get(c.chunk_id or "", ("", ""))
    product = p.get("product") or props.get("product") or chunk[0]
    version = p.get("version") or props.get("version") or chunk[1]
    return str(product or "")[:100], str(version or "")[:50]


def _supersede(old: FactVersion, new: FactVersion) -> None:
    old.retired_at, old.superseded_by_id, new.supersedes_id = new.recorded_at, new.id, old.id


# ── recording (hooks called from pipeline/review.py) ─────────────────────────
def record_approvals(s: Session, ws: str, cands: list[Candidate], actor: str, note: str = "", *,
                     historical: bool = False, ledger: bool = True) -> list[FactVersion]:
    """Write a version for every approved candidate: first approval → `asserted` (or `derived`); the same element
    approved again with something new → `corrected`, closing and linking the previous version.

    Query cost is per batch, not per fact: one current-version lookup and one scope lookup per 500 facts, one
    ledger head lookup, then bulk inserts. `historical` (backfill) dates versions at the original review time."""
    cands = [c for c in cands if c.entity_id]
    if not cands:
        return []
    with s.no_autoflush:
        current = current_versions(s, ws, (c.entity_id for c in cands))
        scope = _scope_tags(s, ws, cands)
    stamp = now()
    created: list[FactVersion] = []
    entries: list[dict[str, Any]] = []
    for c in cands:
        eid = c.entity_id
        assert eid is not None
        when = utc(c.reviewed_at or c.created_at or stamp) if historical else stamp
        who = (c.reviewer or actor) if historical else actor
        snap = snapshot(c)
        vf, vt = stated_validity(c.payload or {})
        product, version = _tags(c, scope)
        cur = current.get(eid)
        if cur is None:
            reason = "derived" if (c.payload or {}).get("derived") else "asserted"
            v = FactVersion(id=new_id(), workspace_id=ws, element_id=eid, kind=c.kind, payload=snap,
                            valid_from=vf or when, valid_to=vt, recorded_at=when, reason=reason, actor=who,
                            candidate_id=c.id, product=product, version=version, note=note, **_columns(c.kind, snap))
        else:
            payload = merged_payload(c.kind, cur.payload or {}, snap)
            new_from, new_to = vf or utc(cur.valid_from), vt or (utc(cur.valid_to) if cur.valid_to else None)
            same_time = new_from == utc(cur.valid_from) and new_to == (utc(cur.valid_to) if cur.valid_to else None)
            if payload == cur.payload and same_time:
                v = None                                 # another mention of what is already believed
            else:
                when = max(when, utc(cur.recorded_at))
                v = FactVersion(id=new_id(), workspace_id=ws, element_id=eid, kind=c.kind, payload=payload,
                                valid_from=new_from, valid_to=new_to, recorded_at=when, reason="corrected",
                                manual=cur.manual, actor=who, candidate_id=c.id, product=product or cur.product,
                                version=version or cur.version, note=note, **_columns(c.kind, payload))
                _supersede(cur, v)
        if v is not None:
            created.append(v)
            current[eid] = v
        if ledger:
            live = v or cur
            assert live is not None
            entries.append({"actor": who, "action": "derive" if live.reason == "derived" and v is not None else "approve",
                            "subject_type": c.kind, "subject_id": eid, "note": note,
                            "before": {"version_id": cur.id} if cur is not None and v is not None else None,
                            "after": {"candidate_id": c.id, "version_id": live.id,
                                      "reason": v.reason if v is not None else "unchanged"}})
    s.add_all(created)
    ledger_append_many(s, ws, entries)
    return created


def record_reject(s: Session, ws: str, c: Candidate, actor: str, note: str = "") -> None:
    """A pending candidate was rejected: it never became a fact, so only the ledger records the decision."""
    ledger_append(s, ws, actor, "reject", c.kind, c.entity_id or c.id, after={"candidate_id": c.id}, note=note)


def record_rebuild(s: Session, store: GraphStore, ws: str) -> int:
    """After a graph rebuild from candidates: put manual corrections back (the replay only knows what was
    extracted). Retracted facts are not replayed at all, because retract marks their candidates rejected."""
    n, last = 0, ""
    while True:
        rows = s.scalars(select(FactVersion).where(
            FactVersion.workspace_id == ws, FactVersion.retired_at.is_(None), FactVersion.manual.is_(True),
            FactVersion.kind == "entity", FactVersion.id > last).order_by(FactVersion.id).limit(500)).all()
        if not rows:
            return n
        for v in rows:
            _write_node(store, ws, v.element_id, v.payload, replace=True)
            n += 1
        last = rows[-1].id


# ── graph + index writes for corrections ─────────────────────────────────────
def _write_node(store: GraphStore, ws: str, element_id: str, payload: dict[str, Any], *, replace: bool) -> GraphNode:
    """Bring the graph node in line with a corrected payload. Stores merge on upsert (they keep the first name and
    never drop a property), so a rename or a removed property re-creates the node and re-attaches its relations."""
    node = GraphNode(id=element_id, class_name=payload["class_name"], name=payload["name"],
                     properties=dict(payload.get("properties") or {}), aliases=list(payload.get("aliases") or []))
    old = store.get_node(ws, element_id)
    if old is None or not replace:
        return store.upsert_node(ws, node)
    if (old.name, old.class_name, old.properties) == (node.name, node.class_name, node.properties) \
            and old.aliases == node.aliases:
        return old
    sub = store.neighborhood(ws, [element_id], depth=1, limit=REPLACE_EDGE_LIMIT)
    if len(sub.nodes) >= REPLACE_EDGE_LIMIT:
        raise TemporalError("this entity has too many relations to rename or remove properties in place; "
                            "correct only property values, or retract and re-approve it", 409)
    edges = [e for e in sub.edges if element_id in (e.source, e.target)]
    store.delete_node(ws, element_id)
    written = store.upsert_node(ws, node.model_copy(update={"sources": old.sources}))
    for e in edges:
        store.upsert_edge(ws, e)
    return written


def _reindex(s: Session, ws: str, element_id: str, payload: dict[str, Any], llm: LLM | None) -> None:
    props, aliases = payload.get("properties") or {}, list(payload.get("aliases") or [])
    search_text = " ".join([payload["name"], *aliases, payload["class_name"], *[f"{k} {v}" for k, v in props.items()]])
    row = s.get(EntityIndex, element_id)
    if row is None:
        row = EntityIndex(id=element_id, workspace_id=ws)
        s.add(row)
    row.class_name, row.name, row.norm = payload["class_name"], payload["name"], normalize_name(payload["name"])
    row.aliases, row.search_text = aliases, search_text
    if llm is not None:
        try:
            emb = llm.embed([search_text])
            if emb:
                row.embedding = emb[0]
        except Exception:  # embeddings are best-effort
            log.warning("embedding failed for %s", element_id, exc_info=True)


# ── corrections and retractions ──────────────────────────────────────────────
ENTITY_PATCH = {"name", "class_name", "properties", "aliases"}
RELATION_PATCH = {"properties"}


def _patched(cur: FactVersion, patch: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """(new payload, something was removed or renamed). `properties` is merged; a null value removes the key."""
    allowed = ENTITY_PATCH if cur.kind == "entity" else RELATION_PATCH
    unknown = sorted(set(patch) - allowed)
    if unknown:
        hint = ("" if cur.kind == "entity" else " To change a relation's type or endpoints, retract it and approve "
                                                 "the right one.")
        raise TemporalError(f"cannot correct {', '.join(unknown)} on a {cur.kind}; allowed: "
                            f"{', '.join(sorted(allowed))}.{hint}", 422)
    payload = json.loads(json.dumps(cur.payload or {}))
    removed = False
    if "properties" in patch:
        if not isinstance(patch["properties"], dict):
            raise TemporalError("properties must be an object", 422)
        props = dict(payload.get("properties") or {})
        for k, v in patch["properties"].items():
            if v is None:
                removed = props.pop(k, None) is not None or removed
            else:
                props[k] = v
        payload["properties"] = props
    for k in ("name", "class_name"):
        if k in patch:
            if not isinstance(patch[k], str) or not patch[k].strip():
                raise TemporalError(f"{k} must be a non-empty text", 422)
            removed = removed or payload.get(k) != patch[k].strip()
            payload[k] = patch[k].strip()
    if "aliases" in patch:
        if not isinstance(patch["aliases"], list):
            raise TemporalError("aliases must be a list", 422)
        new_aliases = merge_aliases([], [str(a) for a in patch["aliases"]], payload["name"])
        removed = removed or new_aliases != list(payload.get("aliases") or [])
        payload["aliases"] = new_aliases
    return payload, removed


def correct(s: Session, store: GraphStore, onto: Ontology, ws: str, element_id: str, actor: str, *,
            patch: dict[str, Any] | None = None, valid_from: dt.datetime | None = None,
            valid_to: dt.datetime | None = None, clear_valid_to: bool = False, note: str = "",
            llm: LLM | None = None) -> FactVersion:
    """Replace the current version of a fact by a corrected one (payload and / or valid time). The old version is
    closed (retired_at) and linked, never changed. Entities are updated in the graph and the entity index."""
    cur = current_versions(s, ws, [element_id]).get(element_id)
    if cur is None:
        raise TemporalError("no current version of this fact (unknown id, or it was retracted)", 404)
    payload, removed = _patched(cur, patch or {})
    if cur.kind == "entity" and payload != cur.payload:
        props, errors = validate_entity(onto, payload["class_name"], payload["name"], payload.get("properties") or {})
        if errors:
            raise TemporalError("; ".join(errors), 422)
        payload["properties"] = {k: v for k, v in props.items() if v is not None}
    new_from = utc(valid_from) if valid_from is not None else utc(cur.valid_from)
    new_to = None if clear_valid_to else utc(valid_to) if valid_to is not None else \
        (utc(cur.valid_to) if cur.valid_to else None)
    if new_to is not None and new_to <= new_from:
        raise TemporalError("valid_to must be after valid_from", 422)
    old_to = utc(cur.valid_to) if cur.valid_to else None
    if payload == cur.payload and new_from == utc(cur.valid_from) and new_to == old_to:
        raise TemporalError("nothing to correct: the payload and the valid period are unchanged", 409)
    before = {"version_id": cur.id, "payload": cur.payload, "valid_from": iso(cur.valid_from),
              "valid_to": iso(cur.valid_to)}
    if cur.kind == "entity" and payload != cur.payload:
        _write_node(store, ws, element_id, payload, replace=removed)
        _reindex(s, ws, element_id, payload, llm)
    v = FactVersion(id=new_id(), workspace_id=ws, element_id=element_id, kind=cur.kind, payload=payload,
                    valid_from=new_from, valid_to=new_to, recorded_at=max(now(), utc(cur.recorded_at)),
                    reason="corrected", manual=cur.manual or payload != cur.payload, actor=actor,
                    candidate_id=cur.candidate_id, product=cur.product, version=cur.version, note=note,
                    **_columns(cur.kind, payload))
    _supersede(cur, v)
    s.add(v)
    ledger_append(s, ws, actor, "correct", cur.kind, element_id, before=before,
                  after={"version_id": v.id, "payload": payload, "valid_from": iso(new_from), "valid_to": iso(new_to)},
                  note=note)
    return v


def retract(s: Session, store: GraphStore, ws: str, element_id: str, actor: str, note: str = "") -> list[FactVersion]:
    """Stop believing a fact: its version is retired and followed by a `retracted` marker, the element leaves the
    graph (through the GraphStore) and its candidates become `rejected`, so a rebuild does not bring it back.
    Retracting an entity also retracts the relations attached to it. Returns the markers written."""
    cur = current_versions(s, ws, [element_id]).get(element_id)
    if cur is None:
        raise TemporalError("no current version of this fact (unknown id, or already retracted)", 404)
    doomed = [cur]
    if cur.kind == "entity":
        doomed += s.scalars(select(FactVersion).where(
            FactVersion.workspace_id == ws, FactVersion.retired_at.is_(None), FactVersion.kind == "relation",
            or_(FactVersion.source_id == element_id, FactVersion.target_id == element_id))).all()
    stamp = now()
    markers, entries = [], []
    for old in doomed:
        when = max(stamp, utc(old.recorded_at))
        why = note if old is cur else f"endpoint {element_id} retracted" + (f": {note}" if note else "")
        m = FactVersion(id=new_id(), workspace_id=ws, element_id=old.element_id, kind=old.kind, payload=old.payload,
                        valid_from=old.valid_from, valid_to=old.valid_to, recorded_at=when, retired_at=when,
                        reason="retracted", manual=old.manual, actor=actor, candidate_id=old.candidate_id,
                        product=old.product, version=old.version, note=why, class_name=old.class_name, name=old.name,
                        source_id=old.source_id, target_id=old.target_id)
        _supersede(old, m)
        markers.append(m)
        entries.append({"actor": actor, "action": "retract", "subject_type": old.kind, "subject_id": old.element_id,
                        "before": {"version_id": old.id, "payload": old.payload}, "after": {"version_id": m.id},
                        "note": why})
    s.add_all(markers)
    ids = [m.element_id for m in markers]
    for i in range(0, len(ids), _IN):
        for c in s.scalars(select(Candidate).where(Candidate.workspace_id == ws, Candidate.status == "approved",
                                                   Candidate.entity_id.in_(ids[i:i + _IN]))):
            c.status, c.review_note = "rejected", f"retracted by {actor}" + (f": {note}" if note else "")
    if cur.kind == "entity":
        store.delete_node(ws, element_id)             # the store drops the node's relations with it
        row = s.get(EntityIndex, element_id)
        if row is not None:
            s.delete(row)
    else:
        store.delete_edge(ws, element_id)
    ledger_append_many(s, ws, entries)
    return markers


def backfill(s: Session, ws: str, actor: str, page: int = 1000) -> dict[str, int]:
    """First versions for approved candidates of elements that have no version yet, dated at their review time.
    Safe to run again: elements that already have versions (from approvals, corrections or an earlier run) are
    left alone."""
    out = {"scanned": 0, "created": 0, "skipped": 0}
    mine: set[str] = set()                # elements versioned by this run (several candidates may describe one)
    last = ""
    while True:
        rows = s.scalars(select(Candidate).where(
            Candidate.workspace_id == ws, Candidate.status == "approved", Candidate.entity_id.is_not(None),
            Candidate.id > last).order_by(Candidate.id).limit(page)).all()
        if not rows:
            break
        last = rows[-1].id
        out["scanned"] += len(rows)
        ids = sorted({c.entity_id for c in rows if c.entity_id not in mine})
        have: set[str] = set()
        for i in range(0, len(ids), _IN):
            have.update(s.scalars(select(FactVersion.element_id).where(
                FactVersion.workspace_id == ws, FactVersion.element_id.in_(ids[i:i + _IN])).distinct()))
        todo = sorted((c for c in rows if c.entity_id not in have),
                      key=lambda c: (utc(c.reviewed_at or c.created_at), c.id))
        out["skipped"] += len(rows) - len(todo)
        out["created"] += len(record_approvals(s, ws, todo, actor, note="backfill", historical=True, ledger=False))
        mine.update(c.entity_id for c in todo)
        s.flush()
    if out["created"]:
        ledger_append(s, ws, actor, "config_change", "temporal", "backfill", after=dict(out),
                      note="first versions created for facts approved before the temporal module")
    return out


# ── queries ──────────────────────────────────────────────────────────────────
def _as_of(ws: str, valid_at: dt.datetime, known_at: dt.datetime) -> list[Any]:
    return [FactVersion.workspace_id == ws,
            FactVersion.recorded_at <= known_at,
            or_(FactVersion.retired_at.is_(None), FactVersion.retired_at > known_at),
            FactVersion.valid_from <= valid_at,
            or_(FactVersion.valid_to.is_(None), FactVersion.valid_to > valid_at)]


def as_of(s: Session, ws: str, *, valid_at: dt.datetime | None = None, known_at: dt.datetime | None = None,
          class_name: str | None = None, q: str | None = None, kind: str | None = None, product: str | None = None,
          version: str | None = None, limit: int = 100, offset: int = 0) -> dict[str, Any]:
    """Facts that held at `valid_at`, as the system believed them at `known_at` (both default to now)."""
    stamp = now()
    valid_at, known_at = utc(valid_at or stamp), utc(known_at or stamp)
    conds = _as_of(ws, valid_at, known_at)
    if class_name:
        conds.append(FactVersion.class_name == class_name)
    if kind:
        conds.append(FactVersion.kind == kind)
    if product:
        conds.append(FactVersion.product == product)
    if version:
        conds.append(FactVersion.version == version)
    if q and q.strip():
        like = "%" + q.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        conds.append(func.lower(FactVersion.name).like(like, escape="\\"))
    total = s.scalar(select(func.count()).select_from(FactVersion).where(*conds)) or 0
    rows = s.scalars(select(FactVersion).where(*conds).order_by(FactVersion.name, FactVersion.id)
                     .limit(limit).offset(offset)).all()
    return {"valid_at": iso(valid_at), "known_at": iso(known_at), "total": total,
            "facts": [version_out(v) for v in rows]}


def history(s: Session, ws: str, element_id: str) -> list[dict[str, Any]]:
    """Every version of one fact, oldest first."""
    rows = s.scalars(select(FactVersion).where(FactVersion.workspace_id == ws, FactVersion.element_id == element_id)
                     .order_by(FactVersion.recorded_at, FactVersion.id)).all()
    known = {v.id for v in rows}
    by_prev = {v.supersedes_id: v for v in rows if v.supersedes_id}
    ordered: list[FactVersion] = []
    for v in rows:                         # each chain start, then its successors (timestamps can tie)
        node: FactVersion | None = v if v.supersedes_id not in known else None
        while node is not None:
            ordered.append(node)
            node = by_prev.get(node.id)
    return [version_out(v) for v in ordered]


def _diff(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    out = []
    for k in sorted(set(old) | set(new)):
        a, b = old.get(k), new.get(k)
        if a == b:
            continue
        if isinstance(a, dict) and isinstance(b, dict):
            out += [f"{k}.{x}" for x in sorted(set(a) | set(b)) if a.get(x) != b.get(x)]
        else:
            out.append(k)
    return out


def changes(s: Session, ws: str, since: dt.datetime, until: dt.datetime | None = None, *, by: str = "recorded",
            limit: int = 200) -> dict[str, Any]:
    """What was added / corrected / retracted in [since, until).

    by="recorded": what the system learned in the period (decisions made then).
    by="valid":    what changed in the world in the period according to what is believed now: facts that started
                   to hold (added), corrected facts whose validity starts in it, facts that stopped holding
                   (retracted = their valid_to falls in it)."""
    since, until = utc(since), utc(until or now())
    if until <= since:
        raise TemporalError("until must be after since", 422)
    base = [FactVersion.workspace_id == ws]
    if by == "recorded":
        window = [FactVersion.recorded_at >= since, FactVersion.recorded_at < until]
        groups = {"added": [*window, FactVersion.supersedes_id.is_(None), FactVersion.reason != "retracted"],
                  "corrected": [*window, FactVersion.reason == "corrected"],
                  "retracted": [*window, FactVersion.reason == "retracted"]}
        order = FactVersion.recorded_at
    elif by == "valid":
        believed = FactVersion.retired_at.is_(None)
        starts = [believed, FactVersion.valid_from >= since, FactVersion.valid_from < until]
        groups = {"added": [*starts, FactVersion.reason != "corrected"],
                  "corrected": [*starts, FactVersion.reason == "corrected"],
                  "retracted": [believed, FactVersion.valid_to >= since, FactVersion.valid_to < until]}
        order = FactVersion.valid_from
    else:
        raise TemporalError("by must be 'recorded' or 'valid'", 422)
    out: dict[str, Any] = {"since": iso(since), "until": iso(until), "by": by, "limit": limit, "counts": {}}
    listed: dict[str, list[FactVersion]] = {}
    for key, conds in groups.items():
        out["counts"][key] = s.scalar(select(func.count()).select_from(FactVersion).where(*base, *conds)) or 0
        listed[key] = list(s.scalars(select(FactVersion).where(*base, *conds).order_by(order, FactVersion.id)
                                     .limit(limit)).all())
    prev_ids = sorted({v.supersedes_id for rows in listed.values() for v in rows if v.supersedes_id})
    prev: dict[str, FactVersion] = {}
    for i in range(0, len(prev_ids), _IN):
        prev.update({v.id: v for v in s.scalars(select(FactVersion).where(FactVersion.id.in_(prev_ids[i:i + _IN])))})
    for key, rows in listed.items():
        items = []
        for v in rows:
            item = version_out(v)
            old = prev.get(v.supersedes_id or "")
            if old is not None and key != "added":
                item["previous"] = {"id": old.id, "payload": old.payload, "valid_from": iso(old.valid_from),
                                    "valid_to": iso(old.valid_to)}
                item["changed"] = _diff(old.payload or {}, v.payload or {}) + [
                    k for k in ("valid_from", "valid_to") if iso(getattr(old, k)) != iso(getattr(v, k))]
            items.append(item)
        out[key] = items
    out["truncated"] = any(out["counts"][k] > len(listed[k]) for k in listed)
    return out


def neighborhood_as_of(s: Session, ws: str, ids: list[str], *, valid_at: dt.datetime | None = None,
                       known_at: dt.datetime | None = None, depth: int = 1, limit: int = 300) -> dict[str, Any]:
    """Nodes and edges around `ids` as of a date, rebuilt from versions (the live graph is not read)."""
    stamp = now()
    valid_at, known_at = utc(valid_at or stamp), utc(known_at or stamp)
    conds = _as_of(ws, valid_at, known_at)

    def load_nodes(want: Iterable[str]) -> dict[str, FactVersion]:
        want, got = sorted(set(want)), {}
        for i in range(0, len(want), _IN):
            for v in s.scalars(select(FactVersion).where(*conds, FactVersion.kind == "entity",
                                                         FactVersion.element_id.in_(want[i:i + _IN]))):
                got[v.element_id] = v
        return got

    nodes = load_nodes(ids)
    seeds = [i for i in dict.fromkeys(ids) if i in nodes]
    edges: dict[str, FactVersion] = {}
    frontier = list(nodes)
    truncated = False
    for _ in range(max(depth, 0)):
        if not frontier or truncated:
            break
        found: dict[str, FactVersion] = {}
        for i in range(0, len(frontier), _IN):
            part = frontier[i:i + _IN]
            for v in s.scalars(select(FactVersion).where(
                    *conds, FactVersion.kind == "relation",
                    or_(FactVersion.source_id.in_(part), FactVersion.target_id.in_(part)))
                    .order_by(FactVersion.id).limit(limit * 20)):
                found.setdefault(v.element_id, v)
        ends = {x for v in found.values() for x in (v.source_id, v.target_id) if x and x not in nodes}
        fresh = load_nodes(ends)
        frontier = []
        for nid in sorted(fresh):
            if len(nodes) >= limit:
                truncated = True
                break
            nodes[nid] = fresh[nid]
            frontier.append(nid)
        for eid, v in found.items():       # an edge is shown only when both ends existed on that date
            if v.source_id in nodes and v.target_id in nodes:
                edges[eid] = v

    def meta(v: FactVersion) -> dict[str, Any]:
        return {"version_id": v.id, "valid_from": iso(v.valid_from), "valid_to": iso(v.valid_to),
                "recorded_at": iso(v.recorded_at), "reason": v.reason}

    return {
        "valid_at": iso(valid_at), "known_at": iso(known_at), "result_ids": seeds, "truncated": truncated,
        "nodes": [{"id": v.element_id, "class_name": v.class_name, "name": v.payload.get("name", v.name),
                   "properties": v.payload.get("properties") or {}, "aliases": v.payload.get("aliases") or [],
                   **meta(v)} for v in nodes.values()],
        "edges": [{"id": v.element_id, "source": v.source_id, "target": v.target_id, "relation": v.class_name,
                   "view": v.payload.get("view", "entity"), "properties": v.payload.get("properties") or {},
                   **meta(v)} for v in edges.values()],
    }
