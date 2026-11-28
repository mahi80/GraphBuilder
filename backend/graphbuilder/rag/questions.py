"""Generate evaluation questions from the indexes themselves (the "preparation phase" idea from AgentOnto).

* **Answerable**: sample chunks spread across topics; an LLM (your in-tenant deployment) writes the question a
  user would ask that the chunk answers. The chunk is the gold answer (`relevant`), so no expert has to label it.
  Questions that copy long spans of the text, are too short or duplicate another are dropped.
* **Unanswerable** (to test "not covered by the docs"): real questions with an identifier that exists nowhere in
  the documentation (a made-up standard or error code), plus optional off-topic questions the LLM writes.

Experts then only review a sample instead of writing hundreds of questions. Reads the index; writes nothing.
"""

from __future__ import annotations

import random
import re
from typing import Any

from pydantic import BaseModel, Field

from ..pipeline.normalize import normalize_name
from .sources import SourceDef, SourcesFile, iter_records

SYSTEM = (
    "You write test questions for a documentation search system. For each numbered passage, write ONE question a "
    "real user of the product would type, which that passage answers. Use the user's words, not the passage's "
    "headings; do not copy sentences; do not mention 'the passage' or 'the documentation'; 6 to 30 words. "
    "Skip a passage (omit it) if it is only navigation, a table of contents, legal text or too vague to answer a "
    "question."
)
OFFTOPIC_SYSTEM = (
    "You write test questions that a documentation search system should NOT be able to answer. Given a product "
    "name and some of its topic titles, write questions a user of that product might plausibly ask but that its "
    "documentation almost certainly does not cover: other vendors' tools, unrelated regulations, pricing, "
    "roadmaps, people. 6 to 25 words each. No questions about the listed topics."
)
FAKE_IDS = ["ISO 99871", "IEC 97413", "error code ZX-40417", "SAE J9938", "21 CFR Part 977", "error E-99172"]


class _Q(BaseModel):
    ref: int = Field(description="number of the passage the question is about")
    question: str


class GeneratedQuestions(BaseModel):
    questions: list[_Q]


class OffTopicQuestions(BaseModel):
    questions: list[str]


def _copies_text(question: str, text: str, span: int = 8) -> bool:
    """True when the question repeats `span` consecutive words of the passage (too extractive to test search)."""
    q = re.findall(r"\w+", question.lower())
    t = " ".join(re.findall(r"\w+", text.lower()))
    return any(" ".join(q[i:i + span]) in t for i in range(len(q) - span + 1))


def sample_chunks(cfg: SourcesFile, src: SourceDef, n: int, *, seed: int = 7, pool: int | None = None,
                  min_chars: int = 200) -> list:
    """Up to n chunks with enough text, at most one per topic, spread over the first `pool` chunks."""
    recs = [r for r in iter_records(cfg, src, limit=pool or max(n * 6, 300)) if len(r.text.strip()) >= min_chars]
    by_topic: dict[str, Any] = {}
    for r in recs:
        by_topic.setdefault(r.parent_id or r.external_id, r)
    picked = list(by_topic.values())
    random.Random(seed).shuffle(picked)
    return picked[:n]


def generate_questions(cfg: SourcesFile, src: SourceDef, llm, *, n: int = 50, unanswerable: int = 10,
                       offtopic: bool = True, seed: int = 7, batch: int = 5, max_chars: int = 1800,
                       workspace: str = "") -> dict[str, Any]:
    chunks = sample_chunks(cfg, src, n, seed=seed)
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    dropped = {"copied": 0, "length": 0, "duplicate": 0, "skipped_by_model": 0}
    for i in range(0, len(chunks), batch):
        part = chunks[i:i + batch]
        user = "\n\n".join(f"[{j + 1}] {c.breadcrumb or c.title}\n{c.text[:max_chars]}" for j, c in enumerate(part))
        out = llm.structured(SYSTEM, f"PRODUCT: {src.product} {src.version}\n\n{user}", GeneratedQuestions,
                             purpose="eval_questions", workspace_id=workspace, temperature=0.3)
        got = {q.ref for q in out.questions}
        dropped["skipped_by_model"] += sum(1 for j in range(len(part)) if j + 1 not in got)
        for q in out.questions:
            if not 1 <= q.ref <= len(part):
                continue
            c, text = part[q.ref - 1], q.question.strip()
            words = len(text.split())
            key = normalize_name(text)
            if not 4 <= words <= 40:
                dropped["length"] += 1
            elif _copies_text(text, c.text):
                dropped["copied"] += 1
            elif key in seen:
                dropped["duplicate"] += 1
            else:
                seen.add(key)
                items.append({"question": text, "product": src.product, "version": src.version,
                              "relevant": [f"{src.name}:{c.external_id}"], "expect": "answerable",
                              "origin": "generated", "source_title": c.title})
    rng = random.Random(seed + 1)
    neg: list[dict[str, Any]] = []
    for it in rng.sample(items, min(len(items), max(0, unanswerable // 2 if offtopic else unanswerable))):
        fake = rng.choice(FAKE_IDS)
        neg.append({"question": f"{it['question'].rstrip('?. ')}, as required by {fake}?", "product": src.product,
                    "version": src.version, "relevant": [], "expect": "unanswerable", "origin": "made-up identifier"})
    if offtopic and unanswerable - len(neg) > 0:
        titles = ", ".join(sorted({c.title for c in chunks if c.title})[:25])
        try:
            off = llm.structured(OFFTOPIC_SYSTEM, f"PRODUCT: {src.product}\nTOPICS: {titles}\n"
                                 f"Write {unanswerable - len(neg)} questions.", OffTopicQuestions,
                                 purpose="eval_questions", workspace_id=workspace, temperature=0.5)
            for q in off.questions[: unanswerable - len(neg)]:
                if 4 <= len(q.split()) <= 40:
                    neg.append({"question": q.strip(), "product": src.product, "version": src.version,
                                "relevant": [], "expect": "unanswerable", "origin": "off-topic"})
        except Exception as e:  # off-topic questions are a bonus; the made-up identifiers already test abstention
            dropped["offtopic_error"] = str(e)[:200]
    return {"items": items + neg, "answerable": len(items), "unanswerable": len(neg), "chunks_sampled": len(chunks),
            "dropped": dropped,
            "note": "Generated questions are labelled by their source chunk. Have an expert review a sample "
                    "(about 10 %) before using the numbers for a go / no-go decision."}
