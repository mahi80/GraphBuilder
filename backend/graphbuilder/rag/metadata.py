"""Index metadata -> governed graph, without an LLM.

Documentation indexes built from DITA / PDF / HTML usually carry structured fields on every chunk: application,
task environment, command context, product, topic type and id. Those already name the main entities and how they
connect, so they become graph facts directly:

* each value of a mapped field is an entity (`application: Part` -> Application "Part");
* each documentation topic is one node shared by all its chunks (keyed by the topic / parent id);
* fields on the same chunk give relations (`command_context: Hole` + `application: Part` -> Hole availableIn Part);
* optional `content` rules add entities from the text when the metadata fields are empty: standards
  (21 CFR Part 11, ISO 26262), DITA markup left in the chunk (<uicontrol>, <keyword>, <menucascade>) and
  cross-reference link text, which is resolved to the topic with that title (Topic refersTo Topic).

Facts are approved as `process:metadata` (or left in the review queue with `review: true`), cite the chunk they
came from, and record a mention for every chunk, so product/version scope and chunk retrieval work as for
LLM-extracted facts. Already-known elements only get new mentions, so a re-sync creates no duplicates.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import Candidate, Chunk, ElementMention, EntityIndex
from ..graph.base import GraphStore, edge_id, node_id
from ..ontology import service as onto_svc
from ..ontology.model import ClassDef, Ontology, RelationDef
from ..pipeline.extract import class_root
from ..pipeline.normalize import normalize_name
from ..pipeline.review import approve_batch
from .sources import STANDARDS, ContentRules, MetadataMap, Record

log = logging.getLogger(__name__)
ACTOR = "process:metadata"
_IN = 500


class MetadataError(ValueError):
    pass


_STD = re.compile(STANDARDS)
_TAG_CACHE: dict[str, re.Pattern] = {}
_XREF = re.compile(r"(?<=\S)  ([A-Za-z][\w\-/&' ]{2,59}?) (?=[.,;:)\]])|^  ([A-Za-z][\w\-/&' ]{2,59}?) (?=[.,;:)\]])",
                   re.M)
_INNER = re.compile(r"<[^>]+>")


def _standard(name: str) -> str:
    n = re.sub(r"\s+", " ", name.strip())
    m = re.match(r"CFR (\d+) Part (\d+)", n)
    if m:
        n = f"{m.group(1)} CFR Part {m.group(2)}"
    return re.sub(r"[:-](?:19|20)\d\d$", "", n)          # ISO 13485:2016 -> ISO 13485


def content_entities(text: str, rules: ContentRules) -> list[tuple[str, str]]:
    """(class, name) pairs found in a chunk's text, deduplicated, at most rules.max_per_chunk."""
    out: dict[tuple[str, str], tuple[str, str]] = {}
    skip = {normalize_name(w) for w in rules.ignore}

    def add(cls: str, name: str) -> None:
        name = re.sub(r"\s+", " ", name).strip(" .,;:")
        key = normalize_name(name)
        if rules.min_len <= len(name) <= rules.max_len and key and key not in skip and (cls, key) not in out:
            out[(cls, key)] = (cls, name)

    if rules.standards:
        for m in _STD.findall(text):
            add(rules.standard_class, _standard(m))
    for tag, cls in rules.tags.items():
        pat = _TAG_CACHE.get(tag) or _TAG_CACHE.setdefault(tag, re.compile(rf"<{tag}>(.*?)</{tag}>", re.S))
        for inner in pat.findall(text):
            if tag == "menucascade":
                parts = [p.strip() for p in re.findall(r">([^<]+)<", f">{inner}<") if p.strip()]
                add(cls, " > ".join(parts))
            else:
                add(cls, _INNER.sub("", inner))
    return list(out.values())[: rules.max_per_chunk]


def xref_texts(text: str) -> list[str]:
    """Link texts left by cross-references whose target was dropped ("see  Document workflow configuration .")."""
    seen: dict[str, str] = {}
    for a, b in _XREF.findall(text):
        name = (a or b).strip()
        seen.setdefault(normalize_name(name), name)
    return [v for k, v in seen.items() if k]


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
    cr = mm.content
    if cr:
        if cr.parent_class not in have:
            c = ClassDef(name=cr.parent_class, description="Something a documentation topic mentions in its text")
            classes.append(c)
            have[c.name] = c
            changes.append(f"+class {cr.parent_class}")
        for name in dict.fromkeys([cr.standard_class, *cr.tags.values()]):
            if name not in have:
                c = ClassDef(name=name, parent=cr.parent_class, description=f"{name} found in topic text")
                classes.append(c)
                have[name] = c
                changes.append(f"+class {name}")
            elif have[name].parent is None and name != cr.parent_class:
                have[name].parent = cr.parent_class
                changes.append(f"{name} subclass of {cr.parent_class}")
    rels = list(onto.relations)
    rhave = {r.name: r for r in rels}
    probe = Ontology(name=onto.name, namespace=onto.namespace, description=onto.description,
                     classes=classes, relations=[])
    wanted = [(r.relation, _end_class(mm, r.from_), _end_class(mm, r.to), r.description, f"{r.from_} -> {r.to}")
              for r in mm.relations]
    if cr:
        wanted.append((cr.relation, topic_root, cr.parent_class, "A topic mentions this in its text", "content"))
        if cr.xrefs:
            wanted.append((cr.xref_relation, topic_root, topic_root, "A topic links to another topic", "content"))
    for rname, dom, rng, rdesc, origin in wanted:
        cur = rhave.get(rname)
        if cur is None:
            nr = RelationDef(name=rname, domain=dom, range=rng, description=rdesc or f"From metadata: {origin}")
            rels.append(nr)
            rhave[nr.name] = nr
            changes.append(f"+relation {dom} {rname} {rng}")
        elif not (probe.is_a(dom, cur.domain) and probe.is_a(rng, cur.range)):
            raise MetadataError(
                f"relation '{rname}' already means {cur.domain} -> {cur.range}; the metadata mapping uses it for "
                f"{dom} -> {rng}. Give the mapping relation another name (e.g. '{rname}{rng}').")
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
        if mm.content:
            self.stats.update({"content_entities": 0, "xrefs_seen": 0, "xrefs_resolved": 0})
        self._roots: dict[str, str] = {}
        # (source topic id, normalized link text) -> (source topic ref, link text, chunk id); resolved in finish()
        self.xrefs: dict[tuple[str, str], tuple[dict[str, Any], str, str]] = {}

    def _nid(self, cls: str, key: str) -> str:
        root = self._roots.get(cls) or self._roots.setdefault(cls, class_root(self.onto, cls))
        return node_id(self.ws, root, key)

    def _refs(self, rec: Record) -> dict[str, list[dict[str, Any]]]:
        refs: dict[str, list[dict[str, Any]]] = {}
        for e in self.mm.entities:
            vals = rec.meta.get(e.field) or []
            scope = normalize_name((rec.meta.get(e.scope) or [""])[0]) if e.scope else ""
            if e.scope and not scope:               # unscoped chapter titles would merge across books
                refs[e.field] = []
                continue
            refs[e.field] = [{"entity_id": self._nid(e.class_, (scope + "|" if scope else "") + normalize_name(v)),
                              "class_name": e.class_, "name": v, "evidence": f"{e.field}: {v}"}
                             for v in vals if normalize_name(v)]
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
        cr = self.mm.content
        for rec, cid in pairs:
            refs = self._refs(rec)
            topic = (refs.get("topic") or [None])[0]
            if cr and topic and (cr.when == "always" or not any(refs.get(e.field) for e in self.mm.entities)):
                found = content_entities(rec.text, cr)
                refs["_content"] = [{"entity_id": self._nid(cls, normalize_name(name)), "class_name": cls,
                                     "name": name, "evidence": f"text: {name}"} for cls, name in found]
                for b in refs["_content"]:
                    eid = edge_id(self.ws, topic["entity_id"], cr.relation, b["entity_id"])
                    rels.setdefault(eid, (topic, cr.relation, b, cid, f"{topic['evidence']} · {b['evidence']}"))
                    mentions.add((eid, cid))
                if cr.xrefs:
                    for txt in xref_texts(rec.text):
                        key = (topic["entity_id"], normalize_name(txt))
                        if key not in self.xrefs:
                            self.xrefs[key] = (topic, txt, cid)
                            self.stats["xrefs_seen"] += 1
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
        batch: list[Candidate] = []
        new_e = [(eid, ref, cid) for eid, (ref, cid) in ents.items() if eid not in self.known]
        for eid, ref, cid in new_e:
            c = Candidate(workspace_id=self.ws, kind="entity",
                          payload={"class_name": ref["class_name"], "name": ref["name"][:500], "properties": {},
                                   "aliases": [], "source": "metadata"},
                          errors=[], confidence=1.0, evidence=ref["evidence"][:1000], evidence_verified=True,
                          document_id=docs.get(cid), chunk_id=cid, entity_id=eid, ontology_version=self.version)
            s.add(c)
            batch.append(c)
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
            batch.append(c)
            self.known.add(eid)
        s.flush()                                 # candidate ids for audit
        failed: dict[str, str] = {}
        if not self.mm.review:                    # review mode: facts stay pending for a person
            failed = approve_batch(s, self.store, self.onto, self.ws, batch, self.actor, auto=True)
        for c in batch:
            if c.id in failed:
                self.stats["metadata_errors"] += 1
                log.warning("metadata fact not approved (%s): %s", c.entity_id, failed[c.id])
            else:
                self.stats["metadata_entities" if c.kind == "entity" else "metadata_relations"] += 1
                if c.kind == "entity" and cr and c.payload["class_name"] in {cr.standard_class, *cr.tags.values()}:
                    self.stats["content_entities"] += 1
        self._mentions(s, mentions)
        s.flush()

    def finish(self, s: Session) -> None:
        """Resolve cross-reference link texts to topics with that title (Topic refersTo Topic), after the whole
        index is in, so a link to a topic later in the index (or synced earlier) still resolves."""
        cr = self.mm.content
        if not (cr and cr.xrefs and self.xrefs):
            return
        classes = _topic_classes(self.mm)
        norms = list({n for _, n in self.xrefs})
        targets: dict[str, list[EntityIndex]] = {}
        for i in range(0, len(norms), _IN):
            for row in s.scalars(select(EntityIndex).where(
                    EntityIndex.workspace_id == self.ws, EntityIndex.class_name.in_(classes),
                    EntityIndex.norm.in_(norms[i:i + _IN]))):
                targets.setdefault(row.norm, []).append(row)
        rels: dict[str, tuple[dict, dict, str, str]] = {}
        mentions: set[tuple[str, str]] = set()
        for (src_id, norm), (src, txt, cid) in self.xrefs.items():
            hits = [r for r in targets.get(norm, []) if r.id != src_id]
            if not hits or len(hits) > cr.max_xref_targets:   # ambiguous (generic title): skip rather than guess
                continue
            for r in hits:
                b = {"entity_id": r.id, "class_name": r.class_name, "name": r.name, "evidence": f"link: {txt}"}
                eid = edge_id(self.ws, src_id, cr.xref_relation, r.id)
                rels.setdefault(eid, (src, b, cid, f"{src['evidence']} · link text: {txt}"))
                mentions.add((eid, cid))
        self._mark_known(s, [], list(rels))
        docs = dict(s.execute(select(Chunk.id, Chunk.document_id).where(
            Chunk.id.in_(list({v[2] for v in rels.values()})))).all()) if rels else {}
        strip = ("entity_id", "class_name", "name")
        batch: list[Candidate] = []
        for eid, (a, b, cid, ev) in rels.items():
            if eid in self.known:
                continue
            c = Candidate(workspace_id=self.ws, kind="relation",
                          payload={"source": {k: a[k] for k in strip}, "relation": cr.xref_relation,
                                   "target": {k: b[k] for k in strip}, "view": "entity", "source_kind": "metadata"},
                          errors=[], confidence=0.9, evidence=ev[:1000], evidence_verified=True,
                          document_id=docs.get(cid), chunk_id=cid, entity_id=eid, ontology_version=self.version)
            s.add(c)
            batch.append(c)
            self.known.add(eid)
        s.flush()
        failed = {} if self.mm.review else approve_batch(s, self.store, self.onto, self.ws, batch, self.actor,
                                                          auto=True)
        ok = [c for c in batch if c.id not in failed]
        self.stats["xrefs_resolved"] += len(ok)
        self.stats["metadata_relations"] += len(ok)
        self.stats["metadata_errors"] += len(failed)
        self._mentions(s, mentions)
        self.xrefs.clear()
        s.flush()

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
