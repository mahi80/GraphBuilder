"""Index profile: what is really in each index, before anything is built. Reads only.

For every index it reads the true chunk count and a sample of chunks (text + mapped fields, never vectors), then
reports how full each metadata field is, the topic / book / chapter structure, what the text rules would extract
(standards, DITA markup, cross-references), encoding problems, text shared with other versions of the product,
the measured read rate, and an estimate of the graph it would produce (nodes, edges, Cosmos RU and storage, sync
time). The estimates are planning numbers from a sample; the pilot replaces them with measurements.

    python -m graphbuilder.cli rag profile --all --sample 2000 --csv profile.csv
"""

from __future__ import annotations

import csv
import hashlib
import io
import time
from collections import defaultdict
from typing import Any

import httpx
from pydantic import BaseModel, Field

from .metadata import content_entities, xref_texts
from .sources import SKIP_LIMIT, ContentRules, SourceDef, SourcesFile, iter_records, meta_map

RU_PER_NODE = 20          # write incl. existence read (see implementation plan 5.5)
RU_PER_EDGE = 30
KB_PER_ELEMENT = 1.0
XREF_RESOLVE_RATE = 0.5   # share of link texts expected to match a topic title (measured after the pilot)
_MOJIBAKE = ("â€", "Ã©", "Ã¨", "Ã¶", "Ã¼", "Â ")


class ProfileResult(BaseModel):
    source: str
    workspace: str
    product: str = ""
    version: str = ""
    total: int | None = None
    sampled: int = 0
    read_rate_per_s: float = 0.0
    fill: dict[str, float] = Field(default_factory=dict)          # field -> share of sampled chunks with a value
    topics_in_sample: int = 0
    chunks_per_topic: float = 0.0
    books_in_sample: int = 0
    chapters_in_sample: int = 0
    per_chunk: dict[str, float] = Field(default_factory=dict)     # standards, markup, xrefs per chunk
    top_standards: list[tuple[str, int]] = Field(default_factory=list)
    encoding_issue_rate: float = 0.0
    shared_text: dict[str, float] = Field(default_factory=dict)  # other source -> share of sample with same text
    estimate: dict[str, Any] = Field(default_factory=dict)
    problems: list[str] = Field(default_factory=list)
    error: str = ""
    shas: set[str] = Field(default_factory=set, exclude=True)


def _scale(distinct: int, sampled: int, total: int) -> int:
    """Distinct values grow slower than the corpus (Heaps' law, exponent ~0.5): a rough upper estimate."""
    if not sampled or not total or total <= sampled:
        return distinct
    return int(distinct * (total / sampled) ** 0.5)


def profile_source(cfg: SourcesFile, src: SourceDef, *, sample: int = 2000,
                   client: httpx.Client | None = None) -> ProfileResult:
    res = ProfileResult(source=src.name, workspace=src.ws, product=src.product, version=src.version)
    mm = meta_map(cfg, src)
    rules = (mm.content if mm and mm.content else None) or ContentRules()
    total: list[int] = []
    filled: dict[str, int] = defaultdict(int)
    fields = [e.field for e in mm.entities] if mm else []
    topic_field = mm.topic.id if mm and mm.topic else ""
    topics: dict[str, set[str]] = defaultdict(set)              # topic -> distinct entity keys (all its chunks)
    books, chapters, std_count = set(), set(), defaultdict(int)
    n = n_title = n_bad = std_n = markup_n = xref_n = 0
    started = time.monotonic()
    try:
        for rec in iter_records(cfg, src, client=client, limit=sample, on_total=total.append):
            n += 1
            n_title += bool(rec.title.strip())
            for fld in fields:
                filled[fld] += bool(rec.meta.get(fld))
            tid = (rec.meta.get(topic_field) or [rec.parent_id or rec.external_id])[0]
            ents = content_entities(rec.text, rules)
            xrefs = xref_texts(rec.text)
            std_n += sum(c == rules.standard_class for c, _ in ents)
            markup_n += sum(c != rules.standard_class for c, _ in ents)
            xref_n += len(xrefs)
            for c, name in ents:
                if c == rules.standard_class:
                    std_count[name] += 1
            keys = {f"{c}|{nm.lower()}" for c, nm in ents}
            for fld in fields:
                keys |= {f"{fld}|{v.lower()}" for v in rec.meta.get(fld, [])}
            topics[tid] |= keys
            if rec.meta.get("book_id") or rec.meta.get("book_title"):
                bk = (rec.meta.get("book_id") or rec.meta.get("book_title"))[0]
                books.add(bk)
                if rec.meta.get("chapter_title"):
                    chapters.add(f"{bk}|{rec.meta['chapter_title'][0]}")
            n_bad += any(m in rec.text for m in _MOJIBAKE)
            res.shas.add(hashlib.sha256(rec.text.encode()).hexdigest())
    except (httpx.HTTPError, PermissionError, ValueError, FileNotFoundError) as e:
        res.error = str(e)[:300]
        res.problems.append(f"can't read the index: {res.error}")
        return res
    took = max(time.monotonic() - started, 1e-6)
    res.sampled, res.total = n, (total[0] if total else None)
    if not n:
        res.problems.append("no chunks read")
        return res
    res.read_rate_per_s = round(n / took, 1)
    res.fill = {"title": round(n_title / n, 3), **{f: round(filled[f] / n, 3) for f in fields}}
    res.topics_in_sample = len(topics)
    res.chunks_per_topic = round(n / max(len(topics), 1), 2)
    res.books_in_sample, res.chapters_in_sample = len(books), len(chapters)
    res.per_chunk = {"standards": round(std_n / n, 2), "markup": round(markup_n / n, 2),
                     "xrefs": round(xref_n / n, 2)}
    res.top_standards = sorted(std_count.items(), key=lambda kv: -kv[1])[:8]
    res.encoding_issue_rate = round(n_bad / n, 3)

    tot = res.total or n
    est_topics = int(tot / res.chunks_per_topic)
    distinct = len(set().union(*topics.values()))
    est_entities = _scale(distinct, n, tot)
    est_chapters = _scale(len(chapters), n, tot)
    ents_per_topic = sum(len(v) for v in topics.values()) / max(len(topics), 1)
    xrefs_per_topic = xref_n / max(len(topics), 1)
    nodes = est_topics + est_entities + est_chapters + len(books)
    edges = int(est_topics * (ents_per_topic + 1) + est_chapters + est_topics * xrefs_per_topic * XREF_RESOLVE_RATE)
    res.estimate = {
        "topics": est_topics, "entities": est_entities, "chapters": est_chapters, "nodes": nodes, "edges": edges,
        "cosmos_ru_initial": nodes * RU_PER_NODE + edges * RU_PER_EDGE,
        "cosmos_gb": round((nodes + edges) * KB_PER_ELEMENT / 1024 / 1024, 2),
        "sync_hours_one_job": round(tot / res.read_rate_per_s / 3600, 2),
    }

    empty = [f for f in fields if filled[f] == 0]
    if empty:
        res.problems.append(f"empty in every sampled chunk: {', '.join(empty)} (graph comes from titles and text; "
                            "enable metadata.content)")
    if res.fill["title"] < 0.9:
        res.problems.append(f"title missing on {1 - res.fill['title']:.0%} of chunks")
    if res.encoding_issue_rate > 0.01:
        res.problems.append(f"encoding errors (e.g. bullets as 'â€¢') in {res.encoding_issue_rate:.0%} of chunks: "
                            "fix UTF-8 decoding in the ingestion pipeline")
    order_by = src.order_by if src.order_by is not None else cfg.order_by
    if src.index and not order_by and tot > SKIP_LIMIT:
        res.problems.append(f"{tot:,} chunks but no order_by: the sync stops at {SKIP_LIMIT:,}")
    if mm and mm.content is None and empty:
        res.problems.append("metadata.content is not configured")
    return res


def profile_many(cfg: SourcesFile, sources: list[SourceDef], *, sample: int = 2000,
                 client: httpx.Client | None = None, progress=None) -> list[ProfileResult]:
    """Profile several indexes and compare the samples of versions of the same product (shared text)."""
    out: list[ProfileResult] = []
    for src in sources:
        r = profile_source(cfg, src, sample=sample, client=client)
        out.append(r)
        if progress:
            progress(r)
    by_ws: dict[str, list[ProfileResult]] = defaultdict(list)
    for r in out:
        by_ws[r.workspace].append(r)
    for group in by_ws.values():
        for a in group:
            for b in group:
                if a is not b and a.shas and b.shas:
                    a.shared_text[b.source] = round(len(a.shas & b.shas) / len(a.shas), 3)
    return out


def summary(results: list[ProfileResult]) -> dict[str, Any]:
    ok = [r for r in results if not r.error]
    return {
        "indexes": len(results), "failed": len(results) - len(ok),
        "chunks": sum(r.total or 0 for r in ok),
        "nodes": sum(r.estimate.get("nodes", 0) for r in ok), "edges": sum(r.estimate.get("edges", 0) for r in ok),
        "cosmos_ru_initial": sum(r.estimate.get("cosmos_ru_initial", 0) for r in ok),
        "cosmos_gb": round(sum(r.estimate.get("cosmos_gb", 0) for r in ok), 2),
        "indexes_without_metadata": [r.source for r in ok if r.fill and all(
            v == 0 for k, v in r.fill.items() if k != "title")],
        "note": "Estimates from samples; topic nodes shared across versions of a product line are counted once per "
                "index here, so the real graph is smaller where versions share text (see shared_text).",
    }


COLUMNS = ["source", "product", "version", "total", "sampled", "read_rate_per_s", "chunks_per_topic",
           "fill_title", "empty_fields", "standards_per_chunk", "markup_per_chunk", "xrefs_per_chunk",
           "encoding_issue_rate", "max_shared_text", "est_nodes", "est_edges", "est_cosmos_ru", "est_cosmos_gb",
           "est_sync_hours", "problems"]


def _row(r: ProfileResult) -> dict[str, Any]:
    e = r.estimate
    return {
        "source": r.source, "product": r.product, "version": r.version, "total": r.total, "sampled": r.sampled,
        "read_rate_per_s": r.read_rate_per_s, "chunks_per_topic": r.chunks_per_topic,
        "fill_title": r.fill.get("title"), "empty_fields": " ".join(k for k, v in r.fill.items() if v == 0),
        "standards_per_chunk": r.per_chunk.get("standards"), "markup_per_chunk": r.per_chunk.get("markup"),
        "xrefs_per_chunk": r.per_chunk.get("xrefs"), "encoding_issue_rate": r.encoding_issue_rate,
        "max_shared_text": max(r.shared_text.values(), default=None), "est_nodes": e.get("nodes"),
        "est_edges": e.get("edges"), "est_cosmos_ru": e.get("cosmos_ru_initial"), "est_cosmos_gb": e.get("cosmos_gb"),
        "est_sync_hours": e.get("sync_hours_one_job"), "problems": " | ".join(r.problems),
    }


def to_csv(results: list[ProfileResult]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=COLUMNS)
    w.writeheader()
    for r in results:
        w.writerow(_row(r))
    return buf.getvalue()


def format_table(results: list[ProfileResult]) -> str:
    head = f"{'index':34s} {'chunks':>10s} {'ch/topic':>8s} {'empty fields':24s} {'std':>5s} {'mark':>5s} " \
           f"{'xref':>5s} {'nodes':>10s} {'edges':>11s} {'GB':>6s} {'sync h':>6s}"
    lines = [head, "-" * len(head)]
    for r in results:
        if r.error:
            lines.append(f"{r.source[:34]:34s} ERROR {r.error[:90]}")
            continue
        row = _row(r)
        lines.append(f"{r.source[:34]:34s} {r.total or 0:>10,} {r.chunks_per_topic:>8} "
                     f"{row['empty_fields'][:24]:24s} {row['standards_per_chunk']:>5} {row['markup_per_chunk']:>5} "
                     f"{row['xrefs_per_chunk']:>5} {row['est_nodes']:>10,} {row['est_edges']:>11,} "
                     f"{row['est_cosmos_gb']:>6} {row['est_sync_hours']:>6}")
        for p in r.problems:
            lines.append(f"{'':34s}   ! {p}")
    s = summary(results)
    lines += ["", f"{s['indexes']} index(es), {s['failed']} unreadable: {s['chunks']:,} chunks, "
                  f"~{s['nodes']:,} nodes, ~{s['edges']:,} edges, ~{s['cosmos_gb']} GB in Cosmos, "
                  f"~{s['cosmos_ru_initial'] / 1e6:,.0f} M RU initial write",
              "Estimates from samples; versions that share text produce fewer topic nodes than shown."]
    return "\n".join(lines)
