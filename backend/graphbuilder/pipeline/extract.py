"""LLM extraction: schema induction (pass 1) and ontology-constrained fact extraction (pass 2).

Every extracted fact must quote verbatim evidence from its chunk; evidence is verified against the
source text and unverifiable facts are down-weighted and can never be auto-approved.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import Candidate, Chunk, EntityIndex
from ..graph.base import edge_id, node_id
from ..llm.base import LLM
from ..ontology.model import ClassDef, Ontology, RelationDef
from ..ontology.validate import validate_entity, validate_relation
from .normalize import normalize_name, similarity

log = logging.getLogger(__name__)

# ── LLM-facing schemas ───────────────────────────────────────────────────────


class ExtractedEntity(BaseModel):
    ref: str = Field(description="Short local id, unique within this response, e.g. 'e1'")
    class_name: str = Field(description="Exactly one class name from the ontology")
    name: str = Field(description="Canonical full name as written in the text")
    aliases: list[str] = Field(default_factory=list, description="Other names/abbreviations used in the text")
    properties: dict[str, Any] = Field(default_factory=dict, description="Only properties defined for the class")
    evidence: str = Field(description="Exact verbatim quote (<= 300 chars) from the text supporting this entity")
    confidence: float = Field(ge=0, le=1)


class ExtractedRelation(BaseModel):
    source_ref: str
    relation: str = Field(description="Exactly one relation name from the ontology")
    target_ref: str
    evidence: str = Field(description="Exact verbatim quote (<= 300 chars) from the text stating the relation")
    confidence: float = Field(ge=0, le=1)


class ExtractionResult(BaseModel):
    entities: list[ExtractedEntity] = Field(default_factory=list)
    relations: list[ExtractedRelation] = Field(default_factory=list)


class SchemaProposal(BaseModel):
    classes: list[ClassDef] = Field(default_factory=list)
    relations: list[RelationDef] = Field(default_factory=list)
    rationale: str = ""


EXTRACT_SYSTEM = """You are a precise knowledge-graph extraction engine for regulated industries.
Extract ONLY facts explicitly stated in the TEXT. Never use outside knowledge, never guess.
Rules:
- Use only class names, property names and relation names that exist in the ONTOLOGY.
- Respect relation domain/range (subclasses are allowed where the parent is expected).
- `evidence` must be copied character-for-character from the TEXT (a short span, not a paraphrase).
- Dates as YYYY-MM-DD. Numbers without currency symbols or thousands separators.
- Text like [PAN] or [EMAIL] is redacted data: never extract it as a value.
- confidence: 0.9+ explicit and unambiguous; 0.6-0.9 stated but slightly ambiguous; below 0.6 omit the fact.
- Text from structured documentation (DITA) starts with a header like "[Product > Section > Topic]  (task)".
  Use it as context (product, scope); quote evidence from the body text, not from the header.
- A line starting with "Metadata:" lists the chunk's application, task environment, command and similar context
  from the source index. Those entities already exist in the graph: use their exact names when the body refers
  to them, do not re-extract the metadata itself, and quote evidence from the body text only.
- If nothing matches the ontology, return empty lists."""

SCHEMA_SYSTEM = """You are an ontology engineer. Given an existing ontology and sample documents, propose the
MINIMAL set of NEW classes and relations needed to capture the important domain facts in the documents.
Rules: reuse existing classes wherever possible (use `parent` to specialise); classes PascalCase,
properties and relations camelCase; every relation's domain/range must be an existing or proposed class;
Entries marked "(glossary term)" are curated definitions and strong evidence for classes.
Choose `view` = semantic (taxonomy/part-of), temporal (before/after/supersedes), causal (causes/creates/
mitigates) or entity (all other associations). Do not repeat existing classes or relations."""


def build_extract_prompt(onto: Ontology, text: str) -> str:
    return f"ONTOLOGY:\n{onto.compact_prompt()}\n\nTEXT:\n\"\"\"\n{text}\n\"\"\"\n\nReturn the extraction JSON."


# ── evidence verification ────────────────────────────────────────────────────


def locate_evidence(evidence: str, text: str) -> int | None:
    """Return offset of `evidence` in `text` (whitespace/case-insensitive), or None."""
    ev = (evidence or "").strip().strip('"').strip("'")
    if len(ev) < 3:
        return None
    words = re.findall(r"\S+", ev)
    pattern = r"\s+".join(re.escape(w) for w in words)
    m = re.search(pattern, text, re.I)
    if m:
        return m.start()
    # tolerate trailing ellipsis / punctuation differences
    core = re.sub(r"^[\W_]+|[\W_]+$", "", ev)
    if core and core != ev:
        m = re.search(r"\s+".join(re.escape(w) for w in re.findall(r"\S+", core)), text, re.I)
        if m:
            return m.start()
    return None


# ── entity resolution ────────────────────────────────────────────────────────


def class_root(onto: Ontology, class_name: str) -> str:
    anc = onto.ancestors(class_name)
    return anc[-1] if anc else class_name


def resolve_entity(
    s: Session, onto: Ontology, ws: str, class_name: str, name: str, aliases: list[str], threshold: float
) -> tuple[str, bool]:
    """Return (entity_id, matched_existing). Matching is scoped to the class hierarchy root, so a
    'Bank' and an 'Organization' with the same name resolve to the same node."""
    root = class_root(onto, class_name)
    same_tree = [c.name for c in onto.classes if class_root(onto, c.name) == root] or [class_name]
    names = [name, *aliases]
    norms = {normalize_name(n) for n in names if n}
    exact = s.scalars(select(EntityIndex).where(
        EntityIndex.workspace_id == ws, EntityIndex.class_name.in_(same_tree), EntityIndex.norm.in_(norms)
    ).limit(1)).first()
    if exact:
        return exact.id, True
    # fuzzy / alias match against a bounded candidate set (use pg_trgm on Postgres for large graphs)
    first_tokens = {n.split()[0] for n in norms if n}
    rows = s.scalars(select(EntityIndex).where(
        EntityIndex.workspace_id == ws, EntityIndex.class_name.in_(same_tree)
    ).limit(5000)).all()
    best, best_score = None, 0.0
    for r in rows:
        r_names = [r.name, *(r.aliases or [])]
        if not first_tokens & {normalize_name(x).split()[0] for x in r_names if normalize_name(x)} and not any(
            len(normalize_name(x)) <= 6 for x in [*names, *r_names]
        ):
            continue
        score = max(similarity(a, b) for a in names for b in r_names)
        if score > best_score:
            best, best_score = r, score
    if best is not None and best_score >= threshold:
        return best.id, True
    # not in the graph yet: reuse the id of an equivalent *pending* candidate so the review queue
    # shows one entity (e.g. "RBI" and "Reserve Bank of India (RBI)") instead of duplicates
    pend = s.scalars(select(Candidate).where(
        Candidate.workspace_id == ws, Candidate.kind == "entity", Candidate.status == "pending",
    ).limit(2000)).all()
    for c in pend:
        if c.errors or c.payload.get("class_name") not in same_tree or not c.entity_id:
            continue
        c_names = [c.payload.get("name", ""), *(c.payload.get("aliases") or [])]
        if max(similarity(a, b) for a in names for b in c_names) >= threshold:
            return c.entity_id, False
    return node_id(ws, root, normalize_name(name)), False


# ── candidate creation ──────────────────────────────────────────────────────


def _merge_into_pending(existing: Candidate, evidence: str, confidence: float, props: dict | None,
                        names: list[str] | None = None) -> None:
    payload = dict(existing.payload)
    if names:
        aliases = list(payload.get("aliases") or [])
        for n in names:
            if n and n != payload.get("name") and n not in aliases:
                aliases.append(n)
        payload["aliases"] = aliases
    extra = list(payload.get("extra_evidence", []))
    if evidence and evidence != existing.evidence and evidence not in extra:
        extra.append(evidence)
    payload["extra_evidence"] = extra[-10:]
    if props:
        payload["properties"] = {**props, **payload.get("properties", {})}
    existing.payload = payload
    existing.confidence = max(existing.confidence, confidence)


def candidates_from_extraction(
    s: Session, onto: Ontology, onto_version: int, ws: str, chunk: Chunk, result: ExtractionResult,
    threshold: float,
) -> list[Candidate]:
    created: list[Candidate] = []
    ref_map: dict[str, dict[str, Any]] = {}
    mentions: dict[str, bool] = {}
    for ent in result.entities:
        props, errors = validate_entity(onto, ent.class_name, ent.name, ent.properties)
        start = locate_evidence(ent.evidence, chunk.text)
        verified = start is not None
        conf = ent.confidence if verified else round(ent.confidence * 0.5, 3)
        if errors:
            eid, matched = node_id(ws, ent.class_name, normalize_name(ent.name)), False
        else:
            eid, matched = resolve_entity(s, onto, ws, ent.class_name, ent.name, ent.aliases, threshold)
        ref_map[ent.ref] = {"entity_id": eid, "class_name": ent.class_name, "name": ent.name.strip()}
        if not errors:
            mentions[eid] = mentions.get(eid, False) or verified
        pending = s.scalars(select(Candidate).where(
            Candidate.workspace_id == ws, Candidate.kind == "entity", Candidate.status == "pending",
            Candidate.entity_id == eid,
        ).limit(1)).first() if not errors else None
        if pending:
            _merge_into_pending(pending, ent.evidence, conf, props, [ent.name.strip(), *ent.aliases])
            continue
        c = Candidate(
            workspace_id=ws, kind="entity", payload={
                "class_name": ent.class_name, "name": ent.name.strip(), "properties": props,
                "aliases": [a for a in ent.aliases if a and a != ent.name],
            },
            errors=errors, confidence=conf, evidence=ent.evidence[:1000], evidence_verified=verified,
            evidence_start=(chunk.start + start) if verified else None, document_id=chunk.document_id,
            chunk_id=chunk.id, entity_id=eid, resolved_existing=matched, ontology_version=onto_version,
        )
        s.add(c)
        created.append(c)

    for rel in result.relations:
        src, tgt = ref_map.get(rel.source_ref), ref_map.get(rel.target_ref)
        errors: list[str] = []
        if src is None or tgt is None:
            errors.append("relation references an entity that was not extracted")
            src = src or {"entity_id": "", "class_name": "?", "name": rel.source_ref}
            tgt = tgt or {"entity_id": "", "class_name": "?", "name": rel.target_ref}
        else:
            errors += validate_relation(onto, src["class_name"], rel.relation, tgt["class_name"])
        rdef = onto.rel(rel.relation)
        start = locate_evidence(rel.evidence, chunk.text)
        verified = start is not None
        conf = rel.confidence if verified else round(rel.confidence * 0.5, 3)
        eid = edge_id(ws, src["entity_id"], rel.relation, tgt["entity_id"])
        if not errors:
            mentions[eid] = mentions.get(eid, False) or verified
        pending = s.scalars(select(Candidate).where(
            Candidate.workspace_id == ws, Candidate.kind == "relation", Candidate.status == "pending",
            Candidate.entity_id == eid,
        ).limit(1)).first() if not errors else None
        if pending:
            _merge_into_pending(pending, rel.evidence, conf, None)
            continue
        c = Candidate(
            workspace_id=ws, kind="relation", payload={
                "source": src, "relation": rel.relation, "target": tgt,
                "view": rdef.view if rdef else "entity",
            },
            errors=errors, confidence=conf, evidence=rel.evidence[:1000], evidence_verified=verified,
            evidence_start=(chunk.start + start) if verified else None, document_id=chunk.document_id,
            chunk_id=chunk.id, entity_id=eid, ontology_version=onto_version,
        )
        s.add(c)
        created.append(c)
    _record_mentions(s, ws, chunk.id, mentions)
    s.flush()
    return created


def _record_mentions(s: Session, ws: str, chunk_id: str, mentions: dict[str, bool]) -> None:
    from ..db import ElementMention

    for eid, verified in mentions.items():
        m = s.get(ElementMention, (eid, chunk_id))
        if m is None:
            s.add(ElementMention(element_id=eid, chunk_id=chunk_id, workspace_id=ws, verified=verified))
        elif verified and not m.verified:
            m.verified = True


def extract_chunk(llm: LLM, onto: Ontology, text: str, ws: str = "") -> ExtractionResult:
    # large imported ontologies (e.g. FIBO) are narrowed to the classes relevant to this chunk;
    # validation still runs against the full ontology
    return llm.structured(EXTRACT_SYSTEM, build_extract_prompt(onto.subset_for(text), text), ExtractionResult,
                          purpose="extract", workspace_id=ws, max_tokens=4000)


QUESTIONS_NOTE = ("QUESTIONS USERS ACTUALLY ASK (competency questions). Prefer classes and relations needed to "
                  "answer them, but only where the sample documents support them; never add a class only because "
                  "a question mentions it:")


def propose_schema(llm: LLM, onto: Ontology, samples: list[str], ws: str = "",
                   questions: list[str] | None = None) -> tuple[SchemaProposal, list[str]]:
    """Ask the LLM for ontology additions; keep only items that form a valid ontology when merged.
    `questions`: real user questions that steer which concepts matter (competency questions)."""
    text = "\n\n---\n\n".join(x[:3000] for x in samples[:8])
    qs = [q.strip()[:300] for q in (questions or []) if q and q.strip()][:15]
    view = onto.subset_for(text + "\n" + "\n".join(qs), max_classes=120)
    asked = ("\n\n" + QUESTIONS_NOTE + "\n" + "\n".join(f"- {q}" for q in qs)) if qs else ""
    user = (f"EXISTING ONTOLOGY:\n{view.compact_prompt() if onto.classes else '(empty)'}{asked}\n\n"
            f"SAMPLE DOCUMENTS:\n\"\"\"\n{text}\n\"\"\"\n\nReturn the proposal JSON.")
    prop = llm.structured(SCHEMA_SYSTEM, user, SchemaProposal, purpose="schema", workspace_id=ws, max_tokens=4000)
    warnings: list[str] = []
    have_c = {c.name for c in onto.classes}
    have_r = {r.name for r in onto.relations}
    classes = [c for c in prop.classes if c.name not in have_c]
    # add classes one by one so a single bad class doesn't sink the whole proposal
    accepted: list[ClassDef] = []
    pending = list(classes)
    for _ in range(len(pending) + 1):
        progressed = False
        for c in list(pending):
            try:
                Ontology(classes=[*onto.classes, *accepted, c], relations=onto.relations)
                accepted.append(c)
                pending.remove(c)
                progressed = True
            except ValueError:
                continue
        if not progressed:
            break
    warnings += [f"dropped class {c.name}: invalid parent or name" for c in pending]
    rels: list[RelationDef] = []
    for r in prop.relations:
        if r.name in have_r:
            continue
        try:
            Ontology(classes=[*onto.classes, *accepted], relations=[*onto.relations, *rels, r])
            rels.append(r)
        except ValueError as e:
            warnings.append(f"dropped relation {r.name}: {e}")
    return SchemaProposal(classes=accepted, relations=rels, rationale=prop.rationale), warnings
