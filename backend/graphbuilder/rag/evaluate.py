"""Measure chunk retrieval: index-only vs graph-only vs fused (vs fused + rerank), and pick the graph weight.

Eval file (JSONL), one question per line, with the chunks a correct answer needs:
    {"question": "How do I load IGX graphics in Teamcenter?", "product": "Teamcenter", "version": "2412",
     "relevant": ["tc-2412-docs:12345", "tc-2412-docs:12377"]}
`relevant` entries are "index:chunk_id" or a bare chunk id.
"""

from __future__ import annotations

import math
from typing import Any

from pydantic import BaseModel, Field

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
    for name, cfg in configs:
        tot = {"recall": 0.0, "mrr": 0.0, "ndcg": 0.0}
        for it in items:
            req = ContextRequest(question=it.question, product=it.product, version=it.version,
                                 max_chunks=k, **cfg)
            r = graph_context(s, store, llm, ws, req, searcher=searcher)
            m = score([(f"{c.index}:{c.chunk_id}", c.chunk_id) for c in r.chunks], set(it.relevant), k)
            for key in tot:
                tot[key] += m[key]
        results[name] = {key: round(v / max(len(items), 1), 4) for key, v in tot.items()}
    fused_variants = {n: v for n, v in results.items() if n.startswith("fused")}
    best = max(fused_variants, key=lambda n: (fused_variants[n]["ndcg"], fused_variants[n]["recall"]))
    return {"k": k, "questions": len(items), "results": results, "best": best}
