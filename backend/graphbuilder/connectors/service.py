"""Running connectors: incremental sync (new / changed / unchanged / gone), scheduling, test runs and the push API.

Every new or changed item goes through `pipeline.documents.ingest_bytes`, the same path as an uploaded file, so
parsing, PII redaction, chunking, de-duplication and extraction behave exactly like uploads.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import time
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .. import jobs
from ..db import Job, audit, now, session_scope
from ..pipeline.documents import IngestError, ingest_bytes
from .base import KINDS, ConnectorError, Item, get_kind, item_limit, slug
from .models import Connector, ConnItem

log = logging.getLogger(__name__)
JOB_KIND = "connector_sync"
PUSH_KIND = "push"
SCHEDULER = "system:connectors"
COMMIT_EVERY = 20
MAX_ERRORS = 20
MAX_PUSH_ITEMS = 500


def aware(t: dt.datetime | None) -> dt.datetime | None:
    """SQLite hands back naive datetimes; treat them as UTC."""
    return t if t is None or t.tzinfo else t.replace(tzinfo=dt.UTC)


def item_key(external_id: str) -> str:
    """Stable key that fits the column (long addresses keep a readable start plus a hash)."""
    external_id = external_id.strip()
    if len(external_id) <= 400:
        return external_id
    return external_id[:335] + "#" + hashlib.sha256(external_id.encode()).hexdigest()


def describe(e: Exception) -> tuple[str, str]:
    """(message, hint) in plain language for anything a connector can raise."""
    if isinstance(e, ConnectorError):
        return str(e), e.hint
    if isinstance(e, httpx.HTTPError):
        return f"network problem: {type(e).__name__}", "Check the address and try again."
    log.warning("connector raised %s: %s", type(e).__name__, e, exc_info=True)
    return (f"the source sent something unexpected ({type(e).__name__}: {str(e)[:200]})",
            "Check the connector's settings; if they are right, report this message.")


def _doc_name(c: Connector, item: Item) -> str:
    name = (item.filename or slug(item.title or item.external_id) + ".txt").lstrip("/")
    return f"{c.name}/{name}"[-500:]


def _store(s: Session, c: Connector, row: ConnItem | None, item: Item, key: str, sha: str,
           document_id: str | None) -> ConnItem:
    if row is None:
        row = ConnItem(connector_id=c.id, external_id=key)
        s.add(row)
    row.content_sha, row.version, row.status, row.synced_at = sha, (item.version or "")[:200], "active", now()
    row.title, row.url, row.updated_at = item.title or "", item.url or "", item.updated_at
    if document_id:
        row.document_id = document_id
    return row


def run_connector(s: Session, connector_id: str, actor: str, client: httpx.Client | None = None) -> dict[str, Any]:
    """Sync one connector now. Never raises for source problems: they are recorded on the connector and returned
    in the stats (`error`, `hint`). Work is committed every few items, so a crash loses little."""
    c = s.get(Connector, connector_id)
    if c is None:
        raise KeyError(f"connector {connector_id} not found")
    ws, t0 = c.workspace_id, time.monotonic()
    stats: dict[str, Any] = {"listed": 0, "new": 0, "changed": 0, "unchanged": 0, "gone": 0, "failed": 0,
                             "duplicates": 0, "truncated": False, "errors": [], "error": "", "hint": ""}
    superseded: list[dict[str, str]] = []
    rows = {r.external_id: r for r in s.scalars(select(ConnItem).where(ConnItem.connector_id == c.id))}
    seen: set[str] = set()
    extract = bool(c.config.get("extract", True))
    since = aware(c.last_run_at) if c.last_status in ("ok", "partial") else None

    def fail(item_id: str, msg: str) -> None:
        stats["failed"] += 1
        if len(stats["errors"]) < MAX_ERRORS:
            stats["errors"].append(f"{item_id[:120]}: {msg}"[:500])

    try:
        if c.kind == PUSH_KIND:
            raise ConnectorError("this source receives data through the push API and cannot be run",
                                 "Send observations to POST /api/workspaces/{ws}/observations instead.")
        limit = item_limit(c.config)
        it = iter(get_kind(c.kind).list_items({**c.config, "_probe": True}, since, client))
        while True:
            try:
                item = next(it)
            except StopIteration:
                break
            key = item_key(item.external_id)
            if not key or key in seen:
                continue
            seen.add(key)
            stats["listed"] += 1
            row = rows.get(key)
            if row and row.status == "active" and row.document_id and item.version and row.version == item.version[:200]:
                stats["unchanged"] += 1                      # the source's own marker says nothing changed
            else:
                try:
                    data = item.content()
                except Exception as e:  # one unreadable item must not stop the run
                    fail(key, describe(e)[0])
                    data = None
                if data is not None:
                    sha = hashlib.sha256(data).hexdigest()
                    if row and row.document_id and row.content_sha == sha:
                        stats["unchanged"] += 1
                        _store(s, c, row, item, key, sha, None)
                    else:
                        try:
                            res = ingest_bytes(s, ws, _doc_name(c, item), data, actor, extract=extract)
                        except IngestError as e:
                            fail(key, str(e))
                        else:
                            if row and row.document_id:
                                stats["changed"] += 1
                                if row.document_id != res["document_id"] and len(superseded) < 50:
                                    superseded.append({"external_id": key[:200], "old": row.document_id,
                                                       "new": res["document_id"]})
                            else:
                                stats["new"] += 1
                            stats["duplicates"] += int(bool(res.get("duplicate")))
                            rows[key] = _store(s, c, row, item, key, sha, res["document_id"])
            if stats["listed"] % COMMIT_EVERY == 0:
                s.commit()
            if stats["listed"] >= limit:
                stats["truncated"] = next(it, None) is not None
                break
    except SQLAlchemyError:
        raise
    except Exception as e:  # listing failed: keep what was done, mark nothing gone
        stats["error"], stats["hint"] = describe(e)

    gone_ids: list[str] = []
    if not stats["error"] and not stats["truncated"]:
        for key, row in rows.items():                        # a complete listing: what we did not see is gone
            if key not in seen and row.status == "active":
                row.status, row.synced_at = "gone", now()
                stats["gone"] += 1
                if len(gone_ids) < 50:
                    gone_ids.append(row.document_id or key[:200])
    stats["seconds"] = round(time.monotonic() - t0, 2)
    c = s.get(Connector, connector_id)
    c.last_run_at = now()
    c.last_status = "failed" if stats["error"] else ("partial" if stats["failed"] or stats["truncated"] else "ok")
    c.last_error = (stats["error"] + (f" — {stats['hint']}" if stats["hint"] else ""))[:2000]
    c.last_stats = stats
    audit(s, ws, actor, "connector.run", "connector", c.id, kind=c.kind, status=c.last_status,
          **{k: stats[k] for k in ("listed", "new", "changed", "unchanged", "gone", "failed")},
          error=stats["error"][:500], gone_documents=gone_ids, superseded=superseded)
    s.flush()
    return stats


# ── jobs and scheduling ──────────────────────────────────────────────────────────────────────────────────────
def run_job(job: Job) -> dict[str, Any]:
    with session_scope() as s:
        stats = run_connector(s, job.params["connector_id"], job.created_by or SCHEDULER)
    if stats["error"]:                       # recorded on the connector already; fail the job without a retry
        raise ConnectorError(stats["error"] + (f" — {stats['hint']}" if stats["hint"] else ""))
    return stats


jobs.HANDLERS[JOB_KIND] = run_job


def active_jobs(s: Session) -> dict[str, Job]:
    """connector id -> its queued or running sync job."""
    q = select(Job).where(Job.kind == JOB_KIND, Job.status.in_(["queued", "running"])).order_by(Job.created_at.desc())
    return {j.params.get("connector_id", ""): j for j in s.scalars(q)}


def enqueue_run(s: Session, c: Connector, actor: str) -> tuple[Job, bool]:
    """Queue a sync; a job that is already queued or running is reused. Returns (job, reused)."""
    existing = active_jobs(s).get(c.id)
    if existing:
        return existing, True
    return jobs.enqueue(s, c.workspace_id, JOB_KIND, {"connector_id": c.id, "name": c.name}, actor), False


def enqueue_due(s: Session) -> int:
    """Queue every enabled connector whose schedule is due and that has no queued / running job.
    Meant to be called about once a minute by the worker."""
    busy, t, n = active_jobs(s), now(), 0
    q = select(Connector).where(Connector.enabled.is_(True), Connector.schedule_minutes > 0,
                                Connector.kind != PUSH_KIND)
    for c in s.scalars(q):
        last = aware(c.last_run_at)
        if c.id in busy or (last and last + dt.timedelta(minutes=c.schedule_minutes) > t):
            continue
        jobs.enqueue(s, c.workspace_id, JOB_KIND, {"connector_id": c.id, "name": c.name, "scheduled": True}, SCHEDULER)
        n += 1
    return n


# ── test run ─────────────────────────────────────────────────────────────────────────────────────────────────
def test_connector(kind: str, config: dict[str, Any], client: httpx.Client | None = None, n: int = 3) -> dict[str, Any]:
    """List (and download) the first few items without ingesting anything."""
    out: dict[str, Any] = {"ok": False, "items": [], "error": "", "hint": ""}
    try:
        for item in get_kind(kind).list_items({**config, "limit": n}, None, client):
            entry: dict[str, Any] = {"external_id": item.external_id, "title": item.title, "url": item.url,
                                     "filename": item.filename, "updated_at": item.updated_at}
            try:
                entry["bytes"] = len(item.content())
            except Exception as e:
                entry["error"] = describe(e)[0]
            out["items"].append(entry)
            if len(out["items"]) >= n:
                break
    except Exception as e:
        out["error"], out["hint"] = describe(e)
        return out
    bad = [i for i in out["items"] if i.get("error")]
    if not out["items"]:
        out["hint"] = "The connection works but nothing matched: check the patterns, query or folder."
    elif len(bad) == len(out["items"]):
        out["error"], out["hint"] = bad[0]["error"], "Items are listed but cannot be downloaded."
        return out
    out["ok"] = True
    return out


test_connector.__test__ = False  # not a pytest test


# ── push API ─────────────────────────────────────────────────────────────────────────────────────────────────
def push_source(s: Session, ws: str, source: str, actor: str) -> Connector:
    """The connector row that stands for one pushing system (created on first use)."""
    c = s.scalars(select(Connector).where(Connector.workspace_id == ws, Connector.kind == PUSH_KIND,
                                          Connector.name == source)).first()
    if c is None:
        c = Connector(workspace_id=ws, kind=PUSH_KIND, name=source, config={}, created_by=actor)
        s.add(c)
        s.flush()
        audit(s, ws, actor, "connector.create", "connector", c.id, kind=PUSH_KIND, name=source)
    return c


def push_observations(s: Session, ws: str, observations: list[dict[str, Any]], actor: str,
                      extract: bool = True) -> dict[str, Any]:
    """Upsert one document per observation, keyed by (source, external_id). Unchanged content is a no-op."""
    out: dict[str, Any] = {"created": 0, "updated": 0, "unchanged": 0, "failed": 0, "results": []}
    sources: dict[str, Connector] = {}
    touched: dict[str, dict[str, int]] = {}
    for o in observations:
        source, text = o["source"].strip(), o["text"]
        title, url, meta = (o.get("title") or "").strip(), (o.get("url") or "").strip(), o.get("metadata") or {}
        observed = o.get("observed_at")
        # identity of the content: everything except the observation time, so a re-sent reading is a no-op
        sha = hashlib.sha256(json.dumps([title, text, url, meta], sort_keys=True, default=str).encode()).hexdigest()
        ext = item_key(o.get("external_id") or sha[:32])
        res: dict[str, Any] = {"source": source, "external_id": ext, "status": "unchanged", "document_id": None}
        c = sources.get(source) or sources.setdefault(source, push_source(s, ws, source, actor))
        row = s.scalars(select(ConnItem).where(ConnItem.connector_id == c.id, ConnItem.external_id == ext)).first()
        if row and row.document_id and row.content_sha == sha:
            row.status, row.synced_at = "active", now()
            res["document_id"] = row.document_id
        else:
            when = observed.isoformat() if isinstance(observed, dt.datetime) else str(observed or "")
            head = [f"# {title or ext}", "", f"Source: {source}", f"Id: {ext}"]
            head += [f"Observed: {when}"] if when else []
            head += [f"Link: {url}"] if url else []
            head += [f"{k}: {v if isinstance(v, (str, int, float, bool)) else json.dumps(v, default=str)}"
                     for k, v in meta.items()]
            body = "\n".join(head) + f"\n\n{text}\n"
            try:
                if not text.strip():
                    raise IngestError("the observation has no text", 422)
                ing = ingest_bytes(s, ws, f"{source}/{slug(title or ext, 'observation')}.md"[-500:], body.encode(),
                                   actor, content_type="text/markdown", extract=extract)
            except IngestError as e:
                res["status"], res["error"] = "failed", str(e)
            else:
                res["status"] = "updated" if row and row.document_id else "created"
                res["document_id"] = ing["document_id"]
                item = Item(external_id=ext, title=title or ext, url=url,
                            updated_at=observed if isinstance(observed, dt.datetime) else None)
                _store(s, c, row, item, ext, sha, ing["document_id"])
                s.flush()
        out[res["status"]] += 1
        t = touched.setdefault(c.id, {"created": 0, "updated": 0, "unchanged": 0, "failed": 0})
        t[res["status"]] += 1
        out["results"].append(res)
    for c in sources.values():
        t = touched[c.id]
        c.last_run_at, c.last_stats = now(), t
        c.last_status = "partial" if t["failed"] else "ok"
        c.last_error = ""
        if t["created"] or t["updated"] or t["failed"]:
            audit(s, ws, actor, "observation.push", "connector", c.id, source=c.name, **t)
    return out


def kinds_schema() -> list[dict[str, Any]]:
    return [{"kind": k.kind, "label": k.label, "description": k.description,
             "fields": [f.schema() for f in k.all_fields()]} for k in KINDS.values()]
