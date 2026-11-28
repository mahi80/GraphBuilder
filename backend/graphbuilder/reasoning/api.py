"""Reasoning API: derivation runs, derived facts with explanations, conflicts, built-in packs, unknown terms."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import jobs
from ..api import store_dep, workspace
from ..auth import Principal, require
from ..db import get_session
from ..graph.base import GraphStore
from . import service as svc
from .conflicts import KINDS
from .models import get_reasoning_settings

router = APIRouter(prefix="/api", tags=["reasoning"])


def _fail(e: svc.ReasoningError) -> HTTPException:
    return HTTPException(e.status, str(e))


# ── packs ────────────────────────────────────────────────────────────────────
@router.get("/reasoning/packs")
def packs(_: Principal = Depends(require("viewer"))) -> list[dict[str, Any]]:
    """Built-in ontology packs (no download). Import one with POST /api/workspaces/{ws}/ontology/library/{id}."""
    return svc.list_builtin_packs()


# ── rules and derivation ─────────────────────────────────────────────────────
@router.get("/workspaces/{ws}/reasoning/status")
def reasoning_status(ws: str = Depends(workspace), s: Session = Depends(get_session),
                     _: Principal = Depends(require("viewer"))) -> dict[str, Any]:
    return svc.status(s, ws)


@router.get("/workspaces/{ws}/reasoning/rules")
def rules(ws: str = Depends(workspace), s: Session = Depends(get_session),
          _: Principal = Depends(require("viewer"))) -> dict[str, Any]:
    return svc.describe_rules(s, ws)


class RunIn(BaseModel):
    dry_run: bool = False
    enable: bool = False      # run although GB_REASONING is off (this run only)


@router.post("/workspaces/{ws}/reasoning/run", status_code=202)
def run(body: RunIn | None = None, ws: str = Depends(workspace), s: Session = Depends(get_session),
        p: Principal = Depends(require("editor"))) -> dict[str, Any]:
    body = body or RunIn()
    if not (body.dry_run or body.enable or get_reasoning_settings().enabled):
        raise HTTPException(409, "reasoning is off (GB_REASONING=off). Send \"enable\": true to run it this once, "
                                 "or \"dry_run\": true to preview without writing.")
    job = jobs.enqueue(s, ws, "reasoning_run", {"dry_run": body.dry_run}, p.sub)
    return {"job_id": job.id, "dry_run": body.dry_run}


@router.get("/workspaces/{ws}/reasoning/derived")
def derived(rule: str = "", status: Literal["active", "retracted", ""] = "active",
            limit: int = Query(100, ge=1, le=1000), ws: str = Depends(workspace), s: Session = Depends(get_session),
            _: Principal = Depends(require("viewer"))) -> dict[str, Any]:
    return svc.list_derived(s, ws, rule=rule, status_=status, limit=limit)


@router.delete("/workspaces/{ws}/reasoning/derived")
def retract_derived(ws: str = Depends(workspace), s: Session = Depends(get_session),
                    store: GraphStore = Depends(store_dep), p: Principal = Depends(require("admin"))) -> dict[str, int]:
    return svc.retract_all(s, store, ws, p.sub)


# ── conflicts ────────────────────────────────────────────────────────────────
@router.post("/workspaces/{ws}/reasoning/conflicts/scan", status_code=202)
def scan(ws: str = Depends(workspace), s: Session = Depends(get_session),
         p: Principal = Depends(require("editor"))) -> dict[str, Any]:
    return {"job_id": jobs.enqueue(s, ws, "conflict_scan", {}, p.sub).id}


@router.get("/workspaces/{ws}/reasoning/conflicts")
def conflicts(kind: str = "", status: Literal["open", "resolved", "ignored", "cleared", ""] = "",
              limit: int = Query(200, ge=1, le=1000), ws: str = Depends(workspace), s: Session = Depends(get_session),
              _: Principal = Depends(require("viewer"))) -> dict[str, Any]:
    if kind and kind not in KINDS:
        raise HTTPException(422, f"unknown conflict kind '{kind}'; use one of: {', '.join(KINDS)}")
    return svc.list_conflicts(s, ws, kind=kind, status_=status, limit=limit)


class ResolveIn(BaseModel):
    choice: Literal["keep_a", "keep_b", "keep_both", "remove", "ignore"]
    note: str = Field("", max_length=2000)
    periods: dict[str, dict[str, str | None]] = Field(default_factory=dict)   # {"A": {"valid_from", "valid_to"}, ..}


@router.post("/workspaces/{ws}/reasoning/conflicts/{conflict_id}/resolve")
def resolve(conflict_id: str, body: ResolveIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
            store: GraphStore = Depends(store_dep), p: Principal = Depends(require("reviewer"))) -> dict[str, Any]:
    try:
        return svc.resolve_conflict(s, store, ws, conflict_id, p.sub, body.choice, body.note, body.periods)
    except svc.ReasoningError as e:
        raise _fail(e) from e


# ── unknown terms ────────────────────────────────────────────────────────────
@router.get("/workspaces/{ws}/reasoning/unknown-terms")
def unknown_terms(status: Literal["seen", "promoted", "ignored", ""] = "", kind: Literal["class", "relation", ""] = "",
                  limit: int = Query(200, ge=1, le=1000), ws: str = Depends(workspace),
                  s: Session = Depends(get_session), _: Principal = Depends(require("viewer"))) -> list[dict[str, Any]]:
    return svc.list_unknown_terms(s, ws, status_=status, kind=kind, limit=limit)


class PromoteIn(BaseModel):
    name: str = Field("", max_length=100)          # default: the term in PascalCase (class) / camelCase (relation)
    parent: str | None = None                      # class only
    domain: str | None = None                      # relation only (required)
    range: str | None = None                       # relation only (required)
    description: str = Field("", max_length=500)
    view: Literal["semantic", "temporal", "causal", "entity"] = "entity"


@router.post("/workspaces/{ws}/reasoning/unknown-terms/{term_id}/promote")
def promote(term_id: str, body: PromoteIn | None = None, ws: str = Depends(workspace),
            s: Session = Depends(get_session), p: Principal = Depends(require("reviewer"))) -> dict[str, Any]:
    body = body or PromoteIn()
    try:
        return svc.promote_unknown_term(s, ws, term_id, p.sub, name=body.name, parent=body.parent, domain=body.domain,
                                        range_=body.range, description=body.description, view=body.view)
    except svc.ReasoningError as e:
        raise _fail(e) from e


@router.post("/workspaces/{ws}/reasoning/unknown-terms/{term_id}/ignore")
def ignore(term_id: str, ws: str = Depends(workspace), s: Session = Depends(get_session),
           p: Principal = Depends(require("reviewer"))) -> dict[str, Any]:
    try:
        return svc.ignore_unknown_term(s, ws, term_id, p.sub)
    except svc.ReasoningError as e:
        raise _fail(e) from e
