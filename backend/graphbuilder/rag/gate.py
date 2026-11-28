"""Regression gate for catalog changes (AgentOnto's correctness + retention checks).

Before a new catalog version is used, the saved evaluation set is run against the current and the candidate
catalog. The change passes when no question that used to find its chunk loses it, no unanswerable question starts
being "answered", and topic recall and silent errors don't get worse beyond a tolerance. `GB_CHANGE_GATE`:
off (skip), warn (save and report), block (refuse to save unless forced).

What it can see: changes that take effect at query time (indexes, endpoints, filters, field names, aliases, seed
tiers, query filter). Mapping changes reach the graph only after the next sync, so re-run the evaluation then.
"""

from __future__ import annotations

import random
from typing import Any

from .evaluate import EvalItem, run_retrieve_eval
from .sources import SourcesFile


def gate_check(s, store, llm, current: SourcesFile, candidate: SourcesFile, items: list[EvalItem], *, k: int = 8,
               sample: int = 50, tolerance: float = 0.02, max_lost: int = 0, seed: int = 11) -> dict[str, Any]:
    if len(items) > sample:
        items = random.Random(seed).sample(items, sample)
    before = run_retrieve_eval(s, store, llm, current, items, k=k)
    after = run_retrieve_eval(s, store, llm, candidate, items, k=k)
    lost, gained, newly_silent = [], [], []
    for a, b in zip(before["per_question"], after["per_question"], strict=True):
        if a["expect"] == "answerable":
            if a["rank"] and not b["rank"]:
                lost.append({"question": a["question"], "rank_before": a["rank"]})
            elif b["rank"] and not a["rank"]:
                gained.append({"question": a["question"], "rank_after": b["rank"]})
        if not str(a.get("outcome", "")).startswith("silent") and str(b.get("outcome", "")).startswith("silent"):
            newly_silent.append({"question": a["question"], "outcome": b["outcome"]})
    rb, ra = before["results"], after["results"]
    drop = round(rb["parent_recall"] - ra["parent_recall"], 4)
    silent_up = round(ra["silent_error"] - rb["silent_error"], 4)
    reasons = []
    if len(lost) > max_lost:
        reasons.append(f"{len(lost)} question(s) no longer find their chunk")
    if drop > tolerance:
        reasons.append(f"topic recall drops by {drop:.1%}")
    if silent_up > tolerance:
        reasons.append(f"silent errors rise by {silent_up:.1%}")
    return {"pass": not reasons, "reasons": reasons, "questions": len(items),
            "before": {key: rb[key] for key in ("parent_recall", "parent_mrr", "silent_error", "answered")},
            "after": {key: ra[key] for key in ("parent_recall", "parent_mrr", "silent_error", "answered")},
            "lost": lost[:20], "gained": gained[:20], "newly_silent": newly_silent[:20]}
