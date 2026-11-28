"""Measure chunk retrieval: index-only vs graph-only vs fused (vs fused + rerank), and pick the graph weight.

Eval file (JSONL), one question per line, with the chunks a correct answer needs:
    {"question": "How do I load Viewer3D graphics in PDM?", "product": "PDM", "version": "2412",
     "relevant": ["tc-2412-docs:12345", "tc-2412-docs:12377"]}
`relevant` entries are "index:chunk_id" or a bare chunk id.

Besides chunk-level recall@k / MRR / nDCG, every mode reports parent-level recall and MRR: a hit on any chunk of
the right parent topic counts (that is what retrieval returns once parents are expanded). `run_retrieve_eval`
scores the full retrieval path (scope + hybrid search + graph + parent expansion) the same way.
"""

from __future__ import annotations

import math
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select

from ..db import ExternalChunk
from .context import ContextRequest, graph_context


class EvalItem(BaseModel):
    question: str
    product: str | None = None
    version: str | None = None
    relevant: list[str] = Field(default_factory=list)
    # unanswerable: the documentation should NOT answer it; the right outcome is coverage "partial" or "no"
    expect: Literal["answerable", "unanswerable"] = "answerable"

    @model_validator(mode="after")
    def _needs_relevant(self) -> EvalItem:
        if self.expect == "answerable" and not self.relevant:
            raise ValueError("an answerable question needs at least one relevant chunk id")
        return self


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
    cnt = {"answered": 0, "silent_error": 0, "false_abstain": 0, "abstain_ok": 0}
    per: list[dict[str, Any]] = []
    n_ans = sum(it.expect == "answerable" for it in items)
    n_un = len(items) - n_ans
    for it in items:
        resp = retrieve(cfg, RetrieveRequest(question=it.question, product=it.product, version=it.version, k=k,
                                             use_graph=use_graph, rerank=rerank),
                        session=s, store=store, llm=llm, client=client)
        verdict = resp.coverage.answerable
        cnt["answered"] += verdict == "yes"
        tot["ms"] += resp.stats.get("ms", {}).get("total", 0)
        row: dict[str, Any] = {"question": it.question, "expect": it.expect, "answerable": verdict,
                               "missing_terms": resp.coverage.missing_terms, "rank": 0, "recall": 0.0}
        if it.expect == "unanswerable":
            ok = verdict != "yes"
            cnt["abstain_ok"] += ok
            cnt["silent_error"] += not ok             # confidently "answered" something the docs don't cover
            row["outcome"] = "correctly not covered" if ok else "silent error: answered"
            per.append(row)
            continue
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
        if verdict == "yes" and not first:
            cnt["silent_error"] += 1                  # says "covered" but none of the right chunks came back
            row["outcome"] = "silent error: wrong chunks"
        elif verdict == "no" and first:
            cnt["false_abstain"] += 1                 # the right chunk was there but we'd say "not covered"
            row["outcome"] = "false 'not covered'"
        else:
            row["outcome"] = "found" if first else "not found"
        row.update(rank=round(1 / first) if first else 0, recall=round(len(covered) / len(rel), 3))
        per.append(row)
        ps = parent_score([f"{r.index}:{r.parent_id}" for r in resp.results if r.parent_id],
                          {pmap[x] for x in it.relevant if x in pmap}, k)
        tot["parent_recall"] += ps["parent_recall"]
        tot["parent_mrr"] += ps["parent_mrr"]
    na, n = max(n_ans, 1), max(len(items), 1)
    res_out = {key: round(v / (n if key == "ms" else na), 4) for key, v in tot.items()}
    res_out.update(answered=round(cnt["answered"] / n, 4), silent_error=round(cnt["silent_error"] / n, 4),
                   false_abstain=round(cnt["false_abstain"] / na, 4),
                   abstain_accuracy=round(cnt["abstain_ok"] / n_un, 4) if n_un else None)
    mode = ("fused" if use_graph else "index only") + (f" + {rerank} rerank" if rerank and rerank != "off" else "")
    return {"k": k, "questions": len(items), "answerable": n_ans, "unanswerable": n_un, "mode": mode,
            "results": res_out, "per_question": per}


def comparison_report(runs: list[dict[str, Any]]) -> str:
    """Control (index only) vs treatment (best run with the graph) as a Markdown report: summary metrics, win /
    loss / tie per question, and questions the documentation doesn't cover. Same shape as a classic A/B eval."""
    if not runs:
        return "# Retrieval evaluation\n\nNo runs.\n"
    control = next((r for r in runs if r["mode"] == "index only"), runs[0])
    others = [r for r in runs if r is not control] or [control]
    treat = max(others, key=lambda r: (r["results"]["parent_mrr"], r["results"]["parent_recall"]))
    lines = [f"# Retrieval evaluation: {control['mode']} vs {treat['mode']}", "",
             f"{control['questions']} questions, top {control['k']}. Control = the search index alone; treatment = the "
             "best run that adds the knowledge graph.", "",
             "| Run | Recall | MRR | Topic recall | Topic MRR | Silent errors | Abstention accuracy | ms / question |",
             "|---|---|---|---|---|---|---|---|"]

    def _p(v: Any) -> str:
        return "–" if v is None else f"{v:.0%}"

    for r in runs:
        x = r["results"]
        mark = " (control)" if r is control else " (treatment)" if r is treat else ""
        lines.append(f"| {r['mode']}{mark} | {x['recall']:.3f} | {x['mrr']:.3f} | {x['parent_recall']:.3f} | "
                     f"{x['parent_mrr']:.3f} | {_p(x.get('silent_error'))} | {_p(x.get('abstain_accuracy'))} | "
                     f"{x['ms']:.0f} |")
    lines += ["", "*Silent errors*: share of questions where the answer was marked covered but the right chunk was "
                  "missing, or a question the docs don't cover was answered anyway. *Abstention accuracy*: share of "
                  "unanswerable questions correctly marked as not (fully) covered."]
    pairs = [(a, b) for a, b in zip(control.get("per_question", []), treat.get("per_question", []), strict=False)
             if a.get("expect", "answerable") == "answerable"]

    def better(a: dict, b: dict) -> int:          # +1 treatment better, -1 worse, 0 same (rank 0 = not found)
        ra, rb = a["rank"] or 10**6, b["rank"] or 10**6
        return (ra > rb) - (ra < rb)

    wins = [(a, b) for a, b in pairs if better(a, b) > 0]
    losses = [(a, b) for a, b in pairs if better(a, b) < 0]
    lines += ["", f"**Per question:** treatment better on {len(wins)}, worse on {len(losses)}, "
                  f"same on {len(pairs) - len(wins) - len(losses)}.", ""]
    for title, rows in (("Treatment better", wins), ("Treatment worse", losses)):
        if rows:
            lines += [f"### {title}", "", "| Question | Rank (control) | Rank (treatment) |", "|---|---|---|"]
            lines += [f"| {a['question'][:120]} | {a['rank'] or '–'} | {b['rank'] or '–'} |" for a, b in rows]
            lines.append("")
    silent = [b for b in treat.get("per_question", []) if str(b.get("outcome", "")).startswith("silent error")]
    if silent:
        lines += ["### Silent errors (fix these first)", "", "| Question | Expected | Outcome |", "|---|---|---|"]
        lines += [f"| {b['question'][:120]} | {b.get('expect', 'answerable')} | {b['outcome']} |" for b in silent]
        lines.append("")
    uncovered = [b for b in treat.get("per_question", []) if b.get("answerable") in ("no", "partial")
                 and b.get("expect", "answerable") == "answerable"]
    if uncovered:
        lines += ["### Answerable questions marked not (fully) covered", "", "| Question | Verdict | Missing |", "|---|---|---|"]
        lines += [f"| {b['question'][:120]} | {b['answerable']} | {', '.join(b.get('missing_terms') or []) or '–'} |"
                  for b in uncovered]
        lines.append("")
    return "\n".join(lines) + "\n"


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
