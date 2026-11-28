"""Connectors API: configure sources, test and run them, browse their items, and the push (observations) API."""

from __future__ import annotations

import datetime as dt
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..api import workspace
from ..auth import Principal, require
from ..db import audit, get_session
from . import service
from .base import ConfigError, validate_config
from .models import Connector, ConnItem

router = APIRouter(prefix="/api", tags=["connectors"])
MAX_SCHEDULE_MINUTES = 60 * 24 * 31


class ConnectorIn(BaseModel):
    kind: str
    name: str = Field(min_length=1, max_length=200)
    config: dict[str, Any] = Field(default_factory=dict)
    schedule_minutes: int = Field(default=0, ge=0, le=MAX_SCHEDULE_MINUTES)
    enabled: bool = True


class ConnectorUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    config: dict[str, Any] | None = None
    schedule_minutes: int | None = Field(default=None, ge=0, le=MAX_SCHEDULE_MINUTES)
    enabled: bool | None = None


class Observation(BaseModel):
    source: str = Field(min_length=1, max_length=200)
    external_id: str = Field(default="", max_length=2000)
    title: str = Field(default="", max_length=500)
    text: str = Field(min_length=1)
    url: str = Field(default="", max_length=2000)
    observed_at: dt.datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


def _out(c: Connector, job: Any = None, items: int | None = None) -> dict[str, Any]:
    out = {"id": c.id, "workspace_id": c.workspace_id, "kind": c.kind, "name": c.name, "config": c.config,
           "schedule_minutes": c.schedule_minutes, "enabled": c.enabled, "last_run_at": service.aware(c.last_run_at),
           "last_status": c.last_status, "last_error": c.last_error, "last_stats": c.last_stats,
           "created_by": c.created_by, "created_at": service.aware(c.created_at),
           "running_job_id": job.id if job else None}
    if items is not None:
        out["items"] = items
    return out


def _get(s: Session, ws: str, cid: str) -> Connector:
    c = s.get(Connector, cid)
    if c is None or c.workspace_id != ws:
        raise HTTPException(404, "connector not found")
    return c


def _validated(kind: str, config: dict[str, Any]) -> dict[str, Any]:
    if kind == service.PUSH_KIND:
        raise HTTPException(422, "push sources are created automatically by the observations API")
    try:
        return validate_config(kind, config)
    except ConfigError as e:
        raise HTTPException(422, str(e) + (f". {e.hint}" if e.hint else "")) from e


@router.get("/connectors/kinds")
def kinds(_: Principal = Depends(require("editor"))):
    return service.kinds_schema()


@router.post("/connectors/tick")
def tick(s: Session = Depends(get_session), _: Principal = Depends(require("admin"))):
    """Queue every connector whose schedule is due (what the worker does each minute; also usable from cron)."""
    return {"enqueued": service.enqueue_due(s)}


@router.get("/workspaces/{ws}/connectors")
def list_connectors(ws: str = Depends(workspace), s: Session = Depends(get_session),
                    _: Principal = Depends(require("editor"))):
    rows = s.scalars(select(Connector).where(Connector.workspace_id == ws).order_by(Connector.created_at)).all()
    busy = service.active_jobs(s)
    counts = dict(s.execute(select(ConnItem.connector_id, func.count()).where(
        ConnItem.connector_id.in_([c.id for c in rows]), ConnItem.status == "active")
        .group_by(ConnItem.connector_id)).all()) if rows else {}
    return [_out(c, busy.get(c.id), counts.get(c.id, 0)) for c in rows]


@router.post("/workspaces/{ws}/connectors", status_code=201)
def create_connector(body: ConnectorIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
                     p: Principal = Depends(require("admin"))):
    c = Connector(workspace_id=ws, kind=body.kind, name=body.name.strip(), config=_validated(body.kind, body.config),
                  schedule_minutes=body.schedule_minutes, enabled=body.enabled, created_by=p.sub)
    s.add(c)
    s.flush()
    audit(s, ws, p.sub, "connector.create", "connector", c.id, kind=c.kind, name=c.name,
          schedule_minutes=c.schedule_minutes)
    return _out(c)


@router.get("/workspaces/{ws}/connectors/{cid}")
def get_connector(cid: str, ws: str = Depends(workspace), s: Session = Depends(get_session),
                  _: Principal = Depends(require("editor"))):
    c = _get(s, ws, cid)
    n = s.scalar(select(func.count()).select_from(ConnItem).where(ConnItem.connector_id == c.id,
                                                                  ConnItem.status == "active"))
    return _out(c, service.active_jobs(s).get(c.id), n or 0)


@router.put("/workspaces/{ws}/connectors/{cid}")
def update_connector(cid: str, body: ConnectorUpdate, ws: str = Depends(workspace), s: Session = Depends(get_session),
                     p: Principal = Depends(require("admin"))):
    c = _get(s, ws, cid)
    changed = sorted(body.model_dump(exclude_unset=True, exclude_none=True))
    if c.kind == service.PUSH_KIND and set(changed) - {"enabled"}:
        raise HTTPException(422, "a push source can only be enabled or disabled")
    if body.name is not None:
        c.name = body.name.strip()
    if body.config is not None:
        c.config = _validated(c.kind, body.config)
    if body.schedule_minutes is not None:
        c.schedule_minutes = body.schedule_minutes
    if body.enabled is not None:
        c.enabled = body.enabled
    audit(s, ws, p.sub, "connector.update", "connector", c.id, changed=changed)
    return _out(c, service.active_jobs(s).get(c.id))


@router.delete("/workspaces/{ws}/connectors/{cid}")
def delete_connector(cid: str, ws: str = Depends(workspace), s: Session = Depends(get_session),
                     p: Principal = Depends(require("admin"))):
    """Remove the connector and its sync bookkeeping. Documents it ingested stay in the workspace."""
    c = _get(s, ws, cid)
    if c.id in service.active_jobs(s):
        raise HTTPException(409, "a sync of this connector is queued or running; wait for it to finish")
    n = s.query(ConnItem).filter(ConnItem.connector_id == c.id).delete()
    s.delete(c)
    audit(s, ws, p.sub, "connector.delete", "connector", cid, kind=c.kind, name=c.name, items=n)
    return {"deleted": cid, "items": n}


@router.post("/workspaces/{ws}/connectors/{cid}/test")
def test_connector(cid: str, ws: str = Depends(workspace), s: Session = Depends(get_session),
                   p: Principal = Depends(require("editor"))):
    c = _get(s, ws, cid)
    if c.kind == service.PUSH_KIND:
        raise HTTPException(422, "push sources receive data; there is nothing to test")
    res = service.test_connector(c.kind, c.config)
    audit(s, ws, p.sub, "connector.test", "connector", c.id, ok=res["ok"], error=res["error"][:300])
    return res


@router.post("/workspaces/{ws}/connectors/{cid}/run", status_code=202)
def run_connector(cid: str, ws: str = Depends(workspace), s: Session = Depends(get_session),
                  p: Principal = Depends(require("editor"))):
    c = _get(s, ws, cid)
    if c.kind == service.PUSH_KIND:
        raise HTTPException(422, "push sources receive data through the observations API and cannot be run")
    if not c.enabled:
        raise HTTPException(409, "this connector is disabled; enable it first")
    job, reused = service.enqueue_run(s, c, p.sub)
    if not reused:
        audit(s, ws, p.sub, "connector.run_requested", "connector", c.id, job_id=job.id)
    return {"job_id": job.id, "reused": reused, "status": job.status}


@router.get("/workspaces/{ws}/connectors/{cid}/items")
def list_items(cid: str, status: str = Query("all", pattern="^(all|active|gone)$"),
               limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0),
               ws: str = Depends(workspace), s: Session = Depends(get_session),
               _: Principal = Depends(require("editor"))):
    c = _get(s, ws, cid)
    cond = [ConnItem.connector_id == c.id] + ([ConnItem.status == status] if status != "all" else [])
    total = s.scalar(select(func.count()).select_from(ConnItem).where(*cond)) or 0
    rows = s.scalars(select(ConnItem).where(*cond).order_by(ConnItem.synced_at.desc(), ConnItem.id.desc())
                     .limit(limit).offset(offset)).all()
    return {"total": total, "items": [
        {"external_id": r.external_id, "title": r.title, "url": r.url, "status": r.status,
         "document_id": r.document_id, "content_sha": r.content_sha, "updated_at": service.aware(r.updated_at),
         "synced_at": service.aware(r.synced_at)} for r in rows]}


@router.post("/workspaces/{ws}/observations")
def push_observations(body: dict[str, Any], extract: bool = True, ws: str = Depends(workspace),
                      s: Session = Depends(get_session), p: Principal = Depends(require("editor"))):
    """Push API: one observation, or {"items": [...]} with up to 500."""
    raw = body.get("items") if "items" in body else [body]
    if not isinstance(raw, list) or not raw:
        raise HTTPException(422, "'items' must be a non-empty list of observations")
    if len(raw) > service.MAX_PUSH_ITEMS:
        raise HTTPException(413, f"at most {service.MAX_PUSH_ITEMS} observations per request (got {len(raw)})")
    parsed: list[dict[str, Any]] = []
    for i, o in enumerate(raw):
        try:
            parsed.append(Observation.model_validate(o).model_dump())
        except ValidationError as e:
            err = e.errors()[0]
            where = ".".join(str(x) for x in err["loc"]) or "observation"
            raise HTTPException(422, f"observation {i + 1}: {where}: {err['msg']}") from e
    return service.push_observations(s, ws, parsed, p.sub, extract=extract)
