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
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .config import get_settings
from .db import Chunk, Document, Job, audit, now, session_scope
from .graph import get_graph_store
from .llm import get_llm
from .ontology.service import get_active
from .pipeline import extract as ex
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
    ws, doc_id = job.workspace_id, job.params["document_id"]
    llm, store = get_llm(), get_graph_store()
    with session_scope() as s:
        doc = s.get(Document, doc_id)
        if doc is None:
            raise ValueError(f"document {doc_id} not found")
        doc.status = "processing"
        chunk_ids = s.scalars(select(Chunk.id).where(Chunk.document_id == doc_id).order_by(Chunk.seq)).all()
    totals = {"chunks": len(chunk_ids), "candidates": 0, "auto_approved": 0, "failed_chunks": 0}
    for i, cid in enumerate(chunk_ids):
        try:
            with session_scope() as s:
                version, onto = get_active(s, ws)
                if not onto.classes:
                    raise ValueError("workspace has no ontology; load a seed or propose one first")
                chunk = s.get(Chunk, cid)
                result = ex.extract_chunk(llm, onto, chunk.text, ws)
                cands = ex.candidates_from_extraction(
                    s, onto, version, ws, chunk, result, settings.resolution_similarity)
                totals["candidates"] += len(cands)
                totals["auto_approved"] += auto_approve(
                    s, store, onto, ws, cands, settings.auto_approve_threshold, llm)
        except ValueError as e:
            if "no ontology" in str(e):
                raise
            log.exception("chunk %s failed", cid)
            totals["failed_chunks"] += 1
        except Exception:
            log.exception("chunk %s failed", cid)
            totals["failed_chunks"] += 1
        _progress(job.id, (i + 1) / max(len(chunk_ids), 1))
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


HANDLERS = {"extract_document": run_extract_document, "propose_schema": run_propose_schema}


def run_job(job_id: str) -> None:
    with session_scope() as s:
        job = s.get(Job, job_id)
        s.expunge(job)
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
    """Recover jobs left 'running' by a crashed worker."""
    import datetime as dt

    cutoff = now() - dt.timedelta(seconds=timeout_s)
    with session_scope() as s:
        res = s.execute(update(Job).where(Job.status == "running", Job.updated_at < cutoff)
                        .values(status="queued", worker=""))
        return res.rowcount or 0


def worker_loop(stop: threading.Event | None = None, poll_s: float | None = None) -> None:
    poll_s = poll_s or get_settings().worker_poll_s
    stop = stop or threading.Event()
    log.info("worker %s started", WORKER_ID)
    last_sweep = 0.0
    while not stop.is_set():
        _beat()
        if time.monotonic() - last_sweep > 60:
            requeue_stale()
            last_sweep = time.monotonic()
        jid = claim_next()
        if jid:
            run_job(jid)
        else:
            stop.wait(poll_s)


def drain(max_jobs: int = 100) -> int:
    """Run queued jobs synchronously until the queue is empty (tests / CLI)."""
    n = 0
    while n < max_jobs and (jid := claim_next()):
        run_job(jid)
        n += 1
    return n
