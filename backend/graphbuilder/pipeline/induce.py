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

from ..db import Chunk
from ..llm.base import LLM
from ..ontology.model import ClassDef, Ontology, PropertyDef, RelationDef
from .extract import SchemaProposal, propose_schema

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


def stratified_sample(s: Session, ws: str, n_chunks: int, document_ids: list[str] | None = None,
                      seed: int | None = None) -> tuple[list[str], int]:
    """Up to n_chunks chunk texts spread over as many documents as possible; returns (texts, n_documents)."""
    rng = random.Random(seed)
    q = select(Chunk.document_id, func.count()).where(Chunk.workspace_id == ws)
    if document_ids:
        q = q.where(Chunk.document_id.in_(document_ids))
    docs = [d for d, _ in s.execute(q.group_by(Chunk.document_id)).all()]
    rng.shuffle(docs)
    texts: list[str] = []
    for doc_id in docs[:n_chunks]:
        ids = s.scalars(select(Chunk.id).where(Chunk.document_id == doc_id)).all()
        if ids:
            texts.append(s.get(Chunk, rng.choice(ids)).text)
    # small corpora: top up with more chunks from the same documents
    if len(texts) < n_chunks and docs:
        extra = s.scalars(select(Chunk.text).where(Chunk.workspace_id == ws, Chunk.document_id.in_(docs))
                          .limit(n_chunks * 3)).all()
        rng.shuffle(extra)
        for t in extra:
            if len(texts) >= n_chunks:
                break
            if t not in texts:
                texts.append(t)
    return texts, min(len(docs), n_chunks)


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
    rng = random.Random(seed)
    qs = list(dict.fromkeys(q.strip() for q in questions if q and q.strip()))
    rng.shuffle(qs)
    texts: list[str] = []
    for q in qs:
        if len(texts) >= n_chunks:
            break
        terms = question_terms(q)
        for need in (terms, terms[:1]):
            if not need:
                break
            stmt = select(Chunk.text).where(Chunk.workspace_id == ws, *[Chunk.text.ilike(f"%{t}%") for t in need])
            if document_ids:
                stmt = stmt.where(Chunk.document_id.in_(document_ids))
            hits = [t for t in s.scalars(stmt.limit(25)).all() if t not in texts]
            if hits:
                texts.append(rng.choice(hits))
                break
    return texts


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
    questions: list[str] | None = None,
) -> InductionResult:
    rounds = max(1, rounds)
    min_support = max(1, min(min_support, rounds))
    total = rounds * chunks_per_round
    qs = list(dict.fromkeys(q.strip()[:300] for q in (questions or []) if q and q.strip()))
    q_texts = question_sample(s, ws, qs, total // 2, document_ids, seed) if qs else []
    spread, n_docs = stratified_sample(s, ws, total - len(q_texts), document_ids, seed)
    sample = q_texts + [t for t in spread if t not in q_texts]
    if not sample:
        raise ValueError("no document text available — ingest documents first")
    rng = random.Random(seed)
    rng.shuffle(sample)  # question-matched chunks spread over all rounds
    batches = [sample[i::rounds] for i in range(rounds)]
    batches = [b for b in batches if b]
    round_questions = [qs[i::len(batches)][:15] for i in range(len(batches))] if qs else [[] for _ in batches]

    class_votes: dict[str, list[ClassDef]] = defaultdict(list)
    rel_votes: dict[str, list[RelationDef]] = defaultdict(list)
    warnings: list[str] = []
    for i, batch in enumerate(batches):
        try:
            prop, w = propose_schema(llm, onto, batch, ws, questions=round_questions[i])
        except Exception as e:  # one bad round must not sink the run
            warnings.append(f"round {i + 1} failed: {str(e)[:200]}")
            continue
        warnings += [f"round {i + 1}: {x}" for x in w[:5]]
        for c in {c.name: c for c in prop.classes}.values():
            class_votes[c.name].append(c)
        for r in {r.name: r for r in prop.relations}.values():
            rel_votes[r.name].append(r)
        log.info("induction round %d/%d: %d classes, %d relations", i + 1, len(batches),
                 len(prop.classes), len(prop.relations))

    # ── consolidate near-duplicate class names (keep the most supported spelling) ──
    merged: dict[str, str] = {}
    names = sorted(class_votes, key=lambda n: (-len(class_votes[n]), len(n)))
    canon: list[str] = []
    for n in names:
        target = next((c for c in canon if _similar(n, c)), None)
        if target:
            merged[n] = target
            class_votes[target] += class_votes.pop(n)
        else:
            canon.append(n)

    existing = {c.name for c in onto.classes}

    def resolve(name: str | None) -> str | None:
        return merged.get(name, name) if name else None

    support = {n: len(v) for n, v in class_votes.items()}
    kept = {n for n, k in support.items() if k >= min_support}
    rejected = sorted(n for n in support if n not in kept)

    classes: list[ClassDef] = []
    for n in sorted(kept, key=lambda x: -support[x]):
        votes = class_votes[n]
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
                                properties=list(props.values())))

    # parents must form a valid hierarchy with the existing ontology; drop dangling ones
    known = existing | {c.name for c in classes}
    for c in classes:
        if c.parent and c.parent not in known:
            c.parent = None

    rels: list[RelationDef] = []
    rel_support: dict[str, int] = {}
    for name, votes in rel_votes.items():
        rel_support[name] = len(votes)
        if len(votes) < min_support or name in {r.name for r in onto.relations}:
            if len(votes) < min_support:
                rejected.append(f"relation:{name}")
            continue
        dom = Counter(resolve(v.domain) for v in votes).most_common(1)[0][0]
        rng_ = Counter(resolve(v.range) for v in votes).most_common(1)[0][0]
        view = Counter(v.view for v in votes).most_common(1)[0][0]
        if dom not in known or rng_ not in known:
            warnings.append(f"relation {name} dropped: {dom}->{rng_} not in kept classes")
            continue
        desc = max((v.description for v in votes), key=len, default="")
        rels.append(RelationDef(name=name, domain=dom, range=rng_, view=view, description=desc))

    # final safety: the merged ontology must validate
    try:
        Ontology(classes=[*onto.classes, *classes], relations=[*onto.relations, *rels])
    except ValueError as e:
        warnings.append(f"consistency repair: {e}")
        rels = [r for r in rels if r.domain in known and r.range in known]

    proposal = SchemaProposal(
        classes=classes, relations=rels,
        rationale=f"Consensus of {len(batches)} rounds over {len(sample)} sampled chunks "
                  f"(min support {min_support})"
                  + (f", guided by {len(qs)} user questions ({len(q_texts)} matching chunks)." if qs else "."),
    )
    return InductionResult(
        proposal=proposal, rounds=len(batches),
        support={**support, **{f"relation:{k}": v for k, v in rel_support.items()}},
        rejected_low_support=rejected, merged=merged, warnings=warnings[:50],
        sampled_documents=n_docs, questions_used=len(qs), question_chunks=len(q_texts),
    )
