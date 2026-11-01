"""Extraction quality evaluation against a gold set.

Usage:
  GB_LLM_PROVIDER=bedrock python -m graphbuilder.evals evals/gold_bfsi.jsonl --seed bfsi [--min-f1 0.7]

Gold file: JSON lines of {"text": ..., "entities": [{"class_name","name"}], "relations": [{"source","relation","target"}]}
Entities match on (class root, normalized name); relations on (normalized source, relation, normalized target).
Exits non-zero if entity or relation F1 is below --min-f1 (use as a CI quality gate).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .llm import get_llm
from .ontology.seeds import load_seed
from .pipeline.extract import class_root, extract_chunk
from .pipeline.normalize import normalize_name


def prf(pred: set, gold: set) -> dict[str, float]:
    tp = len(pred & gold)
    p = tp / len(pred) if pred else (1.0 if not gold else 0.0)
    r = tp / len(gold) if gold else 1.0
    f = 2 * p * r / (p + r) if p + r else 0.0
    return {"precision": round(p, 3), "recall": round(r, 3), "f1": round(f, 3), "tp": tp,
            "pred": len(pred), "gold": len(gold)}


def evaluate(path: Path, seed: str) -> dict:
    onto = load_seed(seed)
    llm = get_llm()
    ep, eg, rp, rg = set(), set(), set(), set()
    for i, line in enumerate(path.read_text().splitlines()):
        if not line.strip():
            continue
        ex = json.loads(line)
        res = extract_chunk(llm, onto, ex["text"])
        refs = {e.ref: normalize_name(e.name) for e in res.entities}
        ep |= {(i, class_root(onto, e.class_name), normalize_name(e.name)) for e in res.entities if onto.cls(e.class_name)}
        eg |= {(i, class_root(onto, e["class_name"]), normalize_name(e["name"])) for e in ex["entities"]}
        rp |= {(i, refs.get(r.source_ref), r.relation, refs.get(r.target_ref)) for r in res.relations}
        rg |= {(i, normalize_name(r["source"]), r["relation"], normalize_name(r["target"])) for r in ex["relations"]}
    return {"entities": prf(ep, eg), "relations": prf(rp, rg)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("gold", type=Path)
    ap.add_argument("--seed", default="bfsi")
    ap.add_argument("--min-f1", type=float, default=0.0)
    a = ap.parse_args()
    out = evaluate(a.gold, a.seed)
    print(json.dumps(out, indent=2))
    if min(out["entities"]["f1"], out["relations"]["f1"]) < a.min_f1:
        sys.exit(1)


if __name__ == "__main__":
    main()
