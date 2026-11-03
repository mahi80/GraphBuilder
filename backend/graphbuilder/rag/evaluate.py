"""Measure chunk retrieval: index-only vs graph-only vs fused (vs fused + rerank), and pick the graph weight.

Eval file (JSONL), one question per line, with the chunks a correct answer needs:
    {"question": "How do I load IGX graphics in Teamcenter?", "product": "Teamcenter", "version": "2412",
     "relevant": ["tc-2412-docs:12345", "tc-2412-docs:12377"]}
`relevant` entries are "index:chunk_id" or a bare chunk id.

Besides chunk-level recall@k / MRR / nDCG, every mode reports parent-level recall and MRR: a hit on any chunk of
the right parent topic counts (that is what retrieval returns once parents are expanded). `run_retrieve_eval`
scores the full retrieval path (scope + hybrid search + graph + parent expansion) the same way.
"""

from __future__ import annotations

import math
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import select

from ..db import ExternalChunk
from .context import ContextRequest, graph_context


class EvalItem(BaseModel):
    question: str
    product: str | None = None
    version: str | None = None
    relevant: list[str] = Field(min_length=1)


def _hit(ref_key: str, chunk_id: str, relevant: set[str]) -> bool:
    return ref_key in relevant or chunk_id in relevant


def score(ranked: list[tuple[str, str]], relevant: set[str], k: int) -> dict[str, float]:
    top = ranked[:k]
    hits = [_hit(key, cid, relevant) for key, cid in top]
    rr = next((1 / (i + 1) for i, h in enumerate(hits) if h), 0.0)
    dcg = sum(1 / math.log2(i + 2) for i, h in enumerate(hits) if h)
    ideal = sum(1 / math.log2(i + 2) for i in range(min(len(relevant), k)))
    return {"recall": sum(hits) / len(relevant), "mrr": rr, "ndcg": dcg / ideal if ideal else 0.0}


def parent_map(s, refs: set[str], ws: str | None = None) -> dict[str, str]:
    """'index:chunk_id' or bare chunk id -> parent id (from the imported index metadata)."""
    out: dict[str, str] = {}
    bare = {r.partition(":")[2] or r for r in refs}
    q = select(ExternalChunk.source, ExternalChunk.external_id, ExternalChunk.parent_id).where(
        ExternalChunk.external_id.in_(list(bare)))
    if ws:
        q = q.where(ExternalChunk.workspace_id == ws)
    for src, eid, parent in s.execute(q):
        if parent:
            out[f"{src}:{eid}"] = f"{src}:{parent}"
            out.setdefault(eid, f"{src}:{parent}")
    return out


def parent_score(ranked_parents: list[str], relevant_parents: set[str], k: int) -> dict[str, float]:
    top = list(dict.fromkeys(p for p in ranked_parents if p))[:k]
    if not relevant_parents:
        return {"parent_recall": 0.0, "parent_mrr": 0.0}
    rr = next((1 / (i + 1) for i, p in enumerate(top) if p in relevant_parents), 0.0)
    return {"parent_recall": len(set(top) & relevant_parents) / len(relevant_parents), "parent_mrr": rr}


MODES: dict[str, dict[str, Any]] = {
    "index": {"index_search": True, "use_graph_chunks": False, "rerank": False},
    "graph": {"index_search": False, "use_graph_chunks": True, "rerank": False},
    "fused": {"index_search": True, "use_graph_chunks": True, "rerank": False},
    "fused+rerank": {"index_search": True, "use_graph_chunks": True, "rerank": True},
}


def run_eval(s, store, llm, ws: str, items: list[EvalItem], *, k: int = 8, searcher=None,
             sweep: list[float] | None = None) -> dict[str, Any]:
    from . import rerank as rr

    modes = [m for m in MODES if m != "fused+rerank" or rr.enabled()]
    configs: list[tuple[str, dict[str, Any]]] = [(m, MODES[m]) for m in modes]
    for w in sweep if sweep is not None else [0.3, 0.5, 0.7, 1.5, 2.0]:
        configs.append((f"fused g={w}", {**MODES["fused"], "graph_weight": w, "index_weight": 1.0}))
    results: dict[str, dict[str, float]] = {}
    pmap = parent_map(s, {r for it in items for r in it.relevant}, ws)
    for name, cfg in configs:
        tot = {"recall": 0.0, "mrr": 0.0, "ndcg": 0.0, "parent_recall": 0.0, "parent_mrr": 0.0}
        for it in items:
            req = ContextRequest(question=it.question, product=it.product, version=it.version,
                                 max_chunks=k, **cfg)
            r = graph_context(s, store, llm, ws, req, searcher=searcher)
            ranked = [(f"{c.index}:{c.chunk_id}", c.chunk_id) for c in r.chunks]
            m = score(ranked, set(it.relevant), k)
            got = parent_map(s, {key for key, _ in ranked}, ws)
            m.update(parent_score([got.get(key, "") for key, _ in ranked],
                                  {pmap[x] for x in it.relevant if x in pmap}, k))
            for key in tot:
                tot[key] += m[key]
        results[name] = {key: round(v / max(len(items), 1), 4) for key, v in tot.items()}
    fused_variants = {n: v for n, v in results.items() if n.startswith("fused")}
    best = max(fused_variants, key=lambda n: (fused_variants[n]["ndcg"], fused_variants[n]["recall"]))
    return {"k": k, "questions": len(items), "results": results, "best": best}


def run_retrieve_eval(s, store, llm, cfg, items: list[EvalItem], *, k: int = 8, client=None,
                      use_graph: bool = True, rerank: str | None = None) -> dict[str, Any]:
    """Score the full retrieval path. A result counts for every chunk it returns (hits and expanded siblings)."""
    from .retrieve import RetrieveRequest, retrieve

    pmap = parent_map(s, {r for it in items for r in it.relevant})
    tot = {"recall": 0.0, "mrr": 0.0, "parent_recall": 0.0, "parent_mrr": 0.0, "ms": 0.0}
    for it in items:
        resp = retrieve(cfg, RetrieveRequest(question=it.question, product=it.product, version=it.version, k=k,
                                             use_graph=use_graph, rerank=rerank),
                        session=s, store=store, llm=llm, client=client)
        rel = set(it.relevant)
        covered: set[str] = set()
        first = 0.0
        for res in resp.results:
            keys = {f"{res.index}:{c}" for c in res.chunk_ids} | set(res.chunk_ids)
            got = rel & keys
            if got and not first:
                first = 1 / res.rank
            covered |= {r for r in rel if r in keys}
        tot["recall"] += len(covered) / len(rel)
        tot["mrr"] += first
        ps = parent_score([f"{r.index}:{r.parent_id}" for r in resp.results if r.parent_id],
                          {pmap[x] for x in it.relevant if x in pmap}, k)
        tot["parent_recall"] += ps["parent_recall"]
        tot["parent_mrr"] += ps["parent_mrr"]
        tot["ms"] += resp.stats.get("ms", {}).get("total", 0)
    n = max(len(items), 1)
    mode = ("fused" if use_graph else "index only") + (f" + {rerank} rerank" if rerank and rerank != "off" else "")
    return {"k": k, "questions": len(items), "mode": mode,
            "results": {key: round(v / n, 4) for key, v in tot.items()}}


def compare_retrieval(s, store, llm, cfg, items: list[EvalItem], *, k: int = 8, client=None) -> list[dict[str, Any]]:
    """Index only vs fused vs fused + each configured reranker, on the same questions."""
    from ..config import get_settings
    from . import rerank as rr

    runs: list[tuple[bool, str]] = [(False, "off"), (True, "off")]
    if any(x.semantic_config and x.index for x in cfg.indexes) or get_settings().retrieve_rerank == "semantic":
        runs.append((True, "semantic"))
    if rr.enabled():
        runs.append((True, "cohere"))
    return [run_retrieve_eval(s, store, llm, cfg, items, k=k, client=client, use_graph=g, rerank=m) for g, m in runs]
