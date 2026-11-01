"""Index metadata -> governed graph, without an LLM.

Documentation indexes built from DITA / PDF / HTML usually carry structured fields on every chunk: application,
task environment, command context, product, topic type and id. Those already name the main entities and how they
connect, so they become graph facts directly:

* each value of a mapped field is an entity (`application: Part` -> Application "Part");
* each documentation topic is one node shared by all its chunks (keyed by the topic / parent id);
* fields on the same chunk give relations (`command_context: Hole` + `application: Part` -> Hole availableIn Part).

Facts are approved as `process:metadata` (or left in the review queue with `review: true`), cite the chunk they
came from, and record a mention for every chunk, so product/version scope and chunk retrieval work as for
LLM-extracted facts. Already-known elements only get new mentions, so a re-sync creates no duplicates.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import Candidate, Chunk, ElementMention, EntityIndex
from ..graph.base import GraphStore, edge_id, node_id
from ..ontology import service as onto_svc
from ..ontology.model import ClassDef, Ontology, RelationDef
from ..pipeline.extract import class_root
from ..pipeline.normalize import normalize_name
from ..pipeline.review import ReviewError, approve
from .sources import MetadataMap, Record

log = logging.getLogger(__name__)
ACTOR = "process:metadata"
_IN = 500


class MetadataError(ValueError):
    pass


def _topic_classes(mm: MetadataMap) -> list[str]:
    if not mm.topic:
        return []
    return list(dict.fromkeys([*mm.topic.classes.values(), mm.topic.default]))


def _end_class(mm: MetadataMap, end: str) -> str:
    if end == "topic":
        return mm.topic.default if mm.topic else "Topic"
    return next(e.class_ for e in mm.entities if e.field == end)


def required_ontology(mm: MetadataMap, onto: Ontology) -> tuple[Ontology, list[str]]:
    """The ontology with the classes and relations the mapping needs added. Returns (ontology, changes)."""
    classes = [c.model_copy(deep=True) for c in onto.classes]
    have = {c.name: c for c in classes}
    changes: list[str] = []
    topic_root = mm.topic.default if mm.topic else ""
    if mm.topic and topic_root not in have:
        c = ClassDef(name=topic_root, description="A documentation topic (all chunks of one topic share it)")
        classes.append(c)
        have[c.name] = c
        changes.append(f"+class {topic_root}")
    for name in _topic_classes(mm):
        if name == topic_root:
            continue
        if name not in have:
            c = ClassDef(name=name, parent=topic_root, description=f"{name} topic")
            classes.append(c)
            have[name] = c
            changes.append(f"+class {name}")
        elif have[name].parent is None:
            have[name].parent = topic_root          # existing Task / Concept become kinds of topic
            changes.append(f"{name} subclass of {topic_root}")
    for e in mm.entities:
        if e.class_ not in have:
            c = ClassDef(name=e.class_, description=e.description or f"From index metadata field `{e.field}`")
            classes.append(c)
            have[c.name] = c
            changes.append(f"+class {e.class_}")
    rels = list(onto.relations)
    rhave = {r.name: r for r in rels}
    probe = Ontology(name=onto.name, namespace=onto.namespace, description=onto.description,
                     classes=classes, relations=[])
    for r in mm.relations:
        dom, rng = _end_class(mm, r.from_), _end_class(mm, r.to)
        cur = rhave.get(r.relation)
        if cur is None:
            nr = RelationDef(name=r.relation, domain=dom, range=rng,
                             description=r.description or f"From metadata: {r.from_} -> {r.to}")
            rels.append(nr)
            rhave[nr.name] = nr
            changes.append(f"+relation {dom} {r.relation} {rng}")
        elif not (probe.is_a(dom, cur.domain) and probe.is_a(rng, cur.range)):
            raise MetadataError(
                f"relation '{r.relation}' already means {cur.domain} -> {cur.range}; the metadata mapping uses it for "
                f"{dom} -> {rng}. Give the mapping relation another name (e.g. '{r.relation}{rng}').")
    out = Ontology(name=onto.name, namespace=onto.namespace, description=onto.description,
                   classes=classes, relations=rels)
    return out, changes


def ensure_ontology(s: Session, ws: str, mm: MetadataMap, actor: str) -> tuple[int, Ontology]:
    """Add what the mapping needs to the workspace ontology (one new version, only when something changed)."""
    version, onto = onto_svc.get_active(s, ws)
    new, changes = required_ontology(mm, onto)
    if not changes:
        return version, onto
    v = onto_svc.save_version(s, ws, new, actor, "metadata mapping: " + "; ".join(changes)[:400])
    return v, new


def meta_header(rec: Record, mm: MetadataMap) -> str:
    """A context line for the extractor, e.g. 'Metadata: application: Part, Assembly | command_context: Hole'."""
    fields = mm.prompt or [e.field for e in mm.entities]
    parts = [f"{f}: {', '.join(rec.meta[f])}" for f in fields if rec.meta.get(f)]
    return ("Metadata: " + " | ".join(parts)) if parts else ""


class MetadataGraph:
    """Turns batches of imported records into approved metadata facts plus chunk mentions."""

    def __init__(self, ws: str, mm: MetadataMap, onto: Ontology, store: GraphStore, actor: str = ACTOR,
                 version: int = 0):
        self.ws, self.mm, self.onto, self.store, self.actor, self.version = ws, mm, onto, store, actor, version
        self.known: set[str] = set()
        self.stats = {"metadata_entities": 0, "metadata_relations": 0, "metadata_mentions": 0,
                      "metadata_errors": 0}
        self._roots: dict[str, str] = {}

    def _nid(self, cls: str, key: str) -> str:
        root = self._roots.get(cls) or self._roots.setdefault(cls, class_root(self.onto, cls))
        return node_id(self.ws, root, key)

    def _refs(self, rec: Record) -> dict[str, list[dict[str, Any]]]:
        refs: dict[str, list[dict[str, Any]]] = {}
        for e in self.mm.entities:
            vals = rec.meta.get(e.field) or []
            refs[e.field] = [{"entity_id": self._nid(e.class_, normalize_name(v)), "class_name": e.class_,
                              "name": v, "evidence": f"{e.field}: {v}"} for v in vals if normalize_name(v)]
        t = self.mm.topic
        if t:
            tid = (rec.meta.get(t.id) or [rec.parent_id or ""])[0]
            if tid:
                kind = (rec.meta.get(t.type) or [""])[0].strip().lower()
                cls = t.classes.get(kind, t.default)
                name = (rec.meta.get(t.name) or [rec.title or tid])[0]
                refs["topic"] = [{"entity_id": self._nid(cls, "topic:" + normalize_name(tid)), "class_name": cls,
                                  "name": name, "evidence": f"{t.id}: {tid}" + (f" ({kind})" if kind else "")}]
        return refs

    def apply(self, s: Session, pairs: list[tuple[Record, str]]) -> None:
        """pairs: (record, our chunk id) for one import batch."""
        if not pairs:
            return
        docs = dict(s.execute(select(Chunk.id, Chunk.document_id).where(
            Chunk.id.in_(list({cid for _, cid in pairs})))).all())
        ents: dict[str, tuple[dict, str]] = {}
        rels: dict[str, tuple[dict, str, dict, str, str]] = {}
        mentions: set[tuple[str, str]] = set()
        for rec, cid in pairs:
            refs = self._refs(rec)
            for lst in refs.values():
                for ref in lst:
                    ents.setdefault(ref["entity_id"], (ref, cid))
                    mentions.add((ref["entity_id"], cid))
            for r in self.mm.relations:
                for a in refs.get(r.from_, []):
                    for b in refs.get(r.to, []):
                        if a["entity_id"] == b["entity_id"]:
                            continue
                        eid = edge_id(self.ws, a["entity_id"], r.relation, b["entity_id"])
                        rels.setdefault(eid, (a, r.relation, b, cid, f"{a['evidence']} · {b['evidence']}"))
                        mentions.add((eid, cid))
        self._mark_known(s, list(ents), list(rels))
        new_e = [(eid, ref, cid) for eid, (ref, cid) in ents.items() if eid not in self.known]
        for eid, ref, cid in new_e:
            c = Candidate(workspace_id=self.ws, kind="entity",
                          payload={"class_name": ref["class_name"], "name": ref["name"][:500], "properties": {},
                                   "aliases": [], "source": "metadata"},
                          errors=[], confidence=1.0, evidence=ref["evidence"][:1000], evidence_verified=True,
                          document_id=docs.get(cid), chunk_id=cid, entity_id=eid, ontology_version=self.version)
            s.add(c)
            if self._approve(s, c):
                self.stats["metadata_entities"] += 1
            self.known.add(eid)
        for eid, (a, rel, b, cid, ev) in rels.items():
            if eid in self.known:
                continue
            rdef = self.onto.rel(rel)
            strip = ("entity_id", "class_name", "name")
            c = Candidate(workspace_id=self.ws, kind="relation",
                          payload={"source": {k: a[k] for k in strip}, "relation": rel,
                                   "target": {k: b[k] for k in strip}, "view": rdef.view if rdef else "entity",
                                   "source_kind": "metadata"},
                          errors=[], confidence=1.0, evidence=ev[:1000], evidence_verified=True,
                          document_id=docs.get(cid), chunk_id=cid, entity_id=eid, ontology_version=self.version)
            s.add(c)
            if self._approve(s, c):
                self.stats["metadata_relations"] += 1
            self.known.add(eid)
        self._mentions(s, mentions)
        s.flush()

    def _approve(self, s: Session, c: Candidate) -> bool:
        if self.mm.review:
            return True                       # stays pending for a person; counted as created
        s.flush()
        try:
            approve(s, self.store, self.onto, self.ws, c, self.actor, auto=True, cascade=True)
            return True
        except ReviewError as e:
            c.errors = [str(e)]
            self.stats["metadata_errors"] += 1
            log.warning("metadata fact not approved (%s): %s", c.entity_id, e)
            return False

    def _mark_known(self, s: Session, ent_ids: list[str], rel_ids: list[str]) -> None:
        todo = [i for i in ent_ids if i not in self.known]
        for i in range(0, len(todo), _IN):
            part = todo[i:i + _IN]
            self.known |= set(s.scalars(select(EntityIndex.id).where(EntityIndex.id.in_(part))))
            self.known |= set(s.scalars(select(Candidate.entity_id).where(
                Candidate.workspace_id == self.ws, Candidate.entity_id.in_(part),
                Candidate.status.in_(["pending", "approved"]))))
        todo = [i for i in rel_ids if i not in self.known]
        for i in range(0, len(todo), _IN):
            part = todo[i:i + _IN]
            self.known |= set(s.scalars(select(Candidate.entity_id).where(
                Candidate.workspace_id == self.ws, Candidate.entity_id.in_(part),
                Candidate.status.in_(["pending", "approved"]))))

    def _mentions(self, s: Session, mentions: set[tuple[str, str]]) -> None:
        cids = list({c for _, c in mentions})
        have: set[tuple[str, str]] = set()
        for i in range(0, len(cids), _IN):
            have |= set(s.execute(select(ElementMention.element_id, ElementMention.chunk_id).where(
                ElementMention.workspace_id == self.ws, ElementMention.chunk_id.in_(cids[i:i + _IN]))).all())
        new = mentions - have
        s.add_all(ElementMention(element_id=e, chunk_id=c, workspace_id=self.ws, verified=True) for e, c in new)
        self.stats["metadata_mentions"] += len(new)
