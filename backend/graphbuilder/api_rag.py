"""Existing RAG indexes -> graph, and graph context for RAG chatbots."""

from __future__ import annotations

from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from . import jobs
from .api import store_dep, workspace
from .auth import Principal, require
from .db import ChunkRun, ExternalChunk, Workspace, audit, get_session
from .graph.base import GraphStore
from .llm import get_llm
from .ontology import service as onto_svc
from .rag.context import ContextFact, ContextRequest, ContextResponse, graph_context
from .rag.importer import estimate, queue_extraction, scoped_chunks
from .rag.retrieve import RetrieveError, RetrieveRequest, RetrieveResponse, Scope, resolve_scope, retrieve

router = APIRouter(prefix="/api", tags=["rag"])


def _cfg():
    from .rag.service import sources

    try:
        return sources()
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(400, f"invalid RAG sources file: {e}") from e


def _meta_summary(mm) -> dict | None:
    if mm is None:
        return None
    classes = list(dict.fromkeys([e.class_ for e in mm.entities] + ([mm.topic.default] if mm.topic else [])))
    return {"fields": [e.field for e in mm.entities] + ([mm.topic.id] if mm.topic else []), "classes": classes,
            "relations": [r.relation for r in mm.relations], "review": mm.review}


@router.get("/rag/sources")
def list_sources(s: Session = Depends(get_session), _: Principal = Depends(require("viewer"))):
    cfg = _cfg()
    counts = {(src, ws): (n, gone) for src, ws, n, gone in s.execute(
        select(ExternalChunk.source, ExternalChunk.workspace_id, func.count(),
               func.sum(case((ExternalChunk.status == "gone", 1), else_=0))).group_by(
            ExternalChunk.source, ExternalChunk.workspace_id)).all()}
    out = []
    for x in cfg.indexes:
        n, gone = counts.get((x.name, x.ws), (0, 0))
        out.append({"name": x.name, "kind": "azure" if x.index else "opensearch" if x.opensearch_index else "jsonl",
                    "workspace": x.ws, "product": x.product, "version": x.version, "enabled": x.enabled,
                    "chunks": n, "gone": int(gone or 0), "vector_search": bool(x.vector_field),
                    "workspace_exists": s.get(Workspace, x.ws) is not None,
                    "metadata": _meta_summary(x.metadata or cfg.metadata)})
    return out


@router.get("/rag/preflight")
def rag_preflight(source: str, sample: int = Query(5, ge=1, le=50), s: Session = Depends(get_session),
                  _p: Principal = Depends(require("editor"))):
    """Check one index against rag-sources.yaml (fields, paging key, metadata values, ontology). Reads only."""
    from .rag.preflight import preflight

    cfg = _cfg()
    try:
        src = cfg.get(source)
    except KeyError as e:
        raise HTTPException(404, str(e)) from e
    onto = onto_svc.get_active(s, src.ws)[1] if s.get(Workspace, src.ws) else None
    res = preflight(cfg, src, sample=sample, ontology=onto)
    from .api_admin import record_check

    record_check(s, "preflight", src.name, res.status, {"checks": len(res.checks)}, _p.sub)
    return res


@router.get("/rag/profile")
def rag_profile(source: str | None = None, workspace: str | None = None,
                sample: int = Query(1000, ge=10, le=5000), s: Session = Depends(get_session),
                _p: Principal = Depends(require("editor"))):
    """What is really in the indexes: chunk counts, field fill rates, structure, text entities, encoding problems,
    shared text across versions, and the estimated graph (nodes, edges, Cosmos RU / GB, sync time). Reads only.
    One source, one workspace (product line), or every enabled source."""
    from .rag.profile import profile_many, summary

    cfg = _cfg()
    try:
        targets = [cfg.get(source)] if source else [x for x in cfg.indexes if x.enabled and (
            not workspace or x.ws == workspace)]
    except KeyError as e:
        raise HTTPException(404, str(e)) from e
    if not targets:
        raise HTTPException(404, f"no enabled sources for workspace '{workspace}'")
    res = profile_many(cfg, targets, sample=sample)
    out = {"summary": summary(res), "indexes": [r.model_dump() for r in res]}
    from .api_admin import record_check

    sm = out["summary"]
    record_check(s, "profile", "*", "fail" if sm["failed"] else "ok",
                 {k: sm[k] for k in ("indexes", "failed", "chunks", "nodes", "edges")}, _p.sub)
    return out


class SyncIn(BaseModel):
    source: str | None = None            # None = every enabled source (one job each, so workers run them in parallel)
    workspace: str | None = None         # only the sources of this product line (= one Cosmos graph)
    extract: bool = False
    limit: int | None = Field(None, ge=1)
    auto_approve_threshold: float | None = Field(None, ge=0, le=1)


@router.post("/rag/sync", status_code=202)
def start_sync(body: SyncIn, s: Session = Depends(get_session), p: Principal = Depends(require("admin"))):
    cfg = _cfg()
    try:
        targets = [cfg.get(body.source)] if body.source else [x for x in cfg.indexes if x.enabled]
    except KeyError as e:
        raise HTTPException(404, str(e)) from e
    if body.workspace:
        targets = [x for x in targets if x.ws == body.workspace]
        if not targets:
            raise HTTPException(404, f"no enabled source writes to workspace '{body.workspace}'")
    if not targets:
        raise HTTPException(400, "no enabled sources in rag-sources.yaml")
    from .db import Job

    # a sync already queued or running for a source is reused, never doubled: two overlapping runs of one index
    # would mark each other's chunks as deleted (and ADF / people do re-send requests)
    active = {}
    for j in s.scalars(select(Job).where(Job.kind == "rag_sync", Job.status.in_(["queued", "running"]))):
        active.setdefault((j.params or {}).get("source"), j)
    ids = []
    for src in targets:
        cur = active.get(src.name)
        if cur is not None:
            ids.append({"source": src.name, "workspace": src.ws, "job_id": cur.id, "reused": True})
            continue
        params = {"source": src.name, "extract": body.extract, "limit": body.limit,
                  "auto_approve_threshold": body.auto_approve_threshold}
        ids.append({"source": src.name, "workspace": src.ws, "reused": False,
                    "job_id": jobs.enqueue(s, src.ws, "rag_sync", params, p.sub).id})
    return {"jobs": ids, "job_ids": ",".join(x["job_id"] for x in ids)}


@router.get("/rag/jobs/summary")
def jobs_summary(ids: str = Query(..., min_length=1, description="comma-separated job ids from POST /rag/sync"),
                 s: Session = Depends(get_session), _: Principal = Depends(require("viewer"))):
    """One status for a set of jobs (for schedulers such as Azure Data Factory: poll until `finished`)."""
    from .db import Job

    want = [i for i in dict.fromkeys(x.strip() for x in ids.split(",")) if i]
    if not want:
        raise HTTPException(400, "no job ids given")
    if len(want) > 1000:
        raise HTTPException(400, "at most 1000 job ids per call")
    rows = {j.id: j for j in s.scalars(select(Job).where(Job.id.in_(want)))}
    counts = {"queued": 0, "running": 0, "done": 0, "failed": 0, "missing": 0}
    failed = []
    for i in want:
        j = rows.get(i)
        st = j.status if j else "missing"
        counts[st if st in counts else "running"] += 1
        if j and j.status == "failed":
            failed.append({"job_id": i, "workspace": j.workspace_id, "error": (j.error or "").split("\n")[0][:300]})
    finished = counts["queued"] == 0 and counts["running"] == 0
    return {"total": len(want), **counts, "finished": finished,
            "succeeded": finished and counts["failed"] == 0 and counts["missing"] == 0, "failed_jobs": failed}


@router.get("/workspaces/{ws}/rag/estimate")
def rag_estimate(workers: int = 1, tokens_per_s: float | None = None, ws: str = Depends(workspace),
                 s: Session = Depends(get_session), _: Principal = Depends(require("viewer"))):
    return estimate(s, ws, tokens_per_s=tokens_per_s, workers=workers)


class ExtractIn(BaseModel):
    products: list[str] = Field(default_factory=list)
    versions: list[str] = Field(default_factory=list)
    latest_only: bool = False
    max_chunks: int | None = Field(None, ge=1, description="pilot: only this many chunks")
    auto_approve_threshold: float | None = Field(None, ge=0, le=1)


@router.post("/workspaces/{ws}/rag/extract", status_code=202)
def rag_extract(body: ExtractIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
                p: Principal = Depends(require("editor"))):
    by_doc = scoped_chunks(s, ws, products=body.products or None, versions=body.versions or None,
                           latest_only=body.latest_only)
    if body.max_chunks:
        left, trimmed = body.max_chunks, {}
        for d, cids in by_doc.items():
            if left <= 0:
                break
            trimmed[d], left = cids[:left], left - len(cids[:left])
        by_doc = trimmed
    n = queue_extraction(s, ws, by_doc, p.sub, body.auto_approve_threshold)
    total = sum(len(v) for v in by_doc.values())
    audit(s, ws, p.sub, "rag.extract", "workspace", ws, chunks=total, jobs=n, **body.model_dump())
    return {"jobs": n, "chunks": total,
            "already_extracted": s.scalar(select(func.count()).select_from(ChunkRun).where(ChunkRun.workspace_id == ws))}


@router.post("/rag/retrieve", response_model=RetrieveResponse)
def rag_retrieve(body: RetrieveRequest, s: Session = Depends(get_session), store: GraphStore = Depends(store_dep),
                 _: Principal = Depends(require("viewer"))):
    """Retrieval only: question (+ optional product / version) -> best-matching chunks, grouped by parent topic,
    from the right index(es) and the graph. Nothing is generated."""
    try:
        return retrieve(_cfg(), body, session=s, store=store, llm=get_llm())
    except RetrieveError as e:
        raise HTTPException(400, str(e)) from e
    except httpx.HTTPStatusError as e:          # the search index answered with an error after retries
        code = e.response.status_code
        raise HTTPException(503 if code in (429, 503) else 502,
                            f"search index returned {code}: {e.response.text[:200]}") from e
    except httpx.TransportError as e:
        raise HTTPException(503, f"search index unreachable: {type(e).__name__}") from e


@router.get("/rag/scope", response_model=Scope)
def rag_scope(question: str = Query(..., min_length=1), product: str | None = None, version: str | None = None,
              _: Principal = Depends(require("viewer"))):
    """Which index(es) a question would be searched in, and why."""
    try:
        return resolve_scope(_cfg(), question, product, version)
    except RetrieveError as e:
        raise HTTPException(400, str(e)) from e


@router.post("/workspaces/{ws}/graph/context", response_model=ContextResponse)
def context(body: ContextRequest, ws: str = Depends(workspace), s: Session = Depends(get_session),
            store: GraphStore = Depends(store_dep), _: Principal = Depends(require("viewer"))):
    """For RAG chatbots: question and/or retrieved chunk ids -> verified facts + related chunks + prompt block."""
    return graph_context(s, store, get_llm(), ws, body)


@router.post("/workspaces/{ws}/graph/retrieve", response_model=ContextResponse)
def graph_retrieve(body: ContextRequest, ws: str = Depends(workspace), s: Session = Depends(get_session),
                   store: GraphStore = Depends(store_dep), _: Principal = Depends(require("viewer"))):
    """Graph-only retrieval for external orchestrators.

    Resolves entities and traverses the approved graph, but never queries the source document indexes.
    Source chunk references remain in facts/chunks for provenance and downstream document hydration.
    """
    request = body.model_copy(update={"index_search": False})
    result = graph_context(s, store, get_llm(), ws, request)
    result.stats["retrieval_mode"] = "graph_only"
    result.stats["index_search"] = False
    return result


class MultiContextIn(ContextRequest):
    workspaces: list[str] = Field(min_length=1, max_length=50)


@router.post("/rag/context")
def multi_context(body: MultiContextIn, s: Session = Depends(get_session), store: GraphStore = Depends(store_dep),
                  p: Principal = Depends(require("viewer"))):
    """Fan out over several graphs (e.g. CAD + PDM for a cross-product question) and merge the results."""
    llm = get_llm()
    facts: list[ContextFact] = []
    chunks, entities, per_ws = [], [], {}
    req = ContextRequest(**body.model_dump(exclude={"workspaces"}))
    for w in body.workspaces:
        if s.get(Workspace, w) is None:
            raise HTTPException(404, f"workspace {w} not found")
        r = graph_context(s, store, llm, w, req)
        for f in r.facts:
            facts.append(f.model_copy(update={"id": f"F{len(facts) + 1}"}))
        chunks += r.chunks
        entities += [{**e, "workspace": w} for e in r.entities]
        per_ws[w] = r.stats
    facts = facts[: body.max_facts]
    chunks = sorted(chunks, key=lambda c: -c.score)[: body.max_chunks]
    lines = [f"[{f.id}] {f.text}" + (f"  [{'; '.join(f.applies_to)}]" if f.applies_to else "") for f in facts]
    prompt = ("Verified facts from the knowledge graph (reviewed; cite as [F#]):\n" + "\n".join(lines)) if lines else ""
    out: dict[str, Any] = {"entities": entities, "facts": facts, "chunks": chunks, "prompt": prompt,
                           "stats": per_ws}
    return out


class EvalIn(BaseModel):
    items: list[dict[str, Any]] = Field(min_length=1, max_length=1000)
    k: int = Field(8, ge=1, le=50)
    sweep: list[float] | None = None


@router.post("/workspaces/{ws}/rag/eval")
def rag_eval(body: EvalIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
             store: GraphStore = Depends(store_dep), _: Principal = Depends(require("editor"))):
    """Recall@k / MRR / nDCG@k for index-only, graph-only, fused (+ rerank) and a graph-weight sweep."""
    from .rag.evaluate import EvalItem, run_eval

    items = [EvalItem(**x) for x in body.items]
    return run_eval(s, store, get_llm(), ws, items, k=body.k, sweep=body.sweep)


@router.post("/workspaces/{ws}/rag/index-entities", status_code=202)
def index_entities(ws: str = Depends(workspace), s: Session = Depends(get_session),
                   p: Principal = Depends(require("admin"))):
    """Push the workspace's entities (with product/version scopes) to the Azure AI Search entity index."""
    return {"job_id": jobs.enqueue(s, ws, "push_entities", {}, p.sub).id}
