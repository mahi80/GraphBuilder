"""REST API (all routes under /api)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import auth as auth_mod
from . import jobs
from .auth import Principal, require
from .config import get_settings
from .db import (
    Alert,
    AuditEvent,
    Candidate,
    Chunk,
    Document,
    EntityIndex,
    Job,
    LlmCall,
    Workspace,
    audit,
    get_flag,
    get_session,
    now,
    set_flag,
)
from .graph import get_graph_store
from .graph.base import GraphStore
from .llm import get_llm
from .ontology import service as onto_svc
from .ontology.export import instances_to_rdf, owl_turtle, shacl_turtle
from .ontology.importer import OntologyImportError, import_files
from .ontology.model import Ontology
from .ontology.seeds import list_seeds, load_seed
from .pipeline.documents import IngestError, ingest_bytes
from .pipeline.reconcile import apply_selection
from .pipeline.review import ReviewError, apply_edits, approve, reject
from .retrieval import (
    PlanError,
    QueryPlanDraft,
    answer_question,
    compile_plan,
    natural_language_query,
    search_entities,
)

router = APIRouter(prefix="/api")
WS_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")


def store_dep() -> GraphStore:
    return get_graph_store()


def workspace(ws: str, s: Session = Depends(get_session)) -> str:
    if s.get(Workspace, ws) is None:
        raise HTTPException(404, f"workspace '{ws}' not found")
    return ws


# ── health ───────────────────────────────────────────────────────────────────
@router.get("/health")
def health(s: Session = Depends(get_session), store: GraphStore = Depends(store_dep)):
    s.execute(select(1))
    graph_ok = store.ping()
    st = get_settings()
    return {"status": "ok" if graph_ok else "degraded", "graph_backend": st.graph_backend,
            "graph": graph_ok, "llm_provider": st.llm_provider, "entity_search": st.entity_search}


# ── auth ─────────────────────────────────────────────────────────────────────
class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=200)


@router.get("/auth/config")
def auth_config():
    st = get_settings()
    demo = st.auth_mode == "local" and any(
        u == "demo" and pw == "demo" for u, (pw, _) in auth_mod.local_users().items())
    return {"mode": st.auth_mode, "demo_hint": "demo / demo" if demo else None,
            "sso": (st.auth_mode == "oidc" and bool(st.oidc_issuer and st.oidc_client_id))
            or (st.auth_mode == "saml" and bool(st.saml_idp_metadata)),
            "sso_login": "/api/auth/saml/login" if st.auth_mode == "saml" else "/api/auth/oidc/login"}


@router.post("/auth/login")
def login(body: LoginIn, response: Response, request: Request, s: Session = Depends(get_session)):
    st = get_settings()
    if st.auth_mode != "local":
        raise HTTPException(400, f"login is not used in auth_mode={st.auth_mode}")
    p = auth_mod.authenticate(body.username, body.password)
    if p is None:
        audit(s, "", body.username[:100], "auth.login_failed", "user", body.username[:64])
        raise HTTPException(401, "invalid username or password")
    token = auth_mod.issue_session(p)
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(auth_mod.SESSION_COOKIE, token, httponly=True, samesite="lax", secure=secure,
                        max_age=st.session_hours * 3600, path="/")
    audit(s, "", p.sub, "auth.login", "user", p.sub)
    return {"user": p.sub, "roles": p.roles}


@router.post("/auth/logout")
def logout(response: Response):
    response.delete_cookie(auth_mod.SESSION_COOKIE, path="/")
    return {"ok": True}


@router.get("/auth/me")
def me(p: Principal = Depends(auth_mod.get_principal)):
    return {"user": p.sub, "roles": p.roles, "mode": get_settings().auth_mode}


@router.get("/llm")
def llm_info(_: Principal = Depends(require("viewer"))):
    """Active LLM provider, per-task routing, and (for Ollama) the locally available models."""
    llm = get_llm()
    st = get_settings()
    info: dict[str, Any] = {
        "provider": st.llm_provider, "default_model": llm.model,
        "routes": {p: llm.model_for(p) for p in ("extract", "schema", "nlquery", "chat")},
        "embedding_model": st.embedding_model or None,
    }
    if hasattr(llm, "list_models"):
        try:
            models = llm.list_models()
            names = {m["name"] for m in models}
            info["available_models"] = models
            from .llm.providers import split_route

            local = []
            for v in info["routes"].values():
                prov, name = split_route(v)
                if (prov or st.llm_provider) == "ollama":
                    local.append(name)
            wanted = {*local, *([st.embedding_model] if st.embedding_model and st.llm_provider == "ollama" else [])}
            info["missing_models"] = sorted(m for m in wanted
                                            if m not in names and f"{m}:latest" not in names)
            info["reachable"] = True
        except Exception as e:
            info["reachable"], info["error"] = False, str(e)[:300]
    return info


@router.get("/seeds")
def seeds(_: Principal = Depends(require("viewer"))):
    return list_seeds()


# ── workspaces ───────────────────────────────────────────────────────────────
class WorkspaceIn(BaseModel):
    id: str
    name: str
    seed: str | None = None


@router.get("/workspaces")
def list_workspaces(s: Session = Depends(get_session), _: Principal = Depends(require("viewer"))):
    return [{"id": w.id, "name": w.name, "created_at": w.created_at} for w in
            s.scalars(select(Workspace).order_by(Workspace.created_at)).all()]


@router.post("/workspaces", status_code=201)
def create_workspace(body: WorkspaceIn, s: Session = Depends(get_session),
                     p: Principal = Depends(require("admin"))):
    if not WS_RE.match(body.id):
        raise HTTPException(422, "id must be lowercase letters, digits and dashes (2-63 chars)")
    if s.get(Workspace, body.id):
        raise HTTPException(409, "workspace exists")
    s.add(Workspace(id=body.id, name=body.name, created_by=p.sub))
    s.flush()
    audit(s, body.id, p.sub, "workspace.create", "workspace", body.id)
    if body.seed:
        try:
            onto_svc.save_version(s, body.id, load_seed(body.seed), p.sub, f"seed:{body.seed}")
        except KeyError as e:
            raise HTTPException(404, f"unknown seed {body.seed}") from e
    return {"id": body.id, "name": body.name}


@router.get("/workspaces/{ws}/stats")
def ws_stats(ws: str = Depends(workspace), s: Session = Depends(get_session),
             store: GraphStore = Depends(store_dep), _: Principal = Depends(require("viewer"))):
    counts = dict(s.execute(select(Candidate.status, func.count()).where(Candidate.workspace_id == ws)
                            .group_by(Candidate.status)).all())
    docs = s.scalar(select(func.count()).select_from(Document).where(Document.workspace_id == ws))
    version, onto = onto_svc.get_active(s, ws)
    return {"graph": store.stats(ws), "candidates": counts, "documents": docs,
            "ontology": {"version": version, "classes": len(onto.classes), "relations": len(onto.relations)}}


# ── ontology ─────────────────────────────────────────────────────────────────
class OntologyIn(BaseModel):
    ontology: Ontology
    note: str = ""


@router.get("/workspaces/{ws}/ontology")
def get_ontology(ws: str = Depends(workspace), s: Session = Depends(get_session),
                 _: Principal = Depends(require("viewer"))):
    v, onto = onto_svc.get_active(s, ws)
    return {"version": v, "ontology": onto}


@router.put("/workspaces/{ws}/ontology")
def put_ontology(body: OntologyIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
                 p: Principal = Depends(require("editor"))):
    v = onto_svc.save_version(s, ws, body.ontology, p.sub, body.note)
    return {"version": v}


@router.get("/workspaces/{ws}/ontology/versions")
def ontology_versions(ws: str = Depends(workspace), s: Session = Depends(get_session),
                      _: Principal = Depends(require("viewer"))):
    return onto_svc.list_versions(s, ws)


@router.get("/workspaces/{ws}/ontology/diff")
def ontology_diff(a: int, b: int, ws: str = Depends(workspace), s: Session = Depends(get_session),
                  _: Principal = Depends(require("viewer"))):
    oa, ob = onto_svc.get_version(s, ws, a), onto_svc.get_version(s, ws, b)
    if oa is None or ob is None:
        raise HTTPException(404, "version not found")
    return onto_svc.diff(oa, ob)


@router.post("/workspaces/{ws}/ontology/seed/{name}")
def merge_seed(name: str, ws: str = Depends(workspace), s: Session = Depends(get_session),
               p: Principal = Depends(require("editor"))):
    try:
        seed = load_seed(name)
    except KeyError as e:
        raise HTTPException(404, f"unknown seed {name}") from e
    _, cur = onto_svc.get_active(s, ws)
    merged = cur.merge(seed) if cur.classes else seed
    return {"version": onto_svc.save_version(s, ws, merged, p.sub, f"merge seed:{name}")}


@router.get("/workspaces/{ws}/ontology/export", response_class=PlainTextResponse)
def export_ontology(format: Literal["owl", "shacl"] = "owl", ws: str = Depends(workspace),
                    s: Session = Depends(get_session), _: Principal = Depends(require("viewer"))):
    _, onto = onto_svc.get_active(s, ws)
    return PlainTextResponse(owl_turtle(onto) if format == "owl" else shacl_turtle(onto),
                             media_type="text/turtle")


@router.post("/workspaces/{ws}/ontology/import")
async def import_ontology(
    files: list[UploadFile] = File(..., description="OWL/RDF (ttl, owl, rdf, jsonld, nt) or GraphBuilder JSON"),
    mode: Literal["replace", "merge"] = Form("merge"),
    include_namespaces: str = Form("", description="Comma-separated IRI prefixes to keep (e.g. FIBO modules)"),
    max_classes: int = Form(5000),
    generic_relations: bool = Form(True),
    dry_run: bool = Form(False),
    ws: str = Depends(workspace), s: Session = Depends(get_session), p: Principal = Depends(require("editor")),
):
    """Import an existing ontology (FIBO, schema.org, your own OWL model...). `dry_run` previews the mapping."""
    payload: list[tuple[str, bytes]] = []
    total = 0
    for f in files:
        data = await f.read()
        total += len(data)
        if total > 100 * 1024 * 1024:
            raise HTTPException(413, "ontology upload exceeds 100 MB")
        payload.append((f.filename or "ontology.ttl", data))
    try:
        onto, rep = import_files(
            payload, include_namespaces=[x.strip() for x in include_namespaces.split(",") if x.strip()],
            max_classes=max(1, min(max_classes, 20000)), name=payload[0][0].rsplit(".", 1)[0],
            generic_relations=generic_relations,
        )
        _, cur = onto_svc.get_active(s, ws)
        result = cur.merge(onto) if (mode == "merge" and cur.classes) else onto
    except (OntologyImportError, ValueError) as e:
        raise HTTPException(422, str(e)) from e
    report = {"classes": rep.classes, "relations": rep.relations, "datatype_properties": rep.datatype_properties,
              "generic_relations": rep.generic_relations, "skipped": rep.skipped, "warnings": rep.warnings,
              "namespaces": dict(sorted(rep.namespaces.items(), key=lambda kv: -kv[1])[:20]),
              "resulting_classes": len(result.classes), "resulting_relations": len(result.relations)}
    if dry_run:
        return {"dry_run": True, "report": report,
                "sample_classes": [c.model_dump() for c in onto.classes[:25]],
                "sample_relations": [r.model_dump() for r in onto.relations[:25]]}
    v = onto_svc.save_version(s, ws, result, p.sub, f"import ({mode}): {', '.join(n for n, _ in payload)}"[:500])
    return {"dry_run": False, "version": v, "report": report}


# ── open ontology library (FIBO, IOF, SOSA/SSN, GS1, schema.org …) ─────────
@router.get("/ontology/library")
def ontology_library(_: Principal = Depends(require("viewer"))):
    from .ontology.library import list_packs

    return list_packs()


class LibraryImportIn(BaseModel):
    mode: Literal["merge", "replace"] = "merge"
    dry_run: bool = False
    max_classes: int = Field(5000, ge=1, le=20000)


@router.post("/workspaces/{ws}/ontology/library/{pack_id}")
def import_library_pack(pack_id: str, body: LibraryImportIn | None = None, ws: str = Depends(workspace),
                        s: Session = Depends(get_session), p: Principal = Depends(require("editor"))):
    """Download a standard ontology (following owl:imports), map it, and merge it into the workspace ontology."""
    from .ontology.library import import_pack

    body = body or LibraryImportIn()
    try:
        onto, rep, fr = import_pack(pack_id, max_classes=body.max_classes)
    except KeyError as e:
        raise HTTPException(404, f"unknown pack {pack_id}") from e
    except (OntologyImportError, ValueError) as e:
        raise HTTPException(422, str(e)) from e
    _, cur = onto_svc.get_active(s, ws)
    try:
        result = cur.merge(onto) if (body.mode == "merge" and cur.classes) else onto
    except ValueError as e:
        raise HTTPException(422, f"merge failed: {e}") from e
    report = {"pack": pack_id, "files": len(fr.files), "unresolved_imports": len(fr.unresolved),
              "classes": rep.classes, "relations": rep.relations, "datatype_properties": rep.datatype_properties,
              "generic_relations": rep.generic_relations, "warnings": rep.warnings[:20],
              "resulting_classes": len(result.classes), "resulting_relations": len(result.relations)}
    if body.dry_run:
        top = sorted(onto.classes, key=lambda c: -sum(1 for x in onto.classes if x.parent == c.name))[:20]
        return {"dry_run": True, "report": report, "sample_classes": [c.name for c in top],
                "sample_relations": [f"{r.domain} -{r.name}-> {r.range}" for r in onto.relations[:15]]}
    v = onto_svc.save_version(s, ws, result, p.sub, f"library {body.mode}: {pack_id}")
    return {"dry_run": False, "version": v, "report": report}


class ProposeIn(BaseModel):
    document_ids: list[str] = Field(default_factory=list)


@router.post("/workspaces/{ws}/ontology/propose", status_code=202)
def propose(body: ProposeIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
            p: Principal = Depends(require("editor"))):
    job = jobs.enqueue(s, ws, "propose_schema", {"document_ids": body.document_ids}, p.sub)
    return {"job_id": job.id}


class FamilyDecisionIn(BaseModel):
    """A reviewer's decision on one term family of an induce result (`families[].id`)."""

    id: str = Field(max_length=200)
    action: Literal["merge", "rename", "split"] = "merge"
    name: str | None = Field(None, max_length=100, description="rename: the new canonical name")
    members: list[str] = Field(default_factory=list, description="split: variants to apply separately (default all)")


class ApplyProposalIn(BaseModel):
    job_id: str
    classes: list[str] = Field(default_factory=list)
    relations: list[str] = Field(default_factory=list)
    families: list[FamilyDecisionIn] = Field(default_factory=list, description="Per-family decisions: merge (default) "
                                             "/ rename / split; a family that matches an existing term adds aliases")


@router.post("/workspaces/{ws}/ontology/apply-proposal")
def apply_proposal(body: ApplyProposalIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
                   p: Principal = Depends(require("editor"))):
    job = s.get(Job, body.job_id)
    if not job or job.workspace_id != ws or job.kind not in ("propose_schema", "induce_ontology") \
            or job.status != "done":
        raise HTTPException(404, "completed proposal job not found")
    _, cur = onto_svc.get_active(s, ws)
    try:
        prop = apply_selection(cur, job.result, body.classes, body.relations,
                               [d.model_dump() for d in body.families])
    except ValueError as e:
        raise HTTPException(422, f"selection does not form a valid ontology: {e}") from e
    return {"version": onto_svc.save_version(s, ws, prop, p.sub, f"applied proposal {body.job_id}")}


# ── documents ────────────────────────────────────────────────────────────────
def _ingest(s: Session, ws: str, filename: str, content_type: str, data: bytes, actor: str,
            extract: bool) -> dict[str, Any]:
    try:
        return ingest_bytes(s, ws, filename, data, actor, content_type=content_type, extract=extract)
    except IngestError as e:
        raise HTTPException(e.status, str(e)) from e


@router.post("/workspaces/{ws}/documents", status_code=201)
async def upload_document(file: UploadFile = File(...), extract: bool = Form(True),
                          ws: str = Depends(workspace), s: Session = Depends(get_session),
                          p: Principal = Depends(require("editor"))):
    data = await file.read()
    name = file.filename or "upload.txt"
    if name.lower().endswith(".zip"):
        # a documentation package (DITA maps + topics, or a bundle of PDFs): unpack into the inbox, ingest as a job
        import uuid as _uuid

        from .pipeline.documents import safe_extract_zip

        st = get_settings()
        if len(data) > st.max_upload_mb * 4 * 1024 * 1024:
            raise HTTPException(413, f"zip exceeds {st.max_upload_mb * 4} MB; put large packages in the inbox folder")
        sub = f"_uploads/{_uuid.uuid4().hex[:12]}"
        dest = Path(st.inbox_dir) / sub
        dest.mkdir(parents=True, exist_ok=True)
        try:
            n = safe_extract_zip(data, dest)
        except IngestError as e:
            raise HTTPException(e.status, str(e)) from e
        job = jobs.enqueue(s, ws, "ingest_folder", {"path": sub, "extract": extract}, p.sub)
        audit(s, ws, p.sub, "document.upload_zip", "job", job.id, filename=name, files=n)
        return {"job_id": job.id, "zip": True, "files": n, "duplicate": False}
    return _ingest(s, ws, name, file.content_type or "", data, p.sub, extract)


class TextDocIn(BaseModel):
    title: str = "pasted.txt"
    text: str
    extract: bool = True


@router.post("/workspaces/{ws}/documents/text", status_code=201)
def upload_text(body: TextDocIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
                p: Principal = Depends(require("editor"))):
    name = body.title if "." in body.title else body.title + ".txt"
    return _ingest(s, ws, name, "text/plain", body.text.encode(), p.sub, body.extract)


@router.get("/workspaces/{ws}/documents")
def list_documents(ws: str = Depends(workspace), s: Session = Depends(get_session),
                   _: Principal = Depends(require("viewer"))):
    rows = s.scalars(select(Document).where(Document.workspace_id == ws).order_by(Document.created_at.desc())).all()
    return [{"id": d.id, "filename": d.filename, "status": d.status, "error": d.error, "chunks": d.n_chunks,
             "created_at": d.created_at, "created_by": d.created_by} for d in rows]


@router.post("/workspaces/{ws}/documents/{doc_id}/extract", status_code=202)
def reextract(doc_id: str, ws: str = Depends(workspace), s: Session = Depends(get_session),
              p: Principal = Depends(require("editor"))):
    doc = s.get(Document, doc_id)
    if not doc or doc.workspace_id != ws:
        raise HTTPException(404, "document not found")
    doc.status = "queued"
    return {"job_id": jobs.enqueue(s, ws, "extract_document", {"document_id": doc_id}, p.sub).id}


# ── bulk / automatic building ───────────────────────────────────────────────
class InboxIn(BaseModel):
    path: str = ""
    recursive: bool = True
    extract: bool = True
    auto_approve_threshold: float | None = Field(default=None, ge=0, le=1)


@router.get("/inbox")
def list_inbox(_: Principal = Depends(require("editor"))):
    """Folders available for bulk ingestion (the server-side inbox, e.g. ./data/inbox mounted in Docker)."""
    from .pipeline.documents import iter_files

    try:
        root = jobs.inbox_path("")
    except ValueError as e:
        return {"inbox": get_settings().inbox_dir, "exists": False, "error": str(e), "folders": []}
    folders = [{"path": "", "files": len(iter_files(root))}]
    for d in sorted(p for p in root.rglob("*") if p.is_dir())[:200]:
        folders.append({"path": str(d.relative_to(root)), "files": len(iter_files(d))})
    return {"inbox": str(root), "exists": True, "folders": folders}


@router.post("/workspaces/{ws}/documents/inbox", status_code=202)
def ingest_inbox(body: InboxIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
                 p: Principal = Depends(require("editor"))):
    try:
        jobs.inbox_path(body.path)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    return {"job_id": jobs.enqueue(s, ws, "ingest_folder", body.model_dump(), p.sub).id}


def _clean_questions(v: list[str]) -> list[str]:
    return list(dict.fromkeys(q.strip()[:300] for q in v if isinstance(q, str) and q.strip()))[:2000]


class ReconcileParams(BaseModel):
    reconcile: bool = Field(True, description="Group spelling variants of the same term across sources into "
                            "term families (canonical name + aliases) and match them to the existing ontology")
    similarity_threshold: float | None = Field(None, ge=0.5, le=1.0, description="Merge threshold; default 0.88 "
                                               "(embeddings) or 0.90 (string similarity when no embedding model)")
    glossary: dict[str, str] = Field(default_factory=dict, description='Abbreviations / synonyms, e.g. {"ECO": '
                                     '"Engineering change order"}; on top of GB_INDUCE_GLOSSARY_FILE')
    adjudicate: int = Field(0, ge=0, le=50, description="Max LLM calls to decide borderline pairs (0 = off)")

    @field_validator("glossary")
    @classmethod
    def _g(cls, v: dict[str, str]) -> dict[str, str]:
        if len(v) > 2000:
            raise ValueError("glossary: at most 2000 entries")
        return {k.strip()[:100]: str(x).strip()[:200] for k, x in v.items() if k.strip() and str(x).strip()}


class InduceIn(ReconcileParams):
    rounds: int = Field(8, ge=1, le=50)
    chunks_per_round: int = Field(6, ge=1, le=20)
    min_support: int = Field(2, ge=1, le=50)
    document_ids: list[str] = Field(default_factory=list)
    auto_apply: bool = False
    seed: int | None = None
    questions: list[str] = Field(default_factory=list, description="Real user questions (e.g. from search logs) "
                                 "that guide which concepts the ontology must cover; up to 2000, 300 chars each")

    @field_validator("questions")
    @classmethod
    def _q(cls, v: list[str]) -> list[str]:
        return _clean_questions(v)


@router.post("/workspaces/{ws}/ontology/induce", status_code=202)
def induce(body: InduceIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
           p: Principal = Depends(require("editor"))):
    """Learn an ontology from the whole corpus (multi-round consensus). Review the result or auto-apply."""
    return {"job_id": jobs.enqueue(s, ws, "induce_ontology", body.model_dump(), p.sub).id}


class AutobuildIn(ReconcileParams):
    path: str | None = Field(None, description="Inbox sub-folder to ingest first; null = use documents already uploaded")
    recursive: bool = True
    induce: bool = True
    rounds: int = Field(10, ge=1, le=50)
    chunks_per_round: int = Field(6, ge=1, le=20)
    min_support: int = Field(2, ge=1, le=50)
    auto_apply_ontology: bool = True
    auto_approve_threshold: float | None = Field(0.9, ge=0, le=1)
    questions: list[str] = Field(default_factory=list, description="User questions guiding induction")

    @field_validator("questions")
    @classmethod
    def _q(cls, v: list[str]) -> list[str]:
        return _clean_questions(v)


@router.post("/workspaces/{ws}/autobuild", status_code=202)
def autobuild(body: AutobuildIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
              p: Principal = Depends(require("editor"))):
    """Unattended: ingest folder -> induce + apply ontology -> extract everything -> auto-approve high-confidence,
    verified facts (the rest wait in Review)."""
    if body.path is not None:
        try:
            jobs.inbox_path(body.path)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
    return {"job_id": jobs.enqueue(s, ws, "autobuild", body.model_dump(), p.sub).id}


@router.get("/workspaces/{ws}/progress")
def progress(ws: str = Depends(workspace), s: Session = Depends(get_session),
             _: Principal = Depends(require("viewer"))):
    """Bulk-run dashboard: documents/jobs by status, review backlog and an ETA from measured LLM latency."""
    docs = dict(s.execute(select(Document.status, func.count()).where(Document.workspace_id == ws)
                          .group_by(Document.status)).all())
    job_counts = dict(s.execute(select(Job.status, func.count()).where(Job.workspace_id == ws)
                                .group_by(Job.status)).all())
    cands = dict(s.execute(select(Candidate.status, func.count()).where(Candidate.workspace_id == ws)
                           .group_by(Candidate.status)).all())
    auto = s.scalar(select(func.count()).select_from(Candidate).where(
        Candidate.workspace_id == ws, Candidate.reviewer == "system:auto"))
    pending_chunks = s.scalar(select(func.coalesce(func.sum(Document.n_chunks), 0)).where(
        Document.workspace_id == ws, Document.status.in_(["queued", "processing"]))) or 0
    lat = s.scalars(select(LlmCall.latency_ms).where(LlmCall.workspace_id == ws, LlmCall.purpose == "extract",
                                                     LlmCall.ok.is_(True))
                    .order_by(LlmCall.created_at.desc()).limit(50)).all()
    workers = s.scalar(select(func.count(func.distinct(Job.worker))).where(Job.status == "running")) or 1
    avg_ms = sum(lat) / len(lat) if lat else None
    return {
        "documents": docs, "jobs": job_counts, "candidates": cands, "auto_approved": auto,
        "pending_chunks": pending_chunks, "avg_chunk_seconds": round(avg_ms / 1000, 1) if avg_ms else None,
        "active_workers": workers,
        "eta_minutes": round(pending_chunks * avg_ms / 1000 / workers / 60, 1) if avg_ms else None,
    }


@router.get("/workspaces/{ws}/jobs")
def list_jobs(ws: str = Depends(workspace), s: Session = Depends(get_session),
              _: Principal = Depends(require("viewer"))):
    rows = s.scalars(select(Job).where(Job.workspace_id == ws).order_by(Job.created_at.desc()).limit(50)).all()
    return [_job(j) for j in rows]


def _job(j: Job) -> dict[str, Any]:
    return {"id": j.id, "kind": j.kind, "status": j.status, "progress": j.progress, "params": j.params,
            "result": j.result, "error": j.error.split("\n")[0] if j.error else "", "created_at": j.created_at}


@router.get("/workspaces/{ws}/jobs/{job_id}")
def get_job(job_id: str, ws: str = Depends(workspace), s: Session = Depends(get_session),
            _: Principal = Depends(require("viewer"))):
    j = s.get(Job, job_id)
    if not j or j.workspace_id != ws:
        raise HTTPException(404, "job not found")
    return _job(j)


# ── candidates / review ──────────────────────────────────────────────────────
def _cand(c: Candidate, chunk: Chunk | None = None) -> dict[str, Any]:
    out = {"id": c.id, "kind": c.kind, "status": c.status, "payload": c.payload, "errors": c.errors,
           "confidence": c.confidence, "evidence": c.evidence, "evidence_verified": c.evidence_verified,
           "document_id": c.document_id, "entity_id": c.entity_id, "resolved_existing": c.resolved_existing,
           "reviewer": c.reviewer, "review_note": c.review_note, "reviewed_at": c.reviewed_at,
           "created_at": c.created_at}
    if chunk is not None:
        out["context"] = {"text": chunk.text, "page": chunk.page, "chunk_id": chunk.id}
    return out


@router.get("/workspaces/{ws}/candidates")
def list_candidates(
    ws: str = Depends(workspace), status: str | None = "pending", kind: str | None = None,
    document_id: str | None = None, min_confidence: float = 0.0, has_errors: bool | None = None,
    reviewer: str | None = None, sample: bool = False,
    limit: int = Query(100, le=500), offset: int = 0,
    s: Session = Depends(get_session), _: Principal = Depends(require("viewer")),
):
    q = select(Candidate).where(Candidate.workspace_id == ws, Candidate.confidence >= min_confidence)
    if status:
        q = q.where(Candidate.status == status)
    if kind:
        q = q.where(Candidate.kind == kind)
    if document_id:
        q = q.where(Candidate.document_id == document_id)
    if reviewer:
        q = q.where(Candidate.reviewer == reviewer)
    total = s.scalar(select(func.count()).select_from(q.subquery()))
    # sample=true returns a random sample, e.g. for QA spot-checks of auto-approved facts
    order = func.random() if sample else None
    q = q.order_by(order) if order is not None else q.order_by(Candidate.kind, Candidate.confidence.desc())
    rows = s.scalars(q.limit(limit).offset(offset)).all()
    items = [_cand(c) for c in rows]
    if has_errors is not None:
        items = [i for i in items if bool(i["errors"]) == has_errors]
    return {"total": total, "items": items}


def _get_cand(s: Session, ws: str, cid: str) -> Candidate:
    c = s.get(Candidate, cid)
    if not c or c.workspace_id != ws:
        raise HTTPException(404, "candidate not found")
    return c


@router.get("/workspaces/{ws}/candidates/{cid}")
def get_candidate(cid: str, ws: str = Depends(workspace), s: Session = Depends(get_session),
                  _: Principal = Depends(require("viewer"))):
    c = _get_cand(s, ws, cid)
    return _cand(c, s.get(Chunk, c.chunk_id) if c.chunk_id else None)


@router.patch("/workspaces/{ws}/candidates/{cid}")
def edit_candidate(cid: str, edits: dict[str, Any], ws: str = Depends(workspace),
                   s: Session = Depends(get_session), p: Principal = Depends(require("reviewer"))):
    c = _get_cand(s, ws, cid)
    _, onto = onto_svc.get_active(s, ws)
    try:
        apply_edits(s, onto, ws, c, edits)
    except ReviewError as e:
        raise HTTPException(e.status, str(e)) from e
    audit(s, ws, p.sub, "candidate.edit", c.kind, c.id, edits=edits)
    return _cand(c)


class ReviewIn(BaseModel):
    note: str = ""
    cascade: bool = False


@router.post("/workspaces/{ws}/candidates/{cid}/approve")
def approve_candidate(cid: str, body: ReviewIn | None = None, ws: str = Depends(workspace),
                      s: Session = Depends(get_session), store: GraphStore = Depends(store_dep),
                      p: Principal = Depends(require("reviewer"))):
    body = body or ReviewIn()
    c = _get_cand(s, ws, cid)
    _, onto = onto_svc.get_active(s, ws)
    try:
        approve(s, store, onto, ws, c, p.sub, cascade=body.cascade, note=body.note, llm=get_llm())
    except ReviewError as e:
        raise HTTPException(e.status, str(e)) from e
    return _cand(c)


@router.post("/workspaces/{ws}/candidates/{cid}/reject")
def reject_candidate(cid: str, body: ReviewIn | None = None, ws: str = Depends(workspace),
                     s: Session = Depends(get_session), p: Principal = Depends(require("reviewer"))):
    c = _get_cand(s, ws, cid)
    try:
        reject(s, ws, c, p.sub, (body or ReviewIn()).note)
    except ReviewError as e:
        raise HTTPException(e.status, str(e)) from e
    return _cand(c)


class BulkIn(BaseModel):
    ids: list[str] = Field(max_length=500)
    action: Literal["approve", "reject"]
    cascade: bool = True
    note: str = ""


@router.post("/workspaces/{ws}/candidates/bulk")
def bulk_review(body: BulkIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
                store: GraphStore = Depends(store_dep), p: Principal = Depends(require("reviewer"))):
    _, onto = onto_svc.get_active(s, ws)
    cands = [_get_cand(s, ws, i) for i in body.ids]
    cands.sort(key=lambda c: 0 if c.kind == "entity" else 1)  # entities before relations
    ok, failed = [], {}
    llm = get_llm()
    for c in cands:
        try:
            if body.action == "approve":
                approve(s, store, onto, ws, c, p.sub, cascade=body.cascade, note=body.note, llm=llm)
            else:
                reject(s, ws, c, p.sub, body.note)
            ok.append(c.id)
        except ReviewError as e:
            failed[c.id] = str(e)
    return {"ok": ok, "failed": failed}


# ── graph ────────────────────────────────────────────────────────────────────
@router.get("/workspaces/{ws}/graph/search")
def graph_search(q: str, k: int = Query(10, le=50), cls: str | None = None, ws: str = Depends(workspace),
                 s: Session = Depends(get_session), _: Principal = Depends(require("viewer"))):
    hits = search_entities(s, ws, q, k=k, classes=[cls] if cls else None, llm=get_llm())
    return [{"id": r.id, "name": r.name, "class_name": r.class_name, "aliases": r.aliases, "score": sc}
            for r, sc in hits]


@router.get("/workspaces/{ws}/graph/nodes/{node_id}")
def graph_node(node_id: str, ws: str = Depends(workspace), store: GraphStore = Depends(store_dep),
               _: Principal = Depends(require("viewer"))):
    n = store.get_node(ws, node_id)
    if not n:
        raise HTTPException(404, "node not found")
    return n


@router.get("/workspaces/{ws}/graph/neighborhood")
def graph_neighborhood(ids: str, depth: int = Query(1, ge=0, le=3), limit: int = Query(200, le=1000),
                       ws: str = Depends(workspace), store: GraphStore = Depends(store_dep),
                       _: Principal = Depends(require("viewer"))):
    return store.neighborhood(ws, [i for i in ids.split(",") if i], depth=depth, limit=limit)


@router.delete("/workspaces/{ws}/graph/nodes/{node_id}")
def graph_delete_node(node_id: str, ws: str = Depends(workspace), s: Session = Depends(get_session),
                      store: GraphStore = Depends(store_dep), p: Principal = Depends(require("admin"))):
    if not store.delete_node(ws, node_id):
        raise HTTPException(404, "node not found")
    row = s.get(EntityIndex, node_id)
    if row:
        s.delete(row)
    audit(s, ws, p.sub, "graph.delete_node", "node", node_id)
    return {"deleted": node_id}


@router.post("/workspaces/{ws}/graph/rebuild", status_code=202)
def graph_rebuild(clear: bool = False, ws: str = Depends(workspace), s: Session = Depends(get_session),
                  p: Principal = Depends(require("admin"))):
    """Replay all approved facts into the graph (after a lost graph volume, or when moving to Neptune / another cloud)."""
    return {"job_id": jobs.enqueue(s, ws, "rebuild_graph", {"clear": clear}, p.sub).id}


@router.get("/workspaces/{ws}/graph/overview")
def graph_overview(ws: str = Depends(workspace), s: Session = Depends(get_session),
                   store: GraphStore = Depends(store_dep), _: Principal = Depends(require("viewer"))):
    """Class-level map of the whole graph: one node per class (entity count), one edge per relation type (edge
    count, drawn between its ontology domain and range). Cheap at any size: two group-by counts."""
    _, onto = onto_svc.get_active(s, ws)
    st = store.stats(ws)
    by_class, by_rel = st.get("by_class", {}), st.get("by_relation", {})
    edges = [{"relation": r.name, "source": r.domain, "target": r.range, "count": int(by_rel[r.name]),
              "view": r.view} for r in onto.relations if by_rel.get(r.name)]
    used = {c for c, n in by_class.items() if n} | {x for e in edges for x in (e["source"], e["target"])}
    # relations declared on a parent class (e.g. Topic) while the entities sit in subclasses (Task, Concept):
    # link each used subclass to its used ancestor so the overview stays connected
    for c in onto.classes:
        if c.name in used and by_class.get(c.name):
            for anc in onto.ancestors(c.name)[1:]:
                if anc in used:
                    edges.append({"relation": "subClassOf", "source": c.name, "target": anc,
                                  "count": int(by_class[c.name]), "view": "semantic"})
                    break
    nodes = [{"class_name": c.name, "label": c.label or c.name, "count": int(by_class.get(c.name, 0)),
              "parent": c.parent} for c in onto.classes if c.name in used]
    known = {c.name for c in onto.classes}
    nodes += [{"class_name": c, "label": c, "count": int(n), "parent": None}
              for c, n in by_class.items() if n and c not in known]       # classes no longer in the ontology
    return {"nodes": nodes, "edges": edges, "total_nodes": st.get("nodes", 0), "total_edges": st.get("edges", 0)}


@router.get("/workspaces/{ws}/graph/skeleton")
def graph_skeleton(classes: str = "", limit: int = Query(20000, ge=1, le=100000), neighbors: bool = False,
                   ws: str = Depends(workspace), store: GraphStore = Depends(store_dep),
                   _: Principal = Depends(require("viewer"))):
    """Ids, names, classes and edges only (no properties) for the large-graph canvas."""
    return store.skeleton(ws, [c for c in classes.split(",") if c.strip()], limit=limit, neighbors=neighbors)


@router.get("/workspaces/{ws}/graph/export")
def graph_export(format: Literal["json", "ttl"] = "json", limit: int = Query(5000, le=50000),
                 ws: str = Depends(workspace), s: Session = Depends(get_session),
                 store: GraphStore = Depends(store_dep), _: Principal = Depends(require("viewer"))):
    sub = store.export(ws, limit)
    if format == "json":
        return sub
    _, onto = onto_svc.get_active(s, ws)
    g = instances_to_rdf(onto, [n.model_dump() for n in sub.nodes],
                         [e.model_dump() for e in sub.edges])
    return PlainTextResponse(g.serialize(format="turtle"), media_type="text/turtle")


@router.get("/workspaces/{ws}/export/okf/summary")
def export_okf_summary(product: str | None = None, version: str | None = None,
                       limit: int = Query(50000, le=500000), ws: str = Depends(workspace),
                       s: Session = Depends(get_session), store: GraphStore = Depends(store_dep),
                       _: Principal = Depends(require("viewer"))):
    """Counts for an OKF export (and the product/version scopes to pick from), without building it."""
    from .ontology.okf import summary

    _, onto = onto_svc.get_active(s, ws)
    return summary(s, store, onto, ws, product=product or None, version=version or None, limit=limit)


@router.get("/workspaces/{ws}/export/okf")
def export_okf(product: str | None = None, version: str | None = None, limit: int = Query(50000, le=500000),
               ws: str = Depends(workspace), s: Session = Depends(get_session),
               store: GraphStore = Depends(store_dep), p: Principal = Depends(require("viewer"))):
    """Open Knowledge Format (OKF v0.2) bundle as a zip: one Markdown page per class, relation and entity."""
    from .ontology.okf import build_bundle, to_zip

    v, onto = onto_svc.get_active(s, ws)
    files = build_bundle(s, store, onto, ws, product=product, version=version, limit=limit, ontology_version=v)
    scope = "-".join(x for x in (product, version) if x)
    name = f"{ws}{'-' + scope if scope else ''}-okf"
    audit(s, ws, p.sub, "export.okf", "", "", product=product or "", version=version or "", files=len(files))
    return Response(to_zip(files, re.sub(r"[^A-Za-z0-9_.-]+", "-", name)), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{re.sub(r"[^A-Za-z0-9_.-]+", "-", name)}.zip"'})


@router.post("/workspaces/{ws}/export/okf/blob")
def export_okf_blob(product: str | None = None, version: str | None = None, limit: int = Query(50000, le=500000),
                    ws: str = Depends(workspace), s: Session = Depends(get_session),
                    store: GraphStore = Depends(store_dep), p: Principal = Depends(require("editor"))):
    """Build the OKF bundle and store it in Azure Blob Storage (managed identity; Azurite locally)."""
    from . import blobstore
    from .ontology.okf import build_bundle, to_zip

    if not blobstore.enabled():
        raise HTTPException(503, "blob storage not configured (GB_BLOB_ACCOUNT_URL or GB_BLOB_CONNECTION_STRING)")
    v, onto = onto_svc.get_active(s, ws)
    files = build_bundle(s, store, onto, ws, product=product, version=version, limit=limit, ontology_version=v)
    scope = "-".join(x for x in (product, version) if x)
    base = re.sub(r"[^A-Za-z0-9_.-]+", "-", f"{ws}{'-' + scope if scope else ''}-okf")
    name = blobstore.safe_name("okf", ws, f"{base}-{blobstore.stamp()}.zip")
    try:
        out = blobstore.upload(name, to_zip(files, base), "application/zip")
    except blobstore.BlobError as e:
        raise HTTPException(503, str(e)) from e
    audit(s, ws, p.sub, "export.okf.blob", "", name, product=product or "", version=version or "", files=len(files))
    return {**out, "files": len(files)}


# ── chat & query ─────────────────────────────────────────────────────────────
class QuestionIn(BaseModel):
    question: str = Field(min_length=2, max_length=2000)


@router.post("/workspaces/{ws}/chat")
def chat(body: QuestionIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
         store: GraphStore = Depends(store_dep), p: Principal = Depends(require("viewer"))):
    _, onto = onto_svc.get_active(s, ws)
    ans = answer_question(s, store, onto, get_llm(), ws, body.question)
    audit(s, ws, p.sub, "chat.ask", "", "", question=body.question[:500], facts=len(ans.facts))
    return ans


@router.post("/workspaces/{ws}/query")
def nl_query(body: QuestionIn, ws: str = Depends(workspace), s: Session = Depends(get_session),
             store: GraphStore = Depends(store_dep), _: Principal = Depends(require("viewer"))):
    _, onto = onto_svc.get_active(s, ws)
    try:
        draft, plan, sub = natural_language_query(store, onto, get_llm(), ws, body.question)
    except PlanError as e:
        raise HTTPException(422, f"could not build a valid query: {e}") from e
    return {"draft": draft, "plan": plan, "result": sub}


@router.post("/workspaces/{ws}/query/plan")
def plan_query(draft: QueryPlanDraft, ws: str = Depends(workspace), s: Session = Depends(get_session),
               store: GraphStore = Depends(store_dep), _: Principal = Depends(require("viewer"))):
    _, onto = onto_svc.get_active(s, ws)
    try:
        plan = compile_plan(onto, draft)
    except PlanError as e:
        raise HTTPException(422, str(e)) from e
    return {"plan": plan, "result": store.execute_plan(ws, plan)}


# ── build monitor agent ─────────────────────────────────────────────────────
def _alert(a: Alert) -> dict[str, Any]:
    return {"id": a.id, "kind": a.kind, "severity": a.severity, "title": a.title, "detail": a.detail,
            "diagnosis": a.diagnosis, "suggestion": a.suggestion, "auto_action": a.auto_action, "status": a.status,
            "count": a.count, "first_seen": a.first_seen, "last_seen": a.last_seen, "resolved_at": a.resolved_at}


@router.get("/workspaces/{ws}/alerts")
def list_alerts(status: Literal["open", "active", "resolved", "all"] = "active", limit: int = Query(100, le=500),
                ws: str = Depends(workspace), s: Session = Depends(get_session),
                _: Principal = Depends(require("viewer"))):
    q = select(Alert).where(Alert.workspace_id == ws)
    if status == "active":
        q = q.where(Alert.status != "resolved")
    elif status != "all":
        q = q.where(Alert.status == status)
    rows = s.scalars(q.order_by(Alert.last_seen.desc()).limit(limit)).all()
    order = {"critical": 0, "warning": 1, "info": 2}
    rows = sorted(rows, key=lambda a: (a.status == "resolved", order.get(a.severity, 3)))
    return {"alerts": [_alert(a) for a in rows], "auto_approve_paused": get_flag(s, ws, "auto_approve_paused")}


@router.post("/workspaces/{ws}/alerts/{alert_id}/{action}")
def alert_action(alert_id: str, action: Literal["ack", "resolve"], ws: str = Depends(workspace),
                 s: Session = Depends(get_session), p: Principal = Depends(require("reviewer"))):
    a = s.get(Alert, alert_id)
    if not a or a.workspace_id != ws:
        raise HTTPException(404, "alert not found")
    a.status = "acknowledged" if action == "ack" else "resolved"
    if action == "resolve":
        a.resolved_at = now()
    audit(s, ws, p.sub, f"alert.{action}", a.kind, a.id)
    return _alert(a)


@router.post("/workspaces/{ws}/monitor/run")
def monitor_run(ws: str = Depends(workspace), _: Principal = Depends(require("viewer"))):
    """Run the build monitor for this workspace now (it also runs automatically every GB_MONITOR_INTERVAL_S)."""
    from . import monitor

    return monitor.run_workspace(ws, endpoint_findings=monitor.check_llm_endpoint())


@router.post("/workspaces/{ws}/monitor/resume-auto-approve")
def resume_auto_approve(ws: str = Depends(workspace), s: Session = Depends(get_session),
                        p: Principal = Depends(require("editor"))):
    set_flag(s, ws, "auto_approve_paused", None)
    audit(s, ws, p.sub, "monitor.resume_auto_approve", "workspace", ws)
    return {"auto_approve_paused": None}


@router.post("/workspaces/{ws}/ontology/versions/{version}/restore")
def restore_ontology_version(version: int, ws: str = Depends(workspace), s: Session = Depends(get_session),
                             p: Principal = Depends(require("editor"))):
    old = onto_svc.get_version(s, ws, version)
    if old is None:
        raise HTTPException(404, "version not found")
    return {"version": onto_svc.save_version(s, ws, old, p.sub, f"restored v{version}")}


# ── audit & usage ────────────────────────────────────────────────────────────
@router.get("/workspaces/{ws}/audit")
def get_audit(limit: int = Query(100, le=1000), action: str | None = None, ws: str = Depends(workspace),
              s: Session = Depends(get_session), _: Principal = Depends(require("admin"))):
    q = select(AuditEvent).where(AuditEvent.workspace_id == ws)
    if action:
        q = q.where(AuditEvent.action == action)
    rows = s.scalars(q.order_by(AuditEvent.id.desc()).limit(limit)).all()
    return [{"id": r.id, "actor": r.actor, "action": r.action, "target_type": r.target_type,
             "target_id": r.target_id, "details": r.details, "created_at": r.created_at} for r in rows]


@router.get("/workspaces/{ws}/usage")
def usage(ws: str = Depends(workspace), s: Session = Depends(get_session),
          _: Principal = Depends(require("viewer"))):
    rows = s.execute(select(LlmCall.purpose, func.count(), func.sum(LlmCall.input_tokens),
                            func.sum(LlmCall.output_tokens), func.avg(LlmCall.latency_ms))
                     .where(LlmCall.workspace_id == ws).group_by(LlmCall.purpose)).all()
    return [{"purpose": r[0], "calls": r[1], "input_tokens": r[2] or 0, "output_tokens": r[3] or 0,
             "avg_latency_ms": round(r[4] or 0)} for r in rows]
