"""Corpus-scale ontology induction (FIBO-style schema learned from thousands of documents).

Approach (consensus schema induction, in the spirit of AutoSchemaKG):
  1. Stratified sampling — pick chunks spread across many documents (not just the first few).
  2. N independent proposal rounds — each round shows the LLM a different sample plus the current
     ontology and asks for the minimal set of new classes / relations.
  3. Consolidation — near-duplicate names ("CreditCard" / "CreditCardProduct") are merged.
  4. Consensus — keep only classes/relations proposed in >= `min_support` rounds; relation
     domain/range is decided by majority vote; parents must resolve to kept classes.
With `questions` (real user questions, e.g. from search logs) induction is question-guided: part of the sample
is chunks that match the questions, and every round sees a share of the questions as competency questions, so
the schema covers what people ask about, not only what the documents happen to contain.
The result is a reviewable proposal (or applied directly with auto_apply) and every step is audited.
"""

from __future__ import annotations

import logging
import random
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..db import Chunk, Document, ExternalChunk
from ..llm.base import LLM
from ..ontology.model import ClassDef, Ontology, PropertyDef, RelationDef
from .extract import SchemaProposal, propose_schema
from .reconcile import (
    Family,
    Glossary,
    Observed,
    ReconcileOptions,
    attribute_sources,
    member_definition,
    reconcile_classes,
    reconcile_relations,
)

log = logging.getLogger(__name__)


@dataclass
class InductionResult:
    proposal: SchemaProposal
    rounds: int
    support: dict[str, int] = field(default_factory=dict)
    rejected_low_support: list[str] = field(default_factory=list)
    merged: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    sampled_documents: int = 0
    questions_used: int = 0
    question_chunks: int = 0
    families: list[dict] = field(default_factory=list)          # term families for review (reconcile on)
    source_support: dict[str, dict[str, int]] = field(default_factory=dict)  # term -> {source: rounds}
    reconciliation: dict = field(default_factory=dict)          # method, threshold and counts


def stratified_sample(s: Session, ws: str, n_chunks: int, document_ids: list[str] | None = None,
                      seed: int | None = None) -> tuple[list[str], int]:
    """Up to n_chunks chunk texts spread over as many documents as possible; returns (texts, n_documents)."""
    picked, n = _stratified(s, ws, n_chunks, document_ids, seed)
    return [t for _, t in picked], n


def _stratified(s: Session, ws: str, n_chunks: int, document_ids: list[str] | None = None,
                seed: int | None = None) -> tuple[list[tuple[str, str]], int]:
    rng = random.Random(seed)
    q = select(Chunk.document_id, func.count()).where(Chunk.workspace_id == ws)
    if document_ids:
        q = q.where(Chunk.document_id.in_(document_ids))
    docs = [d for d, _ in s.execute(q.group_by(Chunk.document_id)).all()]
    rng.shuffle(docs)
    picked: list[tuple[str, str]] = []
    texts: set[str] = set()
    for doc_id in docs[:n_chunks]:
        ids = s.scalars(select(Chunk.id).where(Chunk.document_id == doc_id)).all()
        if ids:
            c = s.get(Chunk, rng.choice(ids))
            picked.append((c.id, c.text))
            texts.add(c.text)
    # small corpora: top up with more chunks from the same documents
    if len(picked) < n_chunks and docs:
        extra = [tuple(r) for r in s.execute(select(Chunk.id, Chunk.text).where(
            Chunk.workspace_id == ws, Chunk.document_id.in_(docs)).limit(n_chunks * 3)).all()]
        rng.shuffle(extra)
        for cid, t in extra:
            if len(picked) >= n_chunks:
                break
            if t not in texts:
                picked.append((cid, t))
                texts.add(t)
    return picked, min(len(docs), n_chunks)


_STOP = {"what", "which", "where", "when", "does", "with", "from", "into", "that", "this", "have", "about", "there",
         "their", "should", "would", "could", "will", "your", "them", "they", "then", "than", "also", "only", "used",
         "using", "need", "want", "show", "find", "list", "explain", "difference", "between"}


def question_terms(question: str) -> list[str]:
    """The 2 most specific words of a question (longest non-stopwords), used to find matching chunks."""
    words = {w for w in re.findall(r"[a-z0-9][a-z0-9\-]{2,}", question.lower()) if w not in _STOP}
    return sorted(words, key=lambda w: (-len(w), w))[:2]


def question_sample(s: Session, ws: str, questions: list[str], n_chunks: int,
                    document_ids: list[str] | None = None, seed: int | None = None) -> list[str]:
    """Up to n_chunks chunk texts that match the questions: one per question, both key terms first, then one.
    Bounded: at most two small queries per question."""
    return [t for _, t in _question_sample(s, ws, questions, n_chunks, document_ids, seed)]


def _question_sample(s: Session, ws: str, questions: list[str], n_chunks: int,
                     document_ids: list[str] | None = None, seed: int | None = None) -> list[tuple[str, str]]:
    rng = random.Random(seed)
    qs = list(dict.fromkeys(q.strip() for q in questions if q and q.strip()))
    rng.shuffle(qs)
    picked: list[tuple[str, str]] = []
    texts: set[str] = set()
    for q in qs:
        if len(picked) >= n_chunks:
            break
        terms = question_terms(q)
        for need in (terms, terms[:1]):
            if not need:
                break
            stmt = select(Chunk.id, Chunk.text).where(Chunk.workspace_id == ws,
                                                      *[Chunk.text.ilike(f"%{t}%") for t in need])
            if document_ids:
                stmt = stmt.where(Chunk.document_id.in_(document_ids))
            hits = [tuple(r) for r in s.execute(stmt.limit(25)).all() if r[1] not in texts]
            if hits:
                cid, t = rng.choice(hits)
                picked.append((cid, t))
                texts.add(t)
                break
    return picked


def chunk_sources(s: Session, ws: str, chunk_ids: list[str]) -> dict[str, list[str]]:
    """The source(s) each chunk came from: the search indexes it was synced from (identical text in several
    indexes is stored once, so a chunk can have many), else the top folder of the uploaded file (or its name)."""
    out: dict[str, list[str]] = defaultdict(list)
    ids = list(dict.fromkeys(chunk_ids))
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        for cid, src in s.execute(select(ExternalChunk.chunk_id, ExternalChunk.source).where(
                ExternalChunk.workspace_id == ws, ExternalChunk.chunk_id.in_(part)).distinct()).all():
            if src not in out[cid]:
                out[cid].append(src)
        missing = [c for c in part if c not in out]
        if missing:
            for cid, fname in s.execute(select(Chunk.id, Document.filename).join(
                    Document, Document.id == Chunk.document_id).where(Chunk.id.in_(missing))).all():
                fname = (fname or "").replace("\\", "/")
                out[cid] = [fname.split("/", 1)[0] if "/" in fname else (fname or "documents")]
    return {k: sorted(v) for k, v in out.items()}


def _tokens(name: str) -> str:
    return " ".join(re.sub(r"(?<!^)(?=[A-Z])", " ", name).lower().split())


def _similar(a: str, b: str) -> bool:
    ta, tb = _tokens(a), _tokens(b)
    if ta == tb or ta.rstrip("s") == tb.rstrip("s"):
        return True
    sa, sb = set(ta.split()), set(tb.split())
    # "credit card" vs "credit card product": one name contains the other plus a generic suffix
    generic = {"product", "entity", "type", "record", "item", "object", "info", "details"}
    return bool(sa and sb) and (sa <= sb or sb <= sa) and (sa ^ sb) <= generic


def induce_ontology(
    s: Session, llm: LLM, onto: Ontology, ws: str, *, rounds: int = 8, chunks_per_round: int = 6,
    min_support: int = 2, document_ids: list[str] | None = None, seed: int | None = None,
    questions: list[str] | None = None, reconcile: ReconcileOptions | None = None,
) -> InductionResult:
    """`reconcile` (default on): group spelling variants of the same term across sources into families (see
    pipeline/reconcile.py). ReconcileOptions(enabled=False) gives the previous name-only consolidation."""
    opts = reconcile or ReconcileOptions()
    rounds = max(1, rounds)
    min_support = max(1, min(min_support, rounds))
    total = rounds * chunks_per_round
    qs = list(dict.fromkeys(q.strip()[:300] for q in (questions or []) if q and q.strip()))
    q_picked = _question_sample(s, ws, qs, total // 2, document_ids, seed) if qs else []
    q_texts = {t for _, t in q_picked}
    spread, n_docs = _stratified(s, ws, total - len(q_picked), document_ids, seed)
    sample = q_picked + [p for p in spread if p[1] not in q_texts]
    if not sample:
        raise ValueError("no document text available — ingest documents first")
    rng = random.Random(seed)
    rng.shuffle(sample)  # question-matched chunks spread over all rounds
    batches = [sample[i::rounds] for i in range(rounds)]
    batches = [b for b in batches if b]
    round_questions = [qs[i::len(batches)][:15] for i in range(len(batches))] if qs else [[] for _ in batches]
    sources = chunk_sources(s, ws, [cid for cid, _ in sample]) if opts.enabled else {}
    glossary = Glossary(opts.glossary)

    class_obs: dict[str, Observed] = {}
    rel_obs: dict[str, Observed] = {}
    warnings: list[str] = []
    for i, batch in enumerate(batches):
        try:
            prop, w = propose_schema(llm, onto, [t for _, t in batch], ws, questions=round_questions[i])
        except Exception as e:  # one bad round must not sink the run
            warnings.append(f"round {i + 1} failed: {str(e)[:200]}")
            continue
        warnings += [f"round {i + 1}: {x}" for x in w[:5]]
        texts = [(t, sources.get(cid, [])) for cid, t in batch]
        for obs, items in ((class_obs, prop.classes), (rel_obs, prop.relations)):
            for item in {x.name: x for x in items}.values():
                o = obs.setdefault(item.name, Observed(item.name))
                o.rounds.add(i)
                o.votes.append(item)
                if opts.enabled:
                    o.sources.update(attribute_sources(item.name, texts, glossary))
        log.info("induction round %d/%d: %d classes, %d relations", i + 1, len(batches),
                 len(prop.classes), len(prop.relations))

    existing = {c.name for c in onto.classes}
    existing_r = {r.name for r in onto.relations}
    families: list[Family] = []
    rel_families: list[Family] = []
    matcher = None
    if opts.enabled:
        cmap, families, matcher = reconcile_classes(class_obs, onto, opts, llm, ws)
    else:
        cmap = _legacy_consolidation(class_obs)
    merged = {n: t for n, t in cmap.items() if n != t}

    def resolve(name: str | None) -> str | None:
        return cmap.get(name, name) if name else None

    # votes per target name (a family's canonical, or an existing class it matches)
    targets: dict[str, Observed] = {}
    for n, o in class_obs.items():
        t = targets.setdefault(cmap.get(n, n), Observed(cmap.get(n, n)))
        t.rounds |= o.rounds
        t.votes += o.votes
        t.sources.update(o.sources)
    if opts.enabled:
        support = {n: t.support for n, t in targets.items() if n not in existing}
    else:  # previous behaviour: one vote per proposing name and round
        support = {n: len(t.votes) for n, t in targets.items()}
    kept = {n for n, k in support.items() if k >= min_support}
    rejected = sorted(n for n in support if n not in kept)
    aliases = {f.canonical: f.aliases for f in families}

    classes: list[ClassDef] = []
    for n in sorted(kept, key=lambda x: -support[x]):
        votes = targets[n].votes
        parents = Counter(resolve(v.parent) for v in votes if v.parent)
        parent = next((p for p, _ in parents.most_common() if p in kept or p in existing), None)
        props: dict[str, PropertyDef] = {}
        prop_votes = Counter(p.name for v in votes for p in v.properties)
        for v in votes:
            for p in v.properties:
                if prop_votes[p.name] >= max(1, min_support - 1) and p.name not in props:
                    props[p.name] = p
        desc = max((v.description for v in votes), key=len, default="")
        classes.append(ClassDef(name=n, parent=parent if parent != n else None, description=desc,
                                properties=list(props.values()), aliases=aliases.get(n, [])))

    # parents must form a valid hierarchy with the existing ontology; drop dangling ones
    known = existing | {c.name for c in classes}
    for c in classes:
        if c.parent and c.parent not in known:
            c.parent = None

    # relations: domain/range rewritten to canonical classes, then variants of the same relation merged
    ends = {name: (Counter(resolve(v.domain) for v in o.votes).most_common(1)[0][0],
                   Counter(resolve(v.range) for v in o.votes).most_common(1)[0][0]) for name, o in rel_obs.items()}
    if opts.enabled:
        rmap, rel_families = reconcile_relations(rel_obs, onto, opts, ends, matcher)
    else:
        rmap = {n: n for n in rel_obs}
    rel_targets: dict[str, Observed] = {}
    for n, o in rel_obs.items():
        t = rel_targets.setdefault(rmap.get(n, n), Observed(rmap.get(n, n)))
        t.rounds |= o.rounds
        t.votes += o.votes
        t.sources.update(o.sources)
    rel_aliases = {f.canonical: f.aliases for f in rel_families}
    rels: list[RelationDef] = []
    rel_support: dict[str, int] = {}
    dropped: set[str] = set()
    for name, t in rel_targets.items():
        n_votes = t.support if opts.enabled else len(t.votes)
        rel_support[name] = n_votes
        if n_votes < min_support or name in existing_r:
            if n_votes < min_support:
                rejected.append(f"relation:{name}")
            continue
        dom = Counter(resolve(v.domain) for v in t.votes).most_common(1)[0][0]
        rng_ = Counter(resolve(v.range) for v in t.votes).most_common(1)[0][0]
        view = Counter(v.view for v in t.votes).most_common(1)[0][0]
        if dom not in known or rng_ not in known:
            warnings.append(f"relation {name} dropped: {dom}->{rng_} not in kept classes")
            dropped.add(name)
            continue
        desc = max((v.description for v in t.votes), key=len, default="")
        rels.append(RelationDef(name=name, domain=dom, range=rng_, view=view, description=desc,
                                aliases=rel_aliases.get(name, [])))

    # final safety: the merged ontology must validate
    try:
        Ontology(classes=[*onto.classes, *classes], relations=[*onto.relations, *rels])
    except ValueError as e:
        warnings.append(f"consistency repair: {e}")
        rels = [r for r in rels if r.domain in known and r.range in known]

    out_fams: list[dict] = []
    recon: dict = {}
    source_support: dict[str, dict[str, int]] = {}
    if opts.enabled:
        min_s = min_support
        for f in families:
            f.kept = len(f.rounds) >= min_s
        for f in rel_families:
            f.kept = len(f.rounds) >= min_s and f.canonical not in dropped
            if f.canonical in dropped:
                f.note = "dropped: domain or range is not a kept class"
        shown = [f for f in [*families, *rel_families] if len(f.members) > 1 or f.matches_existing]
        out_fams = [f.to_dict(member_definition(f.kind, cmap)) for f in shown]
        source_support = {**{c.name: dict(targets[c.name].sources.most_common()) for c in classes},
                          **{f"relation:{r.name}": dict(rel_targets[r.name].sources.most_common()) for r in rels}}
        recon = {
            "enabled": True, "method": matcher.method if matcher else "string",
            "similarity_threshold": matcher.threshold if matcher else None,
            "glossary_terms": len(glossary.entries), "llm_adjudications": matcher.adjudications if matcher else 0,
            "candidates": len(class_obs) + len(rel_obs),
            "families": len(shown),
            "merged_variants": sum(len(f.aliases) for f in shown),
            "matched_existing": sum(1 for f in shown if f.matches_existing),
            "sources": len({x for o in class_obs.values() for x in o.sources}),
        }
    else:
        recon = {"enabled": False}

    proposal = SchemaProposal(
        classes=classes, relations=rels,
        rationale=f"Consensus of {len(batches)} rounds over {len(sample)} sampled chunks "
                  f"(min support {min_support})"
                  + (f", guided by {len(qs)} user questions ({len(q_picked)} matching chunks)" if qs else "")
                  + (f"; {recon['merged_variants']} name variants reconciled into {recon['families']} term families"
                     if opts.enabled and recon.get("merged_variants") else "") + ".",
    )
    return InductionResult(
        proposal=proposal, rounds=len(batches),
        support={**support, **{f"relation:{k}": v for k, v in rel_support.items()}},
        rejected_low_support=rejected, merged=merged, warnings=warnings[:50],
        sampled_documents=n_docs, questions_used=len(qs), question_chunks=len(q_picked),
        families=out_fams, source_support=source_support, reconciliation=recon,
    )


def _legacy_consolidation(class_obs: dict[str, Observed]) -> dict[str, str]:
    """reconcile off: the previous near-duplicate merge on names only (keep the most supported spelling)."""
    cmap: dict[str, str] = {n: n for n in class_obs}
    sizes = {n: len(o.votes) for n, o in class_obs.items()}
    canon: list[str] = []
    for n in sorted(class_obs, key=lambda n: (-sizes[n], len(n))):
        target = next((c for c in canon if _similar(n, c)), None)
        if target:
            cmap[n] = target
        else:
            canon.append(n)
    return cmap
