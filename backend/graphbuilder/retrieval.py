"""Retrieval over the governed graph.

* search_entities  — hybrid lexical (+ optional embedding) search over the entity index
* answer_question  — GraphRAG: seed entities -> view-routed graph expansion -> cited answer
* natural_language_query — LLM writes a *structured* QueryPlan (validated, compiled to Gremlin),
  never raw Gremlin, so it cannot mutate data or escape the workspace.
"""

from __future__ import annotations

import math
import re
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .db import EntityIndex
from .graph.base import Filter, GraphStore, Hop, QueryPlan, Subgraph
from .llm.base import LLM
from .ontology.model import Ontology, RelationView
from .pipeline.normalize import normalize_name, similarity

STOP = set("the a an of to in on for and or is are was were be by with what which who whom whose how why when "
           "where does do did can tell me about list show give all any from has have its their there this that".split())

QUERY_VIEWS: list[tuple[RelationView, re.Pattern[str]]] = [
    ("causal", re.compile(r"\b(why|because|cause[sd]?|led to|result(ed)? in|due to|effect|impact|mitigat\w*|reason)\b", re.I)),
    ("temporal", re.compile(r"\b(when|before|after|during|since|until|timeline|sequence|supersed\w*|latest|earlier)\b", re.I)),
    ("semantic", re.compile(r"\b(what is|what are|kind of|type of|types|category|subsidiar\w*|part of|is a)\b", re.I)),
]


def tokens(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", text.lower()) if len(t) > 1 and t not in STOP]


def classify_query_views(q: str) -> list[RelationView]:
    views = [v for v, rx in QUERY_VIEWS if rx.search(q)]
    return views or ["entity"]


def _cos(a: list[float], b: list[float]) -> float:
    num = sum(x * y for x, y in zip(a, b, strict=False))
    den = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return num / den if den else 0.0


RRF_K = 60


def rrf(rankings: list[list[str]], k: int = RRF_K, weights: list[float] | None = None) -> dict[str, float]:
    """Reciprocal Rank Fusion: score(d) = sum_i w_i / (k + rank_i(d))."""
    out: dict[str, float] = {}
    for i, ranked in enumerate(rankings):
        w = weights[i] if weights else 1.0
        for r, doc in enumerate(ranked):
            out[doc] = out.get(doc, 0.0) + w / (k + r + 1)
    return out


def bm25(query_toks: list[str], docs: dict[str, list[str]], k1: float = 1.2, b: float = 0.75) -> dict[str, float]:
    """Okapi BM25 over the candidate pool (pool-level statistics)."""
    n = len(docs) or 1
    avg = sum(len(t) for t in docs.values()) / n or 1.0
    df: dict[str, int] = {}
    for toks in docs.values():
        for t in set(toks):
            df[t] = df.get(t, 0) + 1
    out: dict[str, float] = {}
    for did, toks in docs.items():
        tf: dict[str, int] = {}
        for t in toks:
            tf[t] = tf.get(t, 0) + 1
        sc = 0.0
        for q in set(query_toks):
            if q in tf:
                idf = math.log(1 + (n - df[q] + 0.5) / (df[q] + 0.5))
                sc += idf * tf[q] * (k1 + 1) / (tf[q] + k1 * (1 - b + b * len(toks) / avg))
        if sc > 0:
            out[did] = sc
    return out


def scope_filter(ws: str, product: str | None, version: str | None):
    """Sub-select of element ids mentioned in chunks of a product/version (from imported RAG indexes)."""
    from .db import ElementMention, ExternalChunk

    q = select(ElementMention.element_id).join(ExternalChunk, ExternalChunk.chunk_id == ElementMention.chunk_id).where(
        ElementMention.workspace_id == ws, ExternalChunk.workspace_id == ws, ExternalChunk.status == "active")
    if product:
        q = q.where(ExternalChunk.product == product)
    if version:
        q = q.where(ExternalChunk.version == version)
    return q


def search_entities(
    s: Session, ws: str, query: str, k: int = 10, classes: list[str] | None = None, llm: LLM | None = None,
    product: str | None = None, version: str | None = None,
) -> list[tuple[EntityIndex, float]]:
    """Hybrid entity search: BM25 + exact name/alias + fuzzy name + vector, fused with RRF.

    With GB_ENTITY_SEARCH=azure_search the ranking runs in Azure AI Search (BM25 + vector + RRF, server side)."""
    from .config import get_settings

    if get_settings().entity_search == "azure_search":
        from .rag.entity_index import azure_entity_search

        ids = azure_entity_search(ws, query, k=k, classes=classes, llm=llm, product=product, version=version)
        rows = {r.id: r for r in s.scalars(select(EntityIndex).where(EntityIndex.id.in_([i for i, _ in ids])))}
        return [(rows[i], sc) for i, sc in ids if i in rows]
    toks = tokens(query)
    q = select(EntityIndex).where(EntityIndex.workspace_id == ws)
    if classes:
        q = q.where(EntityIndex.class_name.in_(classes))
    if product or version:
        q = q.where(EntityIndex.id.in_(scope_filter(ws, product, version)))
    if toks:
        if s.get_bind().dialect.name == "postgresql":     # GIN full-text index (ix_entity_fts) does the prefilter
            from sqlalchemy import func

            tsq = func.to_tsquery("simple", " | ".join(toks[:12]))
            q = q.where(func.to_tsvector("simple", EntityIndex.search_text).op("@@")(tsq)).order_by(
                func.ts_rank_cd(func.to_tsvector("simple", EntityIndex.search_text), tsq).desc())
        else:
            q = q.where(or_(*[EntityIndex.search_text.ilike(f"%{t}%") for t in toks[:12]]))
    rows = {r.id: r for r in s.scalars(q.limit(1000)).all()}
    if not rows:
        return []
    nq = normalize_name(query)
    lexical = bm25(toks, {i: tokens(r.search_text) + tokens(r.name) for i, r in rows.items()})
    exact = {i: 1.0 + len(normalize_name(r.name)) / 100 for i, r in rows.items()
             if (normalize_name(r.name) and normalize_name(r.name) in nq)
             or any(normalize_name(a) and normalize_name(a) in nq for a in (r.aliases or []))}
    fuzzy = {i: max([similarity(query, r.name)] + [similarity(query, a) for a in (r.aliases or [])])
             for i, r in rows.items()}
    vector: dict[str, float] = {}
    if llm is not None and any(r.embedding for r in rows.values()):
        try:
            got = llm.embed([query])
            if got:
                vector = {i: _cos(got[0], r.embedding) for i, r in rows.items() if r.embedding}
                vector = {i: v for i, v in vector.items() if v > 0.25}
        except Exception:
            vector = {}
    rankings = [sorted(d, key=lambda x: -d[x]) for d in (lexical, exact, vector) if d]
    rankings.append([i for i in sorted(fuzzy, key=lambda x: -fuzzy[x]) if fuzzy[i] >= 0.5])
    fused = rrf(rankings, weights=None)
    relevant = set(lexical) | set(exact) | set(vector) | {i for i, v in fuzzy.items() if v >= 0.5}
    top = 4 / (RRF_K + 1)                                  # best possible score with 4 rankers
    out = [(rows[i], round(sc / top, 4)) for i, sc in fused.items() if i in relevant]
    out.sort(key=lambda x: -x[1])
    return out[:k]


# ── GraphRAG chat ───────────────────────────────────────────────────────────


class Fact(BaseModel):
    id: str
    text: str
    element_id: str
    sources: list[dict] = Field(default_factory=list)


class Answer(BaseModel):
    answer: str
    facts: list[Fact]
    views: list[str]
    seeds: list[str]
    subgraph: Subgraph


ANSWER_SYSTEM = """You answer questions using ONLY the numbered FACTS from a governed knowledge graph.
Cite facts inline like [F3]. If the facts do not contain the answer, say so plainly and suggest what
information is missing. Do not invent entities, numbers or dates. Be concise."""


def build_facts(sub: Subgraph, max_facts: int = 60) -> list[Fact]:
    by_id = {n.id: n for n in sub.nodes}
    facts: list[Fact] = []
    for e in sub.edges:
        a, b = by_id.get(e.source), by_id.get(e.target)
        if not a or not b:
            continue
        facts.append(Fact(id="", element_id=e.id,
                          text=f"{a.name} ({a.class_name}) —{e.relation}→ {b.name} ({b.class_name})",
                          sources=[x.model_dump() for x in e.sources[:3]]))
    for n in sub.nodes:
        if n.properties or n.aliases:
            props = "; ".join(f"{k}={v}" for k, v in n.properties.items())
            alias = f" (also known as: {', '.join(n.aliases[:5])})" if n.aliases else ""
            facts.append(Fact(id="", element_id=n.id, text=f"{n.name} is a {n.class_name}{alias}. {props}".strip(),
                              sources=[x.model_dump() for x in n.sources[:3]]))
        else:
            facts.append(Fact(id="", element_id=n.id, text=f"{n.name} is a {n.class_name}.",
                              sources=[x.model_dump() for x in n.sources[:2]]))
    facts = facts[:max_facts]
    for i, f in enumerate(facts, 1):
        f.id = f"F{i}"
    return facts


def answer_question(
    s: Session, store: GraphStore, onto: Ontology, llm: LLM, ws: str, question: str, k_seeds: int = 5,
) -> Answer:
    views = classify_query_views(question)
    seeds = [r.id for r, _ in search_entities(s, ws, question, k=k_seeds, llm=llm)]
    if not seeds:
        return Answer(answer="I couldn't find any entities in the graph matching this question.",
                      facts=[], views=views, seeds=[], subgraph=Subgraph())
    sub = store.neighborhood(ws, seeds, depth=1, limit=150)
    preferred = {r.name for r in onto.relations if r.view in views and r.view != "entity"}
    if preferred:  # MAGMA-style: follow the question's relation view one hop further
        deep = store.neighborhood(ws, seeds, depth=3, relations=preferred, limit=150)
        nodes = {n.id: n for n in [*sub.nodes, *deep.nodes]}
        edges = {e.id: e for e in [*sub.edges, *deep.edges]}
        sub = Subgraph(nodes=list(nodes.values()), edges=list(edges.values()), result_ids=seeds)
    # rank: edges of preferred relations first so they survive the fact cap
    sub.edges.sort(key=lambda e: 0 if e.relation in preferred else 1)
    facts = build_facts(sub)
    ctx = "\n".join(f"[{f.id}] {f.text}" for f in facts)
    text = llm.text(ANSWER_SYSTEM, f"FACTS:\n{ctx}\n\nQUESTION: {question}", purpose="chat",
                    workspace_id=ws, max_tokens=1200)
    return Answer(answer=text, facts=facts, views=views, seeds=seeds, subgraph=sub)


# ── NL -> structured query ──────────────────────────────────────────────────


class HopDraft(BaseModel):
    relation: str
    direction: Literal["out", "in", "both"] = "out"
    target_class: str | None = None


class QueryPlanDraft(BaseModel):
    start_class: str | None = Field(default=None, description="Ontology class of the starting entities")
    start_names: list[str] = Field(default_factory=list, description="Names of specific starting entities")
    filters: list[Filter] = Field(default_factory=list)
    hops: list[HopDraft] = Field(default_factory=list, description="Relations to traverse in order (max 4)")
    limit: int = 50


PLAN_SYSTEM = """Translate the user's question into a graph traversal plan over the ontology.
Start from a class and/or specific named entities, apply property filters, then traverse relations.
direction 'out' follows domain->range as defined; 'in' goes range->domain. Use only ontology names."""


class PlanError(ValueError):
    pass


def descendants(onto: Ontology, cls: str) -> list[str]:
    return [c.name for c in onto.classes if onto.is_a(c.name, cls)]


def compile_plan(onto: Ontology, d: QueryPlanDraft) -> QueryPlan:
    if not d.start_class and not d.start_names:
        raise PlanError("plan needs a start class or start entity names")
    start_classes: list[str] = []
    if d.start_class:
        if not onto.cls(d.start_class):
            raise PlanError(f"unknown class {d.start_class}")
        start_classes = descendants(onto, d.start_class)
    if len(d.hops) > 4:
        raise PlanError("at most 4 hops")
    hops = []
    for h in d.hops:
        if not onto.rel(h.relation):
            raise PlanError(f"unknown relation {h.relation}")
        tc: list[str] = []
        if h.target_class:
            if not onto.cls(h.target_class):
                raise PlanError(f"unknown class {h.target_class}")
            tc = descendants(onto, h.target_class)
        hops.append(Hop(relation=h.relation, direction=h.direction, target_classes=tc))
    allowed_props = {p for c in onto.classes for p in onto.all_properties(c.name)} | {"name"}
    for f in d.filters:
        if f.property not in allowed_props:
            raise PlanError(f"unknown property {f.property}")
    return QueryPlan(start_classes=start_classes, start_names=d.start_names, filters=d.filters,
                     hops=hops, limit=min(max(d.limit, 1), 200))


def natural_language_query(store: GraphStore, onto: Ontology, llm: LLM, ws: str, question: str):
    draft = llm.structured(PLAN_SYSTEM, f"ONTOLOGY:\n{onto.subset_for(question).compact_prompt()}\n\nQUESTION: {question}",
                           QueryPlanDraft, purpose="nlquery", workspace_id=ws, max_tokens=800)
    plan = compile_plan(onto, draft)
    return draft, plan, store.execute_plan(ws, plan)
