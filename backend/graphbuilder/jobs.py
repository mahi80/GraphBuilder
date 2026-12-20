"""Durable job queue on the relational DB + worker loop.

Jobs are claimed with an atomic conditional UPDATE, so several worker processes (or ECS tasks) can run
safely against the same PostgreSQL database. Run standalone with `python -m graphbuilder.worker`.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .config import get_settings
from .db import Chunk, ChunkRun, Document, Job, audit, get_flag, now, session_scope
from .graph import get_graph_store
from .llm import get_llm
from .ontology.service import get_active, save_version
from .pipeline import extract as ex
from .pipeline.documents import ingest_tree
from .pipeline.induce import induce_ontology
from .pipeline.reconcile import ReconcileOptions, apply_selection, load_glossary
from .pipeline.review import auto_approve

log = logging.getLogger(__name__)
WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"
MAX_ATTEMPTS = 3


def enqueue(s: Session, ws: str, kind: str, params: dict[str, Any], actor: str) -> Job:
    job = Job(workspace_id=ws, kind=kind, params=params, created_by=actor)
    s.add(job)
    s.flush()
    return job


def claim_next(worker: str = WORKER_ID) -> str | None:
    with session_scope() as s:
        ids = s.scalars(select(Job.id).where(Job.status == "queued").order_by(Job.created_at).limit(5)).all()
        for jid in ids:
            res = s.execute(
                update(Job).where(Job.id == jid, Job.status == "queued")
                .values(status="running", worker=worker, attempts=Job.attempts + 1, updated_at=now())
            )
            if res.rowcount == 1:
                return jid
    return None


def _beat() -> None:
    """Liveness signal for container healthchecks (written between jobs and after every chunk)."""
    try:
        with open(os.environ.get("GB_WORKER_HEARTBEAT", "/tmp/graphbuilder-worker.heartbeat"), "w") as fh:
            fh.write(str(time.time()))
    except OSError:
        pass


def _progress(job_id: str, p: float) -> None:
    _beat()
    with session_scope() as s:
        s.execute(update(Job).where(Job.id == job_id).values(progress=round(p, 3), updated_at=now()))


def run_extract_document(job: Job) -> dict[str, Any]:
    settings = get_settings()
    threshold = job.params.get("auto_approve_threshold", settings.auto_approve_threshold)
    with session_scope() as s:
        if get_flag(s, job.workspace_id, "auto_approve_paused"):   # set by people or the build monitor
            threshold = None
    ws, doc_id = job.workspace_id, job.params["document_id"]
    llm, store = get_llm(), get_graph_store()
    with session_scope() as s:
        doc = s.get(Document, doc_id)
        if doc is None:
            raise ValueError(f"document {doc_id} not found")
        doc.status = "processing"
        chunk_ids = s.scalars(select(Chunk.id).where(Chunk.document_id == doc_id).order_by(Chunk.seq)).all()
        if job.params.get("chunk_ids"):          # incremental: only these chunks (e.g. new ones from a RAG sync)
            wanted = set(job.params["chunk_ids"])
            chunk_ids = [c for c in chunk_ids if c in wanted]
        if job.params.get("skip_done"):          # resume: skip chunks already extracted
            done = set(s.scalars(select(ChunkRun.chunk_id).where(ChunkRun.chunk_id.in_(chunk_ids))))
            chunk_ids = [c for c in chunk_ids if c not in done]
    totals = {"chunks": len(chunk_ids), "candidates": 0, "auto_approved": 0, "failed_chunks": 0}
    with session_scope() as s:
        version, onto = get_active(s, ws)
    if not onto.classes:
        raise ValueError("workspace has no ontology; load a seed or propose one first")

    def call_llm(cid: str):
        """LLM step only (runs in parallel); results are written to the DB one at a time below."""
        with session_scope() as s:
            text = s.get(Chunk, cid).text
        return ex.extract_chunk(llm, onto, text, ws)

    def store_result(cid: str, result) -> None:
        with session_scope() as s:
            chunk = s.get(Chunk, cid)
            cands = ex.candidates_from_extraction(s, onto, version, ws, chunk, result, settings.resolution_similarity)
            totals["candidates"] += len(cands)
            totals["auto_approved"] += auto_approve(s, store, onto, ws, cands, threshold, llm)
            if s.get(ChunkRun, cid) is None:
                s.add(ChunkRun(chunk_id=cid, workspace_id=ws, ontology_version=version))

    workers = max(1, min(settings.extract_concurrency, len(chunk_ids) or 1))
    done_n = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        window = workers * 4                       # bounded in-flight work, so memory stays flat on huge documents
        for start in range(0, len(chunk_ids), window):
            part = chunk_ids[start:start + window]
            futures = {pool.submit(call_llm, cid): cid for cid in part}
            for fut in as_completed(futures):
                cid = futures[fut]
                try:
                    store_result(cid, fut.result())
                except Exception:
                    log.exception("chunk %s failed", cid)
                    totals["failed_chunks"] += 1
                done_n += 1
                _progress(job.id, done_n / max(len(chunk_ids), 1))
    with session_scope() as s:
        doc = s.get(Document, doc_id)
        doc.status = "done" if totals["failed_chunks"] < max(len(chunk_ids), 1) else "failed"
        if doc.status == "failed":
            doc.error = "all chunks failed extraction; see worker logs"
        audit(s, ws, job.created_by or "system", "document.extracted", "document", doc_id, **totals)
    return totals


def run_propose_schema(job: Job) -> dict[str, Any]:
    ws = job.workspace_id
    with session_scope() as s:
        _, onto = get_active(s, ws)
        q = select(Chunk.text).where(Chunk.workspace_id == ws)
        if job.params.get("document_ids"):
            q = q.where(Chunk.document_id.in_(job.params["document_ids"]))
        samples = s.scalars(q.order_by(Chunk.seq).limit(8)).all()
    if not samples:
        raise ValueError("no document text available to learn a schema from")
    proposal, warnings = ex.propose_schema(get_llm(), onto, list(samples), ws)
    return {"proposal": proposal.model_dump(), "warnings": warnings}


def inbox_path(sub: str = "") -> Path:
    """Resolve a sub-folder of the inbox, refusing anything outside it (path traversal)."""
    root = Path(get_settings().inbox_dir).resolve()
    target = (root / (sub or "")).resolve()
    if target != root and root not in target.parents:
        raise ValueError("path must be inside the inbox folder")
    if not target.is_dir():
        raise ValueError(f"inbox folder not found: {target}")
    return target


def ingest_folder(ws: str, folder: Path, actor: str, *, recursive: bool = True, extract: bool = False,
                  auto_approve_threshold: float | None = None, job_id: str | None = None) -> dict[str, Any]:
    """Ingest PDFs/HTML/text and DITA (each top-level ditamap becomes one document)."""
    def progress(i: int, n: int) -> None:
        if job_id and (i % 10 == 0 or i == n):
            _progress(job_id, i / max(n, 1))

    return ingest_tree(session_scope, ws, folder, actor, recursive=recursive, extract=extract,
                       auto_approve_threshold=auto_approve_threshold, progress=progress)


def run_ingest_folder(job: Job) -> dict[str, Any]:
    p = job.params
    return ingest_folder(job.workspace_id, inbox_path(p.get("path", "")), job.created_by or "system",
                         recursive=p.get("recursive", True), extract=p.get("extract", True),
                         auto_approve_threshold=p.get("auto_approve_threshold"), job_id=job.id)


def induce_options(ws: str, p: dict[str, Any]) -> ReconcileOptions:
    """Reconciliation options of an induce/autobuild job: the workspace glossary file (GB_INDUCE_GLOSSARY_FILE)
    with the request's `glossary` on top."""
    glossary: dict[str, str] = {}
    path = get_settings().induce_glossary_file
    if path and p.get("reconcile", True):
        try:
            glossary = load_glossary(path, ws)
        except (OSError, ValueError) as e:
            log.warning("induce glossary %s not loaded: %s", path, e)
    glossary.update(p.get("glossary") or {})
    return ReconcileOptions(enabled=p.get("reconcile", True), similarity_threshold=p.get("similarity_threshold"),
                            glossary=glossary, adjudicate=p.get("adjudicate", 0) or 0)


def run_induce_ontology(job: Job, apply: bool | None = None) -> dict[str, Any]:
    ws, p = job.workspace_id, job.params
    with session_scope() as s:
        _, onto = get_active(s, ws)
        res = induce_ontology(
            s, get_llm(), onto, ws, rounds=p.get("rounds", 8), chunks_per_round=p.get("chunks_per_round", 6),
            min_support=p.get("min_support", 2), document_ids=p.get("document_ids") or None, seed=p.get("seed"),
            questions=p.get("questions") or None, reconcile=induce_options(ws, p),
        )
    out: dict[str, Any] = {
        "proposal": res.proposal.model_dump(), "warnings": res.warnings, "support": res.support,
        "rejected_low_support": res.rejected_low_support, "merged": res.merged, "rounds": res.rounds,
        "sampled_documents": res.sampled_documents, "questions_used": res.questions_used,
        "question_chunks": res.question_chunks, "families": res.families, "source_support": res.source_support,
        "reconciliation": res.reconciliation,
    }
    aliases_only = [f for f in res.families if f.get("matches_existing") and f.get("kept")]
    if (p.get("auto_apply") if apply is None else apply) and (res.proposal.classes or res.proposal.relations
                                                              or aliases_only):
        with session_scope() as s:
            _, cur = get_active(s, ws)
            have_c, have_r = {c.name for c in cur.classes}, {r.name for r in cur.relations}
            merged = apply_selection(
                cur, out, [c.name for c in res.proposal.classes if c.name not in have_c],
                [r.name for r in res.proposal.relations if r.name not in have_r],
                [{"id": f["id"], "action": "merge"} for f in aliases_only])
            note = f"auto-induced: +{len(res.proposal.classes)} classes, +{len(res.proposal.relations)} relations"
            if aliases_only:
                note += f", aliases for {len(aliases_only)} existing terms"
            out["applied_version"] = save_version(s, ws, merged, job.created_by or "system", note)
    return out


def enqueue_pending_extractions(ws: str, actor: str, auto_approve_threshold: float | None = None) -> int:
    """Queue extraction for every document that was ingested but not yet extracted."""
    with session_scope() as s:
        docs = s.scalars(select(Document).where(Document.workspace_id == ws, Document.status == "ingested")).all()
        for d in docs:
            params: dict[str, Any] = {"document_id": d.id}
            if auto_approve_threshold is not None:
                params["auto_approve_threshold"] = auto_approve_threshold
            enqueue(s, ws, "extract_document", params, actor)
            d.status = "queued"
        return len(docs)


def run_autobuild(job: Job) -> dict[str, Any]:
    """Folder -> ontology -> graph, unattended: ingest, induce + apply schema, queue extraction of everything."""
    ws, p, actor = job.workspace_id, job.params, job.created_by or "system"
    out: dict[str, Any] = {}
    if p.get("path") is not None:
        out["ingest"] = ingest_folder(ws, inbox_path(p["path"]), actor, recursive=p.get("recursive", True),
                                      extract=False)
    _progress(job.id, 0.3)
    if p.get("induce", True):
        out["induce"] = run_induce_ontology(job, apply=p.get("auto_apply_ontology", True))
    _progress(job.id, 0.8)
    out["extraction_jobs"] = enqueue_pending_extractions(ws, actor, p.get("auto_approve_threshold"))
    with session_scope() as s:
        audit(s, ws, actor, "autobuild", "workspace", ws, extraction_jobs=out["extraction_jobs"],
              ontology_version=out.get("induce", {}).get("applied_version"))
    return out


def run_rebuild_graph(job: Job) -> dict[str, Any]:
    from .pipeline.review import rebuild_graph

    with session_scope() as s:
        _, onto = get_active(s, job.workspace_id)
        res = rebuild_graph(s, get_graph_store(), onto, job.workspace_id, clear=job.params.get("clear", False),
                            llm=get_llm())
        audit(s, job.workspace_id, job.created_by or "system", "graph.rebuild", "workspace", job.workspace_id, **res)
    return res


def run_materialize_mapping(job: Job) -> dict[str, Any]:
    """Load database rows into the graph through a mapping project (same semantics as the R2RML export)."""
    from .db import MappingProject
    from .pipeline.review import _index_entity
    from .structured.mapping import Mapping
    from .structured.r2rml import materialize
    from .structured.service import resolve_connection, touch

    ws = job.workspace_id
    with session_scope() as s:
        p = s.get(MappingProject, job.params["project_id"])
        if p is None or p.workspace_id != ws:
            raise KeyError("mapping project not found")
        m, url = Mapping(**p.mapping), resolve_connection(p.connection)
        _, onto = get_active(s, ws)
    missing = {t.class_name for t in m.tables if t.include} - {c.name for c in onto.classes}
    if missing:
        raise ValueError(f"apply the mapping's ontology changes first (missing classes: {sorted(missing)[:5]})")
    store = get_graph_store()
    nodes: list = []
    res = materialize(m, onto, url, store, ws, limit_per_table=job.params.get("limit_per_table"),
                      on_node=nodes.append)
    # make DB-sourced entities findable by search / Ask and resolvable from document extraction
    for i in range(0, len(nodes), 1000):
        with session_scope() as s:
            for n in nodes[i:i + 1000]:
                _index_entity(s, ws, n, None)
    with session_scope() as s:
        p = s.get(MappingProject, job.params["project_id"])
        p.last_run = {k: v for k, v in res.items()} | {"job_id": job.id, "at": now().isoformat()}
        touch(p)
        audit(s, ws, job.created_by or "system", "structured.materialize", "mapping", p.id,
              nodes=res["nodes"], edges=res["edges"], errors=len(res["errors"]))
    return res


def run_rag_sync(job: Job) -> dict[str, Any]:
    """Import one index (or all) from the RAG sources file; optionally queue extraction for new chunks."""
    from .rag.service import sources, sync_all, sync_one

    cfg = sources()
    kw = {"extract": job.params.get("extract", False), "limit": job.params.get("limit"),
          "auto_approve_threshold": job.params.get("auto_approve_threshold")}
    if job.params.get("source"):
        return sync_one(cfg, job.params["source"], job.created_by or "system",
                        progress=lambda live: _live(job.id, live), **kw)
    from .rag.service import SyncFailed

    results = sync_all(cfg, job.created_by or "system", progress=lambda live: _live(job.id, live), **kw)
    if any(r.get("error") for r in results):
        raise SyncFailed(results)
    return {"results": results}


def _live(job_id: str, live: dict[str, Any]) -> None:
    """Running counters for a long job (shown by the UI while it polls); the final result replaces them."""
    _beat()
    total = live.get("total") or 0
    vals: dict[str, Any] = {"result": {"live": True, **live}, "updated_at": now()}
    if total:
        vals["progress"] = round(min(live.get("seen", 0) / total, 0.999), 3)
    with session_scope() as s:
        s.execute(update(Job).where(Job.id == job_id).values(**vals))


def run_push_entities(job: Job) -> dict[str, Any]:
    from .rag.entity_index import ensure_index, push_entities

    st = get_settings()
    ensure_index(st.entity_embedding_dims if st.embedding_model else 0)
    with session_scope() as s:
        n = push_entities(s, job.workspace_id)
        audit(s, job.workspace_id, job.created_by or "system", "rag.index_entities", "workspace", job.workspace_id, n=n)
    return {"entities": n}


HANDLERS = {
    "rebuild_graph": run_rebuild_graph, "rag_sync": run_rag_sync, "push_entities": run_push_entities,
    "materialize_mapping": run_materialize_mapping,
    "extract_document": run_extract_document, "propose_schema": run_propose_schema,
    "ingest_folder": run_ingest_folder, "induce_ontology": run_induce_ontology, "autobuild": run_autobuild,
}


def _heartbeat(job_id: str, stop: threading.Event, every_s: float = 60) -> None:
    """Keep `updated_at` fresh while a handler runs, so requeue_stale only recovers jobs whose worker died
    (handlers such as rebuild_graph write no progress for long stretches)."""
    while not stop.wait(every_s):
        try:
            with session_scope() as s:
                s.execute(update(Job).where(Job.id == job_id, Job.status == "running").values(updated_at=now()))
        except Exception:  # a missed beat is harmless; the next one retries
            log.debug("heartbeat for job %s failed", job_id, exc_info=True)


def run_job(job_id: str) -> None:
    with session_scope() as s:
        job = s.get(Job, job_id)
        s.expunge(job)
    stop = threading.Event()
    threading.Thread(target=_heartbeat, args=(job_id, stop), daemon=True, name=f"beat-{job_id[:8]}").start()
    try:
        _run_job(job, job_id)
    finally:
        stop.set()


def _run_job(job: Job, job_id: str) -> None:
    try:
        result = HANDLERS[job.kind](job)
        with session_scope() as s:
            s.execute(update(Job).where(Job.id == job_id).values(
                status="done", result=result, progress=1.0, error="", updated_at=now()))
    except Exception as e:
        log.exception("job %s failed", job_id)
        retry = job.attempts < MAX_ATTEMPTS and not isinstance(e, (ValueError, KeyError))
        with session_scope() as s:
            s.execute(update(Job).where(Job.id == job_id).values(
                status="queued" if retry else "failed",
                error=f"{e}\n{traceback.format_exc(limit=3)}"[:4000], updated_at=now()))
            if not retry and job.kind == "extract_document":
                doc = s.get(Document, job.params.get("document_id"))
                if doc:
                    doc.status, doc.error = "failed", str(e)[:1000]


def requeue_stale(timeout_s: int = 1800) -> int:
    """Recover jobs left 'running' by a crashed worker (no heartbeat for timeout_s). A job that already used all
    its attempts is failed instead, so a job that keeps killing its worker (e.g. out of memory) can't loop forever."""
    import datetime as dt

    cutoff = now() - dt.timedelta(seconds=timeout_s)
    with session_scope() as s:
        stale = Job.status == "running", Job.updated_at < cutoff
        s.execute(update(Job).where(*stale, Job.attempts >= MAX_ATTEMPTS).values(
            status="failed", worker="", error=f"worker lost {MAX_ATTEMPTS} times (crash or out of memory)",
            updated_at=now()))
        res = s.execute(update(Job).where(*stale, Job.attempts < MAX_ATTEMPTS).values(status="queued", worker=""))
        return res.rowcount or 0


def worker_loop(stop: threading.Event | None = None, poll_s: float | None = None) -> None:
    poll_s = poll_s or get_settings().worker_poll_s
    stop = stop or threading.Event()
    log.info("worker %s started", WORKER_ID)
    last_sweep = 0.0
    last_monitor = 0.0
    settings = get_settings()
    while not stop.is_set():
        try:
            last_sweep, last_monitor = _worker_tick(stop, poll_s, last_sweep, last_monitor, settings)
        except Exception:      # a database blip must not kill the worker (or silently end the inline thread)
            log.exception("worker loop error; retrying in %ss", poll_s * 5)
            stop.wait(poll_s * 5)


def _worker_tick(stop: threading.Event, poll_s: float, last_sweep: float, last_monitor: float,
                 settings) -> tuple[float, float]:
    _beat()
    if time.monotonic() - last_sweep > 60:
        requeue_stale()
        last_sweep = time.monotonic()
        try:                               # scheduled connectors (web, RSS, GitHub, Jira, Notion, WebDAV, S3)
            from .connectors.service import enqueue_due

            with session_scope() as s:
                enqueue_due(s)
        except ImportError:
            pass
        except Exception:                  # scheduling must never stop the worker
            log.exception("connector scheduling failed")
    if settings.monitor_enabled and time.monotonic() - last_monitor > settings.monitor_interval_s:
        last_monitor = time.monotonic()
        try:
            from .monitor import run_all

            run_all()
        except Exception:  # the monitor must never stop the worker
            log.exception("build monitor cycle failed")
    jid = claim_next()
    if jid:
        run_job(jid)
    else:
        stop.wait(poll_s)
    return last_sweep, last_monitor


def drain(max_jobs: int = 100) -> int:
    """Run queued jobs synchronously until the queue is empty (tests / CLI)."""
    n = 0
    while n < max_jobs and (jid := claim_next()):
        run_job(jid)
        n += 1
    return n
