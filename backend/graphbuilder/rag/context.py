"""Graph context for an existing RAG chatbot.

The chatbot sends what it already has (the user's question and/or the chunk ids its vector search returned,
plus product/version), and gets back:

* facts      — approved graph facts about those chunks and the entities in the question, 1..2 hops out,
               each with the products/versions it is documented for and the chunks that support it;
* chunks     — related chunks (its OWN ids, index, url, breadcrumb) that support those facts but were not in the
               input: fetch them from the search index by id (graph -> chunk expansion);
* prompt     — a ready-to-paste "verified facts" block with [F1] .. [Fn] citations.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..db import Candidate, ElementMention, ExternalChunk
from ..graph.base import GraphEdge, GraphNode, GraphStore
from ..llm.base import LLM
from ..retrieval import search_entities


class ChunkRef(BaseModel):
    index: str
    chunk_id: str
    url: str = ""
    breadcrumb: str = ""
    title: str = ""
    product: str = ""
    version: str = ""
    facts: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)     # "index" (vector/BM25 hit), "graph" (supports facts)
    score: float = 0.0


class ContextFact(BaseModel):
    id: str
    text: str
    relation: str
    source: str
    target: str
    confidence: float
    applies_to: list[str] = Field(default_factory=list)        # "Teamcenter 2406", ...
    chunks: list[ChunkRef] = Field(default_factory=list)


class ContextRequest(BaseModel):
    question: str = ""
    chunk_ids: list[str] = Field(default_factory=list, description="'index:chunk_id' or a bare chunk id")
    product: str | None = None
    version: str | None = None
    k_entities: int = Field(5, ge=0, le=50)
    hops: int = Field(1, ge=1, le=2)
    max_facts: int = Field(30, ge=1, le=200)
    max_chunks: int = Field(8, ge=0, le=50)
    strict_scope: bool = Field(False, description="drop facts with no source in the requested product/version")
    index_search: bool = Field(True, description="also run hybrid search on the source index's own embeddings")
    k_index: int = Field(20, ge=1, le=100)
    use_graph_chunks: bool = Field(True, description="add chunks that support graph facts to the chunk list")
    index_weight: float | None = Field(None, ge=0, le=10, description="RRF weight of index hits (default: env)")
    graph_weight: float | None = Field(None, ge=0, le=10, description="RRF weight of graph chunks (default: env)")
    rerank: bool | None = Field(None, description="cross-encoder rerank of the fused list (default: on if configured)")


class ContextResponse(BaseModel):
    entities: list[dict[str, Any]]
    facts: list[ContextFact]
    chunks: list[ChunkRef]
    prompt: str
    stats: dict[str, Any]


def _resolve_refs(s: Session, ws: str, refs: list[str]) -> list[ExternalChunk]:
    if not refs:
        return []
    conds = []
    for r in refs[:500]:
        idx, sep, cid = r.partition(":")
        if sep and cid:
            conds.append((ExternalChunk.source == idx) & (ExternalChunk.external_id == cid))
        conds.append(ExternalChunk.external_id == r)
    return list(s.scalars(select(ExternalChunk).where(ExternalChunk.workspace_id == ws, or_(*conds))))


def _approved(s: Session, ws: str, ids: set[str]) -> set[str]:
    out: set[str] = set()
    ids_l = list(ids)
    for i in range(0, len(ids_l), 1000):
        out |= set(s.scalars(select(Candidate.entity_id).where(
            Candidate.workspace_id == ws, Candidate.status == "approved",
            Candidate.entity_id.in_(ids_l[i:i + 1000]))))
    return out


def _elements_in_chunks(s: Session, ws: str, chunk_ids: set[str]) -> set[str]:
    if not chunk_ids:
        return set()
    got = set(s.scalars(select(ElementMention.element_id).where(ElementMention.workspace_id == ws,
                                                                 ElementMention.chunk_id.in_(chunk_ids))))
    got |= set(s.scalars(select(Candidate.entity_id).where(Candidate.workspace_id == ws,
                                                            Candidate.chunk_id.in_(chunk_ids))))
    return _approved(s, ws, {g for g in got if g})


def _chunks_of(s: Session, ws: str, elements: list[GraphNode | GraphEdge]) -> dict[str, set[str]]:
    """element id -> our chunk ids (from provenance on the element + every recorded mention)."""
    out: dict[str, set[str]] = defaultdict(set)
    for el in elements:
        for src in el.sources:
            if src.chunk_id:
                out[el.id].add(src.chunk_id)
    ids = [el.id for el in elements]
    for i in range(0, len(ids), 1000):
        for eid, cid in s.execute(select(ElementMention.element_id, ElementMention.chunk_id).where(
                ElementMention.workspace_id == ws, ElementMention.element_id.in_(ids[i:i + 1000]))):
            out[eid].add(cid)
    return out


def _refs_for(s: Session, ws: str, chunk_ids: set[str]) -> dict[str, list[ExternalChunk]]:
    out: dict[str, list[ExternalChunk]] = defaultdict(list)
    cl = list(chunk_ids)
    for i in range(0, len(cl), 1000):
        for e in s.scalars(select(ExternalChunk).where(ExternalChunk.workspace_id == ws,
                                                        ExternalChunk.status == "active",
                                                        ExternalChunk.chunk_id.in_(cl[i:i + 1000]))):
            out[e.chunk_id].append(e)
    return out


def _in_scope(e: ExternalChunk, product: str | None, version: str | None) -> bool:
    return (not product or e.product == product) and (not version or e.version == version)


def index_hits(s: Session, ws: str, llm: LLM | None, req: ContextRequest) -> list[tuple[str, str, float]]:
    """Hybrid search (BM25 + the index's own vectors) on every source index that feeds this workspace."""
    from .service import sources
    from .sources import search_index

    try:
        cfg = sources()
    except FileNotFoundError:
        return []
    names = set(s.scalars(select(ExternalChunk.source).where(ExternalChunk.workspace_id == ws).distinct()))
    qvec = None
    out: list[tuple[str, str, float]] = []
    for src in cfg.indexes:
        if src.name not in names or src.jsonl:
            continue
        if src.vector_field and not src.vectorizer and qvec is None and llm is not None:
            try:
                got = llm.embed([req.question])        # must be the model the index was embedded with
                qvec = got[0] if got else None
            except Exception:
                qvec = None
        try:
            for h in search_index(cfg, src, req.question, k=req.k_index, query_vector=qvec,
                                  product=req.product, version=req.version):
                out.append((src.name, h.external_id, h.score))
        except Exception:                                # search outage must not break graph context
            continue
    return out


def seed_tiers() -> list[list[str]]:
    from .service import sources

    try:
        return sources().seed_tiers
    except (FileNotFoundError, ValueError):
        return []


def _without_product(question: str, product: str | None, aliases: list[str] | None = None) -> str:
    """The product name is already the scope; left in the question it matches every title that contains it
    ("REST API User Guide for Polarion") and crowds out the real topic."""
    import re

    for name in [product or "", *(aliases or [])]:
        if name.strip():
            question = re.sub(rf"(?i)\b{re.escape(name.strip())}\b", " ", question)
    return re.sub(r"\s+", " ", question).strip()


def _seed_entities(s: Session, ws: str, llm: LLM | None, req: ContextRequest, tiers: list[list[str]] | None = None):
    """Entities named in the question, tier by tier (e.g. titles first, then content terms): a later tier is only
    searched while fewer than k_entities were found. Yields (tier number, (row, score)); tier 0 = untiered."""
    tiers = seed_tiers() if tiers is None else tiers
    aliases: list[str] = []
    if req.product:
        from .service import sources

        try:
            aliases = sources().aliases.get(req.product, [])
        except (FileNotFoundError, ValueError):
            pass
    question = _without_product(req.question, req.product, aliases) or req.question
    if not tiers:
        for hit in search_entities(s, ws, question, k=req.k_entities, llm=llm, product=req.product,
                                   version=req.version):
            yield 0, hit
        return
    got: set[str] = set()
    for n, classes in enumerate(tiers, start=1):
        if len(got) >= req.k_entities:
            return
        for row, score in search_entities(s, ws, question, k=req.k_entities - len(got), classes=classes,
                                          llm=llm, product=req.product, version=req.version):
            if row.id not in got:
                got.add(row.id)
                yield n, (row, score)


def graph_context(s: Session, store: GraphStore, llm: LLM | None, ws: str, req: ContextRequest,
                  searcher=None) -> ContextResponse:
    """searcher(session, ws, llm, req) -> [(source, external_id, score)]; defaults to index_hits."""
    given = _resolve_refs(s, ws, req.chunk_ids)
    given_chunks = {e.chunk_id for e in given if e.chunk_id}
    given_keys = {(e.source, e.external_id) for e in given}

    # chunks the source index itself finds for the question (its own vectors + BM25 + semantic ranker)
    hits: list[tuple[str, str, float]] = []
    if req.question and req.index_search:
        hits = (searcher or index_hits)(s, ws, llm, req)
    hit_rows = _resolve_refs(s, ws, [f"{src}:{eid}" for src, eid, _ in hits]) if hits else []
    hit_by_key = {(e.source, e.external_id): e for e in hit_rows}
    index_chunks = {e.chunk_id for e in hit_rows if e.chunk_id}

    # seeds: entities in the chatbot's chunks + in the index hits + entities named in the question
    from_chunks = _elements_in_chunks(s, ws, given_chunks | index_chunks)
    seed_nodes = {i for i in from_chunks if not i.startswith("e_")}
    seed_edges = {i for i in from_chunks if i.startswith("e_")}
    entities: list[dict[str, Any]] = []
    if req.question and req.k_entities:
        for tier, (row, score) in _seed_entities(s, ws, llm, req):
            seed_nodes.add(row.id)
            entities.append({"id": row.id, "name": row.name, "class_name": row.class_name, "score": score,
                             "tier": tier})
    index_refs = [_ref(hit_by_key[(src, eid)], score=sc, reasons=["index"]) for src, eid, sc in hits
                  if (src, eid) in hit_by_key and (src, eid) not in given_keys]
    if not seed_nodes:
        return ContextResponse(entities=[], facts=[], chunks=index_refs[: req.max_chunks], prompt="", stats={
            "seeds": 0, "input_chunks": len(given), "index_hits": len(hits),
            "note": "no graph entities for these chunks / question"})
    sub = store.neighborhood(ws, list(seed_nodes), depth=req.hops, limit=400)
    nodes = {n.id: n for n in sub.nodes}
    for n in store.get_nodes(ws, [i for i in seed_nodes if i not in nodes]):
        nodes[n.id] = n
    edges = list(sub.edges)

    el_chunks = _chunks_of(s, ws, [*nodes.values(), *edges])
    all_chunks = set().union(*el_chunks.values()) if el_chunks else set()
    refs = _refs_for(s, ws, all_chunks)
    scoped = bool(req.product or req.version)

    def scope_of(el_id: str) -> tuple[list[ExternalChunk], bool]:
        ex = [e for c in el_chunks.get(el_id, ()) for e in refs.get(c, ())]
        if not scoped:
            return ex, True
        ins = [e for e in ex if _in_scope(e, req.product, req.version)]
        ok = bool(ins) or (not ex and not req.strict_scope)      # document-sourced facts have no product scope
        return (ins or ex), ok

    ranked: list[tuple[tuple, GraphEdge, list[ExternalChunk]]] = []
    for e in edges:
        ex, ok = scope_of(e.id)
        if not ok or e.source not in nodes or e.target not in nodes:
            continue
        from_given = e.id in seed_edges or bool(el_chunks.get(e.id, set()) & given_chunks)
        touches = (e.source in seed_nodes) + (e.target in seed_nodes)
        ranked.append(((not from_given, -touches, -e.confidence), e, ex))
    ranked.sort(key=lambda x: x[0])

    facts: list[ContextFact] = []
    chunk_votes: dict[tuple[str, str], tuple[ExternalChunk, list[str]]] = {}
    for n, (_, e, ex) in enumerate(ranked[: req.max_facts], start=1):
        fid = f"F{n}"
        a, b = nodes[e.source], nodes[e.target]
        crefs = []
        for x in ex:
            ref = ChunkRef(index=x.source, chunk_id=x.external_id, url=x.url, breadcrumb=x.breadcrumb,
                           title=x.title, product=x.product, version=x.version)
            crefs.append(ref)
            if (x.source, x.external_id) not in given_keys:
                chunk_votes.setdefault((x.source, x.external_id), (x, []))[1].append(fid)
        applies = sorted({f"{x.product} {x.version}".strip() for x in ex if x.product or x.version})
        facts.append(ContextFact(
            id=fid, text=f"{a.name} ({a.class_name}) —{e.relation}→ {b.name} ({b.class_name})",
            relation=e.relation, source=a.name, target=b.name, confidence=round(e.confidence, 3),
            applies_to=applies, chunks=crefs[:5]))

    chunks = fuse_chunks(s, ws, req, index_refs, chunk_votes)
    lines = []
    for f in facts:
        scope = f"  [{'; '.join(f.applies_to)}]" if f.applies_to else ""
        lines.append(f"[{f.id}] {f.text}{scope}")
    prompt = ("Verified facts from the knowledge graph (reviewed; cite as [F#]; prefer these over unsupported "
              "text):\n" + "\n".join(lines)) if lines else ""
    return ContextResponse(entities=entities, facts=facts, chunks=chunks, prompt=prompt, stats={
        "seeds": len(seed_nodes), "input_chunks": len(given), "subgraph_nodes": len(nodes),
        "subgraph_edges": len(edges), "facts": len(facts), "related_chunks": len(chunks), "index_hits": len(hits)})


def fuse_chunks(s: Session, ws: str, req: ContextRequest, index_refs: list[ChunkRef],
                chunk_votes: dict) -> list[ChunkRef]:
    """Weighted RRF of (index hits, in the index's order) and (graph-supporting chunks, by #facts supported),
    then an optional cross-encoder rerank of the top candidates."""
    from ..config import get_settings
    from ..retrieval import rrf
    from . import rerank as rr

    st = get_settings()
    wi = st.fusion_index_weight if req.index_weight is None else req.index_weight
    wg = st.fusion_graph_weight if req.graph_weight is None else req.graph_weight
    graph_order = sorted(chunk_votes.items(), key=lambda kv: -len(kv[1][1])) if req.use_graph_chunks else []
    fused = rrf([[(r.index, r.chunk_id) for r in index_refs], [k for k, _ in graph_order]], weights=[wi, wg])
    by_key: dict[tuple[str, str], ChunkRef] = {(r.index, r.chunk_id): r for r in index_refs}
    for key, (x, fids) in graph_order:
        ref = by_key.get(key) or _ref(x)
        ref.facts = fids
        ref.reasons = sorted(set(ref.reasons) | {"graph"})
        by_key[key] = ref
    for key, sc in fused.items():
        by_key[key].score = round(sc, 5)
    ranked = sorted((r for r in by_key.values() if (r.index, r.chunk_id) in fused), key=lambda r: -r.score)
    do_rerank = rr.enabled() if req.rerank is None else (req.rerank and rr.enabled())
    if do_rerank and req.question and ranked:
        cand = ranked[: max(st.rerank_candidates, req.max_chunks)]
        texts = _chunk_texts(s, ws, cand)
        try:
            order = rr.rerank(req.question, texts)
            cand = [cand[i].model_copy(update={"score": round(sc, 5),
                                                "reasons": sorted(set(cand[i].reasons) | {"reranked"})})
                    for i, sc in order]
            ranked = cand + [r for r in ranked if r not in cand]
        except Exception:                       # reranker down: keep the fused order
            pass
    return ranked[: req.max_chunks]


def _chunk_texts(s: Session, ws: str, refs: list[ChunkRef]) -> list[str]:
    from ..db import Chunk

    rows = _resolve_refs(s, ws, [f"{r.index}:{r.chunk_id}" for r in refs])
    cid = {(e.source, e.external_id): e.chunk_id for e in rows}
    texts = {c.id: c.text for c in s.scalars(select(Chunk).where(Chunk.id.in_([v for v in cid.values() if v])))}
    return [texts.get(cid.get((r.index, r.chunk_id), ""), r.breadcrumb or r.title) for r in refs]


def _ref(x: ExternalChunk, *, score: float = 0.0, reasons: list[str] | None = None) -> ChunkRef:
    return ChunkRef(index=x.source, chunk_id=x.external_id, url=x.url, breadcrumb=x.breadcrumb, title=x.title,
                    product=x.product, version=x.version, score=score, reasons=list(reasons or []))
