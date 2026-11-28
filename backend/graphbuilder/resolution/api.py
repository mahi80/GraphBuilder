"""Entity resolution API: scan for duplicates, review pairs, merge, undo."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import jobs
from ..api import store_dep, workspace
from ..auth import Principal, require
from ..db import audit, get_session, now
from ..graph.base import GraphStore
from ..ontology import service as onto_svc
from . import service as svc
from .models import (
    PAIR_STATUSES,
    STAGE_NUMBER,
    ManualMergeRequest,
    MergePairRequest,
    RejectRequest,
    ResolutionMerge,
    ResolutionPair,
    ScanRequest,
)

router = APIRouter(prefix="/api", tags=["resolution"])
jobs.HANDLERS["resolution_scan"] = svc.run_scan_job

_STAGE_NAMES = {"1": "name", "2": "embedding", "3": "model", "0": "manual"} | {k: k for k in STAGE_NUMBER}


def _fail(e: svc.MergeError) -> HTTPException:
    return HTTPException(e.status, str(e))


def _pair(s: Session, ws: str, pair_id: str) -> ResolutionPair:
    p = s.get(ResolutionPair, pair_id)
    if p is None or p.workspace_id != ws:
        raise HTTPException(404, "pair not found")
    return p


@router.post("/workspaces/{ws}/resolution/scan")
def start_scan(body: ScanRequest | None = None, ws: str = Depends(workspace), s: Session = Depends(get_session),
               p: Principal = Depends(require("editor"))) -> dict[str, Any]:
    body = body or ScanRequest()
    stages = sorted(set(body.stages))
    if not stages or any(x not in (1, 2, 3) for x in stages):
        raise HTTPException(422, "stages must be a list made of 1 (names), 2 (embeddings) and 3 (model)")
    if body.class_name:
        _, onto = onto_svc.get_active(s, ws)
        if onto.cls(body.class_name) is None:
            raise HTTPException(404, f"class '{body.class_name}' is not in the ontology of this workspace")
    params = {"stages": stages, "class_name": body.class_name, "limit": body.limit, "auto_merge": body.auto_merge}
    job = jobs.enqueue(s, ws, "resolution_scan", params, p.sub)
    audit(s, ws, p.sub, "resolution.scan_queued", "job", job.id, **params)
    return {"job_id": job.id}


@router.get("/workspaces/{ws}/resolution/pairs")
def list_pairs(status: str | None = "proposed", stage: str | None = None, class_name: str | None = None,
               limit: int = Query(50, ge=1, le=500), ws: str = Depends(workspace), s: Session = Depends(get_session),
               _: Principal = Depends(require("viewer"))) -> dict[str, Any]:
    q = select(ResolutionPair).where(ResolutionPair.workspace_id == ws)
    if status and status != "all":
        if status not in PAIR_STATUSES:
            raise HTTPException(422, f"status must be one of {', '.join(PAIR_STATUSES)} or all")
        q = q.where(ResolutionPair.status == status)
    if stage:
        if stage not in _STAGE_NAMES:
            raise HTTPException(422, "stage must be 1, 2, 3, name, embedding, model or manual")
        q = q.where(ResolutionPair.stage == _STAGE_NAMES[stage])
    if class_name:
        _, onto = onto_svc.get_active(s, ws)
        names = svc.classes_under(onto, class_name)
        q = q.where(ResolutionPair.a_class.in_(names) | ResolutionPair.b_class.in_(names))
    rows = s.scalars(q.order_by(ResolutionPair.score.desc(), ResolutionPair.id).limit(limit)).all()
    return {"pairs": svc.pair_views(s, ws, list(rows))}


@router.post("/workspaces/{ws}/resolution/pairs/{pair_id}/merge")
def merge_pair(pair_id: str, body: MergePairRequest | None = None, ws: str = Depends(workspace),
               s: Session = Depends(get_session), store: GraphStore = Depends(store_dep),
               p: Principal = Depends(require("reviewer"))) -> dict[str, Any]:
    pair = _pair(s, ws, pair_id)
    if pair.status == "merged":
        raise HTTPException(409, "this pair is already merged")
    if pair.status == "rejected":
        raise HTTPException(409, "this pair is closed because one of the entities was merged elsewhere")
    try:
        m = svc.merge_entities(s, store, ws, pair.a_id, pair.b_id, p.sub, survivor_id=(body.survivor_id if body else None),
                               stage=pair.stage, score=pair.score, reason=pair.reason)
    except svc.MergeError as e:
        raise _fail(e) from e
    return svc.merge_view(m)


@router.post("/workspaces/{ws}/resolution/pairs/{pair_id}/reject")
def reject_pair(pair_id: str, body: RejectRequest | None = None, ws: str = Depends(workspace),
                s: Session = Depends(get_session), p: Principal = Depends(require("reviewer"))) -> dict[str, Any]:
    pair = _pair(s, ws, pair_id)
    if pair.status == "merged":
        raise HTTPException(409, "this pair is already merged; undo the merge instead")
    pair.status, pair.decided_by, pair.decided_at = "different", p.sub, now()
    if body and body.reason:
        pair.reason = f"{body.reason.strip()} ({pair.reason})" if pair.reason else body.reason.strip()
    audit(s, ws, p.sub, "resolution.reject", "pair", pair.id, a_id=pair.a_id, b_id=pair.b_id)
    return svc.pair_views(s, ws, [pair], evidence=False)[0]


@router.post("/workspaces/{ws}/resolution/merge")
def manual_merge(body: ManualMergeRequest, ws: str = Depends(workspace), s: Session = Depends(get_session),
                 store: GraphStore = Depends(store_dep), p: Principal = Depends(require("reviewer"))) -> dict[str, Any]:
    try:
        m = svc.merge_entities(s, store, ws, body.a_id, body.b_id, p.sub, survivor_id=body.survivor_id, stage="manual",
                               reason="merged by hand")
    except svc.MergeError as e:
        raise _fail(e) from e
    return svc.merge_view(m)


@router.get("/workspaces/{ws}/resolution/merges")
def list_merges(status: str | None = None, entity_id: str | None = None, limit: int = Query(50, ge=1, le=500),
                ws: str = Depends(workspace), s: Session = Depends(get_session),
                _: Principal = Depends(require("viewer"))) -> dict[str, Any]:
    q = select(ResolutionMerge).where(ResolutionMerge.workspace_id == ws)
    if status:
        if status not in ("active", "undone"):
            raise HTTPException(422, "status must be active or undone")
        q = q.where(ResolutionMerge.status == status)
    if entity_id:
        q = q.where((ResolutionMerge.survivor_id == entity_id) | (ResolutionMerge.merged_id == entity_id))
    rows = s.scalars(q.order_by(ResolutionMerge.seq.desc()).limit(limit)).all()
    return {"merges": [svc.merge_view(m) for m in rows]}


@router.get("/workspaces/{ws}/resolution/merges/{merge_id}")
def get_merge(merge_id: str, ws: str = Depends(workspace), s: Session = Depends(get_session),
              _: Principal = Depends(require("viewer"))) -> dict[str, Any]:
    m = s.get(ResolutionMerge, merge_id)
    if m is None or m.workspace_id != ws:
        raise HTTPException(404, "merge not found")
    return svc.merge_view(m, detail=True)


@router.post("/workspaces/{ws}/resolution/merges/{merge_id}/undo")
def undo(merge_id: str, ws: str = Depends(workspace), s: Session = Depends(get_session),
         store: GraphStore = Depends(store_dep), p: Principal = Depends(require("reviewer"))) -> dict[str, Any]:
    m = s.get(ResolutionMerge, merge_id)
    if m is None or m.workspace_id != ws:
        raise HTTPException(404, "merge not found")
    try:
        return svc.undo_merge(s, store, ws, m, p.sub)
    except svc.MergeError as e:
        raise _fail(e) from e


@router.get("/workspaces/{ws}/resolution/summary")
def get_summary(ws: str = Depends(workspace), s: Session = Depends(get_session),
                _: Principal = Depends(require("viewer"))) -> dict[str, Any]:
    return svc.summary(s, ws)
