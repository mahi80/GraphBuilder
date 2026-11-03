"""Import chunks from existing RAG indexes into GraphBuilder, keeping the chatbot's chunk ids and metadata.

Built for large estates (tens of GB, dozens of product/version indexes):
* streams the index (never loads it whole), commits every BATCH rows, safe to re-run (incremental);
* identical text across versions/indexes is stored and extracted ONCE; each copy still gets its own
  ExternalChunk row (index, chunk id, url, breadcrumb, product, version) for filtering and citations;
* chunks removed from the index are marked `gone` (facts stay; they are governed separately);
* nothing is sent to an LLM here. Extraction is queued separately and can be scoped by product/version.
"""

from __future__ import annotations

import hashlib
import re
import time
from collections import defaultdict
from typing import Any

from sqlalchemy import func, select, update

from ..config import get_settings
from ..db import Chunk, Document, ExternalChunk, audit, new_id, now, session_scope
from ..pipeline.ingest import redact_pii
from .metadata import meta_header
from .sources import MetadataMap, Record, SourceDef, SourcesFile, iter_records, meta_map

BATCH = 500
CONTENT_TYPE = "text/x-rag-chunk"


def content_sha(text: str) -> str:
    return hashlib.sha256(re.sub(r"\s+", " ", text).strip().encode()).hexdigest()


def chunk_text(rec: Record, mm: MetadataMap | None = None) -> str:
    """What the extractor sees: the breadcrumb gives the LLM the chunk's place in the docs (version-free, so the
    same text in 2312 and 2412 dedupes to one chunk), plus the mapped metadata (application, command ...)."""
    head = rec.breadcrumb or rec.title
    meta = meta_header(rec, mm) if mm else ""
    lines = [x for x in (f"[{head}]" if head else "", meta) if x]
    return "\n".join([*lines, rec.text])


def _doc_key(ws: str, source: str, rec: Record) -> str:
    return hashlib.sha256(f"rag|{ws}|{source}|{rec.parent_id or rec.external_id}".encode()).hexdigest()


def sync_source(ws: str, cfg: SourcesFile, src: SourceDef, actor: str, *, client=None, limit: int | None = None,
                extract: bool = False, auto_approve_threshold: float | None = None, progress=None) -> dict[str, Any]:
    st = get_settings()
    run = new_id()
    stats = {"source": src.name, "product": src.product, "version": src.version, "seen": 0, "new_chunks": 0,
             "deduplicated": 0, "unchanged": 0, "changed": 0, "gone": 0, "skipped_empty": 0}
    to_extract: dict[str, list[str]] = defaultdict(list)       # document id -> new chunk ids
    batch: list[Record] = []
    started = time.monotonic()
    mm = meta_map(cfg, src)
    mgraph = None
    if mm:
        from ..graph import get_graph_store
        from .metadata import MetadataGraph, ensure_ontology

        with session_scope() as s:
            version, onto = ensure_ontology(s, ws, mm, actor)
        mgraph = MetadataGraph(ws, mm, onto, get_graph_store(), version=version)

    def set_total(n: int) -> None:
        stats["total"] = n

    def flush() -> None:
        if not batch:
            return
        with session_scope() as s:
            pairs = _apply_batch(s, ws, src.name, batch, run, stats, to_extract, st.redact_pii, mm)
            if mgraph is not None:
                mgraph.apply(s, pairs)
                stats.update(mgraph.stats)
        batch.clear()
        if progress:
            took = max(time.monotonic() - started, 1e-6)
            live = {**stats, "elapsed_s": round(took, 1), "rate_per_s": round(stats["seen"] / took, 1)}
            if stats.get("total"):
                left = max(stats["total"] - stats["seen"], 0)
                live["eta_s"] = round(left / max(live["rate_per_s"], 1e-6))
            progress(live)

    for rec in iter_records(cfg, src, client=client, limit=limit, on_total=set_total if progress else None):
        stats["seen"] += 1
        batch.append(rec)
        if len(batch) >= BATCH:
            flush()
    flush()
    if mgraph is not None and mgraph.mm.content:
        with session_scope() as s:
            mgraph.finish(s)
            stats.update(mgraph.stats)
    with session_scope() as s:
        if limit is None:   # a full pass: anything not seen this run was deleted from the index
            res = s.execute(update(ExternalChunk).where(
                ExternalChunk.workspace_id == ws, ExternalChunk.source == src.name,
                ExternalChunk.sync_run != run, ExternalChunk.status == "active").values(status="gone"))
            stats["gone"] = res.rowcount or 0
        if extract:
            stats["extraction_jobs"] = queue_extraction(s, ws, to_extract, actor, auto_approve_threshold)
        audit(s, ws, actor, "rag.sync", "source", src.name, **{k: v for k, v in stats.items() if k != "source"})
    return stats


def _apply_batch(s, ws: str, source: str, recs: list[Record], run: str, stats: dict, to_extract: dict,
                 redact: bool, mm: MetadataMap | None = None) -> list[tuple[Record, str]]:
    existing = {e.external_id: e for e in s.scalars(select(ExternalChunk).where(
        ExternalChunk.workspace_id == ws, ExternalChunk.source == source,
        ExternalChunk.external_id.in_([r.external_id for r in recs])))}
    prepared = []
    for r in recs:
        if redact:
            r.text, _ = redact_pii(r.text)
        prepared.append((r, content_sha(r.text)))
    shas = {sha for _, sha in prepared}
    known = dict(s.execute(select(ExternalChunk.content_sha, func.min(ExternalChunk.chunk_id)).where(
        ExternalChunk.workspace_id == ws, ExternalChunk.content_sha.in_(shas),
        ExternalChunk.chunk_id.is_not(None)).group_by(ExternalChunk.content_sha)).all())
    docs: dict[str, Document] = {}
    pairs: list[tuple[Record, str]] = []
    for r, sha in prepared:
        row = existing.get(r.external_id)
        if row is not None and row.content_sha == sha and row.chunk_id:
            stats["unchanged"] += 1
        else:
            if row is not None:
                stats["changed"] += 1
            cid = known.get(sha)
            if cid:
                stats["deduplicated"] += 1
            else:
                cid = _new_chunk(s, ws, source, r, docs, mm)
                known[sha] = cid
                to_extract[docs[_doc_key(ws, source, r)].id].append(cid)
                stats["new_chunks"] += 1
            if row is None:
                row = ExternalChunk(workspace_id=ws, source=source, external_id=r.external_id)
                s.add(row)
            row.content_sha, row.chunk_id = sha, cid
        row.parent_id, row.url, row.title = r.parent_id[:300], r.url, r.title
        row.breadcrumb, row.product, row.version = r.breadcrumb, r.product[:100], r.version[:50]
        row.status, row.sync_run, row.synced_at = "active", run, now()
        if row.chunk_id:
            pairs.append((r, row.chunk_id))
    return pairs


def _new_chunk(s, ws: str, source: str, r: Record, docs: dict[str, Document], mm: MetadataMap | None = None) -> str:
    key = _doc_key(ws, source, r)
    doc = docs.get(key) or s.scalars(select(Document).where(Document.workspace_id == ws,
                                                             Document.sha256 == key)).first()
    if doc is None:
        name = f"{source}: {r.title or r.breadcrumb or r.parent_id or r.external_id}"
        doc = Document(workspace_id=ws, filename=name[:500], content_type=CONTENT_TYPE, sha256=key, n_chunks=0,
                       created_by="rag-import", status="ingested")
        s.add(doc)
        s.flush()
    docs[key] = doc
    text = chunk_text(r, mm)
    c = Chunk(document_id=doc.id, workspace_id=ws, seq=doc.n_chunks, page=None, start=0, text=text)
    doc.n_chunks += 1
    if doc.status in ("done", "failed"):
        doc.status = "ingested"            # has chunks that still need extraction
    s.add(c)
    s.flush()
    return c.id


def queue_extraction(s, ws: str, by_doc: dict[str, list[str]], actor: str,
                     auto_approve_threshold: float | None = None) -> int:
    from ..jobs import enqueue

    n = 0
    for doc_id, cids in by_doc.items():
        if not cids:
            continue
        params: dict[str, Any] = {"document_id": doc_id, "chunk_ids": cids, "skip_done": True}
        if auto_approve_threshold is not None:
            params["auto_approve_threshold"] = auto_approve_threshold
        enqueue(s, ws, "extract_document", params, actor)
        doc = s.get(Document, doc_id)
        if doc is not None:
            doc.status = "queued"
        n += 1
    return n


def _version_key(v: str) -> tuple:
    return tuple(int(x) if x.isdigit() else x for x in re.split(r"[.\-_ ]", v or "") if x)


def scoped_chunks(s, ws: str, *, products: list[str] | None = None, versions: list[str] | None = None,
                  latest_only: bool = False) -> dict[str, list[str]]:
    """Chunks (grouped by document) that still need extraction, limited to products/versions.

    latest_only: per product, only the highest version (older versions then add only text that changed)."""
    from ..db import ChunkRun

    q = select(ExternalChunk.product, ExternalChunk.version, ExternalChunk.chunk_id).where(
        ExternalChunk.workspace_id == ws, ExternalChunk.status == "active", ExternalChunk.chunk_id.is_not(None))
    if products:
        q = q.where(ExternalChunk.product.in_(products))
    if versions:
        q = q.where(ExternalChunk.version.in_(versions))
    rows = s.execute(q).all()
    if latest_only:
        best: dict[str, str] = {}
        for p, v, _ in rows:
            if p not in best or _version_key(v) > _version_key(best[p]):
                best[p] = v
        rows = [r for r in rows if best.get(r[0]) == r[1]]
    cids = list(dict.fromkeys(r[2] for r in rows))
    done: set[str] = set()
    for i in range(0, len(cids), 5000):
        done |= set(s.scalars(select(ChunkRun.chunk_id).where(ChunkRun.chunk_id.in_(cids[i:i + 5000]))))
    todo = [c for c in cids if c not in done]
    by_doc: dict[str, list[str]] = defaultdict(list)
    for i in range(0, len(todo), 5000):
        for cid, doc in s.execute(select(Chunk.id, Chunk.document_id).where(Chunk.id.in_(todo[i:i + 5000]))):
            by_doc[doc].append(cid)
    return by_doc


def estimate(s, ws: str, *, tokens_per_s: float | None = None, workers: int = 1) -> dict[str, Any]:
    """How big is the job? Raw vs. deduplicated text and the extraction time it implies."""
    from ..db import ChunkRun

    st = get_settings()
    tps = tokens_per_s or st.est_tokens_per_s
    rows = s.execute(select(ExternalChunk.product, ExternalChunk.version, ExternalChunk.chunk_id,
                            func.length(Chunk.text)).join(Chunk, Chunk.id == ExternalChunk.chunk_id).where(
        ExternalChunk.workspace_id == ws, ExternalChunk.status == "active")).all()
    per: dict[tuple[str, str], dict[str, int]] = defaultdict(lambda: {"chunks": 0, "chars": 0})
    uniq: dict[str, int] = {}
    for p, v, cid, ln in rows:
        d = per[(p, v)]
        d["chunks"] += 1
        d["chars"] += ln or 0
        uniq[cid] = ln or 0
    done = s.scalar(select(func.count()).select_from(ChunkRun).where(ChunkRun.workspace_id == ws)) or 0
    overhead = st.est_prompt_overhead_tokens            # ontology + instructions sent with every chunk
    u_chunks, u_chars = len(uniq), sum(uniq.values())
    in_tok = u_chars / 4 + u_chunks * overhead
    out_tok = u_chunks * 350
    hours = (in_tok + out_tok * st.est_output_cost_factor) / tps / 3600 / max(workers, 1)
    return {
        "by_scope": [{"product": p, "version": v, **d} for (p, v), d in sorted(per.items())],
        "total_rows": len(rows), "raw_chars": sum(d["chars"] for d in per.values()),
        "unique_chunks": u_chunks, "unique_chars": u_chars,
        "dedup_saving": round(1 - u_chars / max(sum(d["chars"] for d in per.values()), 1), 3),
        "already_extracted": done, "est_input_tokens": int(in_tok), "est_output_tokens": int(out_tok),
        "est_hours": round(hours, 1), "assumed_tokens_per_s": tps, "workers": workers,
    }
