"""Admin console API: connect indexes, map fields, check, run, evaluate, schedule and integrate, from the UI.

Contract: docs/admin-api.md. Every route needs the admin role; every change goes to the audit log. Secrets are
never returned or accepted: they stay in Key Vault / environment variables.
"""

from __future__ import annotations

import json
from collections import Counter
from importlib import resources
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse, Response
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import http_retry
from .auth import Principal, require
from .config import get_settings
from .db import AdminCheck, EntityIndex, ExternalChunk, Job, RagConfig, audit, get_session, now
from .rag.sources import SourceDef, SourcesFile

router = APIRouter(prefix="/api/admin", tags=["admin"])
admin = require("admin")


# ── helpers ──────────────────────────────────────────────────────────────────
def _active(s: Session) -> tuple[RagConfig | None, SourcesFile | None, str]:
    row = s.scalars(select(RagConfig).order_by(RagConfig.version.desc()).limit(1)).first()
    if row is not None:
        return row, SourcesFile(**row.body), "db"
    try:
        from .rag.sources import load_sources

        return None, load_sources(get_settings().rag_sources_file), "file"
    except FileNotFoundError:
        return None, None, "none"
    except ValueError:
        return None, None, "none"


def _dump(cfg: SourcesFile) -> dict[str, Any]:
    return json.loads(cfg.model_dump_json(by_alias=True, exclude_none=True))


def _validate(body: dict[str, Any]) -> SourcesFile:
    try:
        cfg = SourcesFile(**body)
    except ValidationError as e:
        msgs = [f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors()[:5]]
        raise HTTPException(422, "invalid catalog: " + "; ".join(msgs)) from e
    except ValueError as e:
        raise HTTPException(422, f"invalid catalog: {e}") from e
    names = [x.name for x in cfg.indexes]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        raise HTTPException(422, f"duplicate index names: {', '.join(dup)}")
    return cfg


def _save(s: Session, cfg: SourcesFile, actor: str, note: str) -> int:
    row = RagConfig(body=_dump(cfg), note=note[:300], created_by=actor)
    s.add(row)
    s.flush()
    audit(s, "", actor, "admin.config_save", "rag_config", str(row.version), note=note[:200],
          indexes=len(cfg.indexes))
    return row.version


def _eval_set(s: Session) -> dict[str, Any] | None:
    row = s.get(AdminCheck, ("evalset", "*"))
    return dict(row.detail) if row else None


def _run_gate(s: Session, candidate: SourcesFile) -> dict[str, Any] | None:
    st = get_settings()
    if st.change_gate == "off":
        return None
    _, current, _ = _active(s)
    es = _eval_set(s)
    if current is None:
        return {"pass": None, "skipped": "first catalog version: nothing to compare with"}
    if not es or not es.get("items"):
        return {"pass": None, "skipped": "no regression set saved (Evaluate tab: save one to check every change)"}
    from .graph import get_graph_store
    from .llm import get_llm
    from .rag.evaluate import EvalItem
    from .rag.gate import gate_check

    try:
        return gate_check(s, get_graph_store(), get_llm(), current, candidate,
                          [EvalItem(**x) for x in es["items"]], k=int(es.get("k", 8)), sample=st.gate_sample,
                          tolerance=st.gate_tolerance, max_lost=st.gate_max_lost)
    except Exception as e:  # a check that can't run must not block the fix for what broke it
        return {"pass": None, "error": f"regression check could not run: {type(e).__name__}: {str(e)[:200]}"}


def _gated(s: Session, cfg: SourcesFile, actor: str, note: str, force: bool) -> dict[str, Any]:
    gate = _run_gate(s, cfg)
    failed = bool(gate) and gate.get("pass") is False
    if failed and get_settings().change_gate == "block" and not force:
        raise HTTPException(409, {"message": "Blocked by the regression check: " + "; ".join(gate["reasons"]) +
                                  ". Fix the change, or save anyway with force.", "gate": gate})
    version = _save(s, cfg, actor, note + (" (saved despite failed regression check)" if failed else ""))
    if failed:
        audit(s, "", actor, "admin.gate_failed", "rag_config", str(version), forced=force,
              reasons="; ".join(gate["reasons"]))
    return {"version": version, "gate": gate}


def record_check(s: Session, kind: str, target: str, status: str, detail: dict[str, Any], actor: str) -> None:
    row = s.get(AdminCheck, (kind, target)) or AdminCheck(kind=kind, target=target)
    row.status, row.detail, row.actor, row.at = status, detail, actor, now()
    s.add(row)


def _current(s: Session) -> SourcesFile:
    _, cfg, _ = _active(s)
    if cfg is None:
        raise HTTPException(404, "no index catalog yet: add a connection first")
    return cfg


# ── catalog ──────────────────────────────────────────────────────────────────
@router.get("/rag/config")
def get_config(s: Session = Depends(get_session), _: Principal = Depends(admin)):
    row, cfg, source = _active(s)
    return {"source": source, "version": row.version if row else None,
            "updated_at": row.created_at if row else None, "updated_by": row.created_by if row else None,
            "config": _dump(cfg) if cfg else _dump(SourcesFile())}


class ConfigIn(BaseModel):
    config: dict[str, Any]
    note: str = ""


@router.put("/rag/config")
def put_config(body: ConfigIn, force: bool = False, s: Session = Depends(get_session), p: Principal = Depends(admin)):
    return _gated(s, _validate(body.config), p.sub, body.note or "edited in the console", force)


@router.get("/rag/config/versions")
def versions(s: Session = Depends(get_session), _: Principal = Depends(admin)):
    rows = s.scalars(select(RagConfig).order_by(RagConfig.version.desc()).limit(100)).all()
    return [{"version": r.version, "created_at": r.created_at, "created_by": r.created_by, "note": r.note,
             "indexes": len((r.body or {}).get("indexes", []))} for r in rows]


class RestoreIn(BaseModel):
    version: int


@router.post("/rag/config/restore")
def restore(body: RestoreIn, force: bool = False, s: Session = Depends(get_session), p: Principal = Depends(admin)):
    old = s.get(RagConfig, body.version)
    if old is None:
        raise HTTPException(404, f"version {body.version} not found")
    return _gated(s, _validate(dict(old.body)), p.sub, f"restored version {body.version}", force)


@router.get("/rag/config/yaml")
def export_yaml(s: Session = Depends(get_session), _: Principal = Depends(admin)):
    import yaml

    text = "# GraphBuilder index catalog (rag-sources.yaml), exported from the admin console. No secrets.\n" + \
        yaml.safe_dump(_dump(_current(s)), sort_keys=False, allow_unicode=True)
    return PlainTextResponse(text, media_type="text/yaml",
                             headers={"Content-Disposition": 'attachment; filename="rag-sources.yaml"'})


class YamlIn(BaseModel):
    yaml: str = Field(min_length=1, max_length=2_000_000)
    note: str = ""


@router.post("/rag/config/yaml")
def import_yaml(body: YamlIn, force: bool = False, s: Session = Depends(get_session), p: Principal = Depends(admin)):
    import yaml

    try:
        data = yaml.safe_load(body.yaml) or {}
    except yaml.YAMLError as e:
        raise HTTPException(422, f"not valid YAML: {str(e).splitlines()[0]}") from e
    if not isinstance(data, dict):
        raise HTTPException(422, "the YAML must be a mapping (endpoint:, fields:, indexes: ...)")
    return _gated(s, _validate(data), p.sub, body.note or "imported YAML", force)


@router.put("/rag/indexes/{name}")
def put_index(name: str, body: dict[str, Any], force: bool = False, s: Session = Depends(get_session),
              p: Principal = Depends(admin)):
    row, cfg, _ = _active(s)
    cfg = cfg or SourcesFile()
    try:
        entry = SourceDef(**{**body, "name": body.get("name") or name})
    except (ValidationError, ValueError) as e:
        raise HTTPException(422, f"invalid index entry: {str(e).splitlines()[0]}") from e
    data = _dump(cfg)
    idx = [x for x in data.get("indexes", []) if SourceDef(**x).name != name]
    idx.append(json.loads(entry.model_dump_json(by_alias=True, exclude_defaults=True)) | {"name": entry.name})
    data["indexes"] = idx
    verb = "updated" if any(x.name == name for x in cfg.indexes) else "added"
    return _gated(s, _validate(data), p.sub, f"{verb} index {entry.name}", force)


@router.delete("/rag/indexes/{name}")
def delete_index(name: str, force: bool = False, s: Session = Depends(get_session), p: Principal = Depends(admin)):
    cfg = _current(s)
    if not any(x.name == name for x in cfg.indexes):
        raise HTTPException(404, f"index '{name}' is not in the catalog")
    data = _dump(cfg)
    data["indexes"] = [x for x in data["indexes"] if SourceDef(**x).name != name]
    return _gated(s, _validate(data), p.sub, f"removed index {name}", force)


# ── connection test ──────────────────────────────────────────────────────────
class TestIn(BaseModel):
    index: str = ""
    source: str = ""                     # an index already in the catalog (its endpoint / filter are used)
    endpoint: str = ""


def _hint(code: int | None, err: str = "") -> str:
    if code in (401, 403):
        return ("Access denied. Give the GraphBuilder managed identity the 'Search Index Data Reader' role on the "
                "search service (Terraform variable ai_search_service_id does this), or set an API key in Key Vault.")
    if code == 404:
        return "Index not found. Check the index (or alias) name and the search service endpoint."
    if err:
        return ("Can't reach the search service. Check the endpoint (https://<service>.search.windows.net) and that "
                "GraphBuilder's network can reach it (private endpoint / firewall).")
    return ""


def connection_check(cfg: SourcesFile, src: SourceDef, client: httpx.Client | None = None) -> dict[str, Any]:
    from .rag.preflight import _azure_headers

    out: dict[str, Any] = {"ok": False, "auth": "", "count": None, "fields": [], "vector_fields": [],
                           "semantic_configs": [], "warnings": [], "error": "", "hint": ""}
    if src.jsonl:
        from pathlib import Path

        p = Path(src.jsonl)
        if not p.exists():
            return out | {"error": f"file not found: {p}", "hint": "Check the JSONL path."}
        lines = [x for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
        first = json.loads(lines[0]) if lines else {}
        return out | {"ok": True, "auth": "file", "count": len(lines),
                      "fields": [{"name": k, "type": type(v).__name__} for k, v in first.items()]}
    if not src.index:
        return out | {"error": "only Azure AI Search and JSONL sources can be tested here"}
    endpoint = (src.endpoint or cfg.endpoint).rstrip("/")
    if not endpoint:
        return out | {"error": "no search service endpoint", "hint": "Set the search service endpoint first."}
    import os

    out["auth"] = "api key" if cfg.api_key_env and os.environ.get(cfg.api_key_env) else "managed identity"
    try:
        headers = _azure_headers(cfg)
    except Exception as e:  # no managed identity / az login available
        return out | {"error": f"no credentials: {type(e).__name__}",
                      "hint": "GraphBuilder has no identity to sign in with. In Azure this is the app's managed "
                              "identity (AZURE_CLIENT_ID); locally run 'az login' or set an API key in Key Vault."}
    http = client or http_retry.shared_client(30)
    params = {"api-version": cfg.api_version}
    try:
        d = http_retry.request(lambda: http.get(f"{endpoint}/indexes/{src.index}", params=params, headers=headers),
                               attempts=2, what="index definition")
        if d.status_code == 200:
            js = d.json()
            for f in js.get("fields", []):
                out["fields"].append({k: f.get(k) for k in ("name", "type", "key", "retrievable", "filterable",
                                                            "sortable", "facetable", "searchable", "dimensions")})
                if f.get("dimensions"):
                    out["vector_fields"].append(f["name"])
            sem = (js.get("semantic") or {}).get("configurations") or []
            out["semantic_configs"] = [c.get("name") for c in sem if c.get("name")]
        elif d.status_code == 404:
            return out | {"error": f"index '{src.index}' not found", "hint": _hint(404)}
        elif d.status_code not in (401, 403):
            out["warnings"].append(f"can't read the index definition ({d.status_code}); field list unavailable")
        else:
            out["warnings"].append("can read documents but not the index definition: grant 'Reader' on the search "
                                   "service to see the field list")
        body: dict[str, Any] = {"search": "*", "top": 0, "count": True}
        if src.filter:
            body["filter"] = src.filter
        r = http_retry.post(http, f"{endpoint}/indexes/{src.index}/docs/search", attempts=2, what="count",
                            params=params, json=body, headers=headers)
        if r.status_code >= 400:
            return out | {"error": f"query failed ({r.status_code})", "hint": _hint(r.status_code)}
        out["count"] = r.json().get("@odata.count")
    except httpx.HTTPError as e:
        return out | {"error": type(e).__name__, "hint": _hint(None, str(e))}
    names = {f["name"]: f for f in out["fields"]}
    f = src.fields or cfg.fields
    order_by = src.order_by if src.order_by is not None else cfg.order_by
    if names:
        missing = [x for x in f.select() if x not in names]
        if missing:
            out["warnings"].append(f"mapped fields not in this index: {', '.join(missing)}")
        if order_by and order_by in names and not names[order_by].get("sortable"):
            out["warnings"].append(f"{order_by} is not sortable: syncs stop at 100,000 chunks until it is "
                                   "(ask the index owners; needs an index rebuild)")
        if src.vector_field and src.vector_field not in names:
            out["warnings"].append(f"vector field '{src.vector_field}' not in the index")
    if not order_by and isinstance(out["count"], int) and out["count"] > 100_000:
        out["warnings"].append("more than 100,000 chunks: set 'Page by field' (order_by) to a sortable field")
    out["ok"] = True
    return out


@router.post("/rag/test-connection")
def rag_test_connection(body: TestIn, s: Session = Depends(get_session), p: Principal = Depends(admin)):
    _, cfg, _ = _active(s)
    cfg = cfg or SourcesFile()
    if body.source:
        try:
            src = cfg.get(body.source)
        except KeyError as e:
            raise HTTPException(404, str(e)) from e
    elif body.index:
        src = SourceDef(index=body.index, endpoint=body.endpoint)
    else:
        raise HTTPException(422, "give an index (or alias) name")
    res = connection_check(cfg, src)
    record_check(s, "connection", src.name, "ok" if res["ok"] and not res["warnings"] else
                 ("warn" if res["ok"] else "fail"), {"count": res["count"], "error": res["error"],
                                                     "warnings": res["warnings"]}, p.sub)
    return res


# ── mapping preview ──────────────────────────────────────────────────────────
class PreviewIn(BaseModel):
    source: str
    sample: int = Field(200, ge=5, le=2000)
    config: dict[str, Any] | None = None


def mapping_preview(cfg: SourcesFile, src: SourceDef, sample: int) -> dict[str, Any]:
    from .ontology.model import Ontology
    from .rag.metadata import MetadataGraph, content_entities, required_ontology, xref_texts
    from .rag.sources import iter_records, meta_map

    mm = meta_map(cfg, src)
    out: dict[str, Any] = {"sampled": 0, "fill": {}, "entities": [], "relations": [], "content": [], "xrefs": [],
                           "warnings": []}
    if mm is None:
        out["warnings"].append("no mapping yet: choose the title and topic fields, then preview again")
    onto = required_ontology(mm, Ontology())[0] if mm else Ontology()
    mg = MetadataGraph("preview", mm, onto, store=None) if mm else None
    ents: Counter = Counter()
    rels: Counter = Counter()
    cont: Counter = Counter()
    xrefs: Counter = Counter()
    filled: Counter = Counter()
    n = 0
    fields = [e.field for e in mm.entities] if mm else []
    for rec in iter_records(cfg, src, limit=sample):
        n += 1
        filled["title"] += bool(rec.title.strip())
        for fld in fields:
            filled[fld] += bool(rec.meta.get(fld))
        if mg is None:
            continue
        refs = mg._refs(rec)
        for lst in refs.values():
            for r in lst:
                ents[(r["class_name"], r["name"])] += 1
        for r in mm.relations:
            for a in refs.get(r.from_, []):
                for b in refs.get(r.to, []):
                    if a["entity_id"] != b["entity_id"]:
                        rels[(a["name"], r.relation, b["name"])] += 1
        if mm.content and refs.get("topic"):
            if mm.content.when == "always" or not any(refs.get(f) for f in fields):
                for cls, name in content_entities(rec.text, mm.content):
                    cont[(cls, name)] += 1
                if mm.content.xrefs:
                    for x in xref_texts(rec.text):
                        xrefs[x] += 1
    out["sampled"] = n
    if not n:
        out["warnings"].append("no chunks read from the index")
        return out
    out["fill"] = {k: round(filled[k] / n, 3) for k in ["title", *fields]}
    out["entities"] = [{"class": c, "name": nm, "count": k} for (c, nm), k in ents.most_common(60)]
    out["relations"] = [{"source": a, "relation": r, "target": b, "count": k} for (a, r, b), k in rels.most_common(60)]
    out["content"] = [{"class": c, "name": nm, "count": k} for (c, nm), k in cont.most_common(60)]
    out["xrefs"] = [{"text": x, "count": k} for x, k in xrefs.most_common(40)]
    empty = [f for f in fields if not filled[f]]
    if empty:
        out["warnings"].append(f"empty in every sampled chunk: {', '.join(empty)}"
                               + ("" if mm and mm.content else " (turn on 'Extract from text')"))
    if mm and not mm.topic:
        out["warnings"].append("no topic field: titles won't become topic nodes")
    return out


@router.post("/rag/mapping-preview")
def rag_mapping_preview(body: PreviewIn, s: Session = Depends(get_session), _: Principal = Depends(admin)):
    cfg = _validate(body.config) if body.config else _current(s)
    try:
        src = cfg.get(body.source)
    except KeyError as e:
        raise HTTPException(404, str(e)) from e
    try:
        return mapping_preview(cfg, src, body.sample)
    except (httpx.HTTPError, PermissionError, ValueError, FileNotFoundError) as e:
        raise HTTPException(502, f"can't read sample chunks: {str(e)[:200]}") from e


# ── jobs ─────────────────────────────────────────────────────────────────────
STAT_KEYS = ("seen", "total", "new_chunks", "changed", "unchanged", "gone", "metadata_entities", "metadata_relations",
             "content_entities", "xrefs_resolved", "metadata_errors", "elapsed_s", "rate_per_s", "eta_s")


def _job_row(j: Job) -> dict[str, Any]:
    res = j.result or {}
    live = res.get("live") if isinstance(res.get("live"), dict) else res
    return {"id": j.id, "kind": j.kind, "status": j.status, "progress": j.progress, "workspace": j.workspace_id,
            "source": (j.params or {}).get("source", ""), "attempts": j.attempts,
            "error": j.error.split("\n")[0] if j.error else "", "created_at": j.created_at,
            "updated_at": j.updated_at, "created_by": j.created_by,
            "stats": {k: live[k] for k in STAT_KEYS if isinstance(live, dict) and k in live}}


@router.get("/jobs")
def list_jobs(kind: str = "rag_sync", status: str = "", limit: int = Query(50, ge=1, le=500),
              s: Session = Depends(get_session), _: Principal = Depends(admin)):
    q = select(Job).order_by(Job.created_at.desc()).limit(limit)
    if kind:
        q = q.where(Job.kind == kind)
    if status:
        q = q.where(Job.status == status)
    return [_job_row(j) for j in s.scalars(q)]


@router.post("/jobs/{job_id}/retry")
def retry_job(job_id: str, s: Session = Depends(get_session), p: Principal = Depends(admin)):
    j = s.get(Job, job_id)
    if j is None:
        raise HTTPException(404, "job not found")
    if j.status != "failed":
        raise HTTPException(409, f"only failed jobs can be retried (this one is {j.status})")
    j.status, j.attempts, j.error, j.worker, j.updated_at = "queued", 0, "", "", now()
    audit(s, j.workspace_id, p.sub, "admin.job_retry", "job", j.id)
    return {"id": j.id, "status": "queued"}


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str, s: Session = Depends(get_session), p: Principal = Depends(admin)):
    j = s.get(Job, job_id)
    if j is None:
        raise HTTPException(404, "job not found")
    if j.status != "queued":
        raise HTTPException(409, f"only queued jobs can be cancelled (this one is {j.status})")
    j.status, j.error, j.updated_at = "failed", f"cancelled by {p.sub}", now()
    audit(s, j.workspace_id, p.sub, "admin.job_cancel", "job", j.id)
    return {"id": j.id, "status": "failed"}


# ── evaluate ─────────────────────────────────────────────────────────────────
class EvalIn(BaseModel):
    items: list[dict[str, Any]] = Field(min_length=1, max_length=500)
    k: int = Field(8, ge=1, le=50)
    compare: bool = True
    save_as_set: bool = False             # keep these questions as the regression set for future changes


@router.post("/rag/eval")
def rag_eval(body: EvalIn, s: Session = Depends(get_session), p: Principal = Depends(admin)):
    from .graph import get_graph_store
    from .llm import get_llm
    from .rag.evaluate import EvalItem, compare_retrieval, run_retrieve_eval

    cfg = _current(s)
    try:
        items = [EvalItem(**x) for x in body.items]
    except ValidationError as e:
        raise HTTPException(422, f"question {e.errors()[0]['loc']}: {e.errors()[0]['msg']}") from e
    store, llm = get_graph_store(), get_llm()
    try:
        raw = compare_retrieval(s, store, llm, cfg, items, k=body.k) if body.compare else \
            [run_retrieve_eval(s, store, llm, cfg, items, k=body.k)]
    except httpx.HTTPError as e:
        raise HTTPException(503, f"search index unavailable during the evaluation: {type(e).__name__}") from e
    runs = [{"mode": r["mode"], "recall": r["results"]["recall"], "mrr": r["results"]["mrr"],
             "ndcg": r["results"].get("ndcg"), "parent_recall": r["results"]["parent_recall"],
             "parent_mrr": r["results"]["parent_mrr"], "ms": r["results"].get("ms"),
             "silent_error": r["results"].get("silent_error"), "abstain_accuracy": r["results"].get("abstain_accuracy"),
             "answered": r["results"].get("answered"), "false_abstain": r["results"].get("false_abstain")}
            for r in raw]
    from .rag.evaluate import comparison_report

    best = max(runs, key=lambda r: (r["parent_mrr"], r["parent_recall"]))["mode"] if runs else ""
    out = {"questions": len(items), "k": body.k, "runs": runs, "best": best}
    record_check(s, "eval", "*", "ok", out, p.sub)
    if body.save_as_set:
        record_check(s, "evalset", "*", "ok", {"items": body.items, "k": body.k}, p.sub)
        out["saved_as_set"] = len(body.items)
    out["report_markdown"] = comparison_report(raw)
    audit(s, "", p.sub, "admin.eval", "rag", "", questions=len(items), best=best)
    return out


# ── setup checklist ──────────────────────────────────────────────────────────
@router.get("/setup")
def setup(s: Session = Depends(get_session), _: Principal = Depends(admin)):
    st = get_settings()
    row, cfg, source = _active(s)
    checks = {(c.kind, c.target): c for c in s.scalars(select(AdminCheck))}
    idx = [x for x in (cfg.indexes if cfg else []) if x.enabled]
    steps: list[dict[str, Any]] = []

    def step(id_: str, title: str, status: str, detail: str, tab: str) -> None:
        steps.append({"id": id_, "title": title, "status": status, "detail": detail, "tab": tab})

    step("config", "Create the index catalog", "done" if cfg and idx else "todo",
         f"{len(idx)} index(es), stored in the {'console' if source == 'db' else source}" if cfg else
         "No catalog yet: add your first connection", "connections")
    conn = [checks.get(("connection", x.name)) for x in idx]
    bad = [x.name for x, c in zip(idx, conn, strict=True) if c is not None and c.status == "fail"]
    untested = [x.name for x, c in zip(idx, conn, strict=True) if c is None]
    step("connections", "Test the connection to every index",
         "error" if bad else "todo" if untested or not idx else
         "warn" if any(c.status == "warn" for c in conn if c) else "done",
         f"failing: {', '.join(bad)}" if bad else f"not tested: {', '.join(untested[:5])}" if untested else
         "all connections work" if idx else "add an index first", "connections")
    pf = [checks.get(("preflight", x.name)) for x in idx]
    step("preflight", "Run the preflight check", "todo" if not idx or any(c is None for c in pf) else
         "error" if any(c.status == "fail" for c in pf if c) else
         "warn" if any(c.status == "warn" for c in pf if c) else "done",
         "checks fields, paging and metadata before importing", "checks")
    prof = checks.get(("profile", "*"))
    step("profile", "Profile the indexes (size, empty fields, estimated graph)", "done" if prof else "todo",
         f"last run {prof.at:%d %b %H:%M}" if prof else "shows which products need text extraction", "checks")
    mm = cfg.metadata if cfg else None
    step("mapping", "Map titles and metadata to the graph",
         "todo" if not mm or not mm.topic else "done" if mm.content or mm.entities else "warn",
         "titles, chapters, books" + (" + text extraction" if mm and mm.content else "") if mm and mm.topic else
         "choose the title and topic fields", "mapping")
    synced = dict(s.execute(select(ExternalChunk.source, func.count()).group_by(ExternalChunk.source)).all())
    never = [x.name for x in idx if not synced.get(x.name)]
    failed = s.scalar(select(func.count()).select_from(Job).where(Job.kind == "rag_sync", Job.status == "failed"))
    step("sync", "Sync the indexes into the graph", "todo" if never or not idx else "warn" if failed else "done",
         f"never synced: {', '.join(never[:5])}" if never else
         f"{sum(synced.values()):,} chunks synced" + (f"; {failed} failed run(s)" if failed else ""), "runs")
    nodes = s.scalar(select(func.count()).select_from(EntityIndex)) or 0
    step("graph", "Graph built", "done" if nodes else "todo", f"{nodes:,} entities" if nodes else "after the sync",
         "runs")
    judge = bool(st.rerank_url) or st.retrieve_rerank == "semantic"
    step("judge", "Connect the Cohere judge (Azure AI Foundry)", "done" if judge else "warn",
         "Cohere configured" if st.rerank_url else "semantic ranker only" if judge else
         "set rerank_url and the key in Key Vault (Terraform)", "settings")
    ev = checks.get(("eval", "*"))
    step("eval", "Evaluate: Azure alone vs Azure + graph", "done" if ev else "todo",
         f"best: {ev.detail.get('best')}" if ev else "upload 30-50 questions with their correct chunks", "evaluate")
    step("schedule", "Schedule the nightly sync", "done" if st.sync_cron else "warn",
         f"cron {st.sync_cron}" if st.sync_cron else "set in Terraform (sync_cron) or use Data Factory", "schedule")
    sso = st.auth_mode in ("oidc", "saml")
    step("sso", "Company sign-in (SSO)", "done" if sso else "warn" if st.auth_mode == "local" else "error",
         st.auth_mode.upper() if sso else "local demo users" if st.auth_mode == "local" else "no sign-in at all",
         "settings")
    return {"steps": steps, "done": sum(x["status"] == "done" for x in steps), "total": len(steps)}


# ── integrations ─────────────────────────────────────────────────────────────
def _public(request: Request) -> str:
    from .oidc_login import public_base

    return public_base(request)


@router.get("/integrations")
def integrations(request: Request, _: Principal = Depends(admin)):
    st = get_settings()
    base = _public(request)
    app_id = st.oidc_audience or "api://<graphbuilder-app-id>"
    return {
        "public_url": base, "api_base": base + "/api",
        "sync": {"nightly_cron": st.sync_cron, "nightly_job": "gb-sync-nightly", "manual_job": "gb-sync-manual",
                 "how_to_change": "Terraform variable sync_cron (UTC), then ./deploy/azure.sh"},
        "adf": {"pipeline_download": "/api/admin/integrations/adf-pipeline", "app_id_uri": app_id, "steps": [
            "Download the pipeline below (the GraphBuilder URL and token audience are already filled in).",
            "In Azure Data Factory Studio: Author → Pipelines → ⋯ → Import from pipeline template / JSON, choose the "
            "file.",
            f"Give the factory's managed identity the GraphBuilder 'admin' app role (Entra ID → Enterprise "
            f"applications → GraphBuilder API → Users and groups). Audience: {app_id}.",
            "Network: GraphBuilder's API is reached through its web URL above; if your factory uses a self-hosted "
            "integration runtime inside the VNet, you can use the internal API URL instead.",
            "Debug once with workspace empty (all indexes) or a product line, then add a trigger: after your index "
            "refresh pipeline (Execute Pipeline) or a schedule.",
            "The run starts the sync, checks progress every pollSeconds, and fails with the failing indexes listed "
            "if any sync failed.",
        ]},
        "blob": {"enabled": bool(st.blob_account_url or st.blob_connection_string), "container": st.blob_container},
        "retrieval_api": {"url": base + "/api/rag/retrieve", "auth": "Entra ID token, app role viewer",
                          "example": {"query": "How do I require signatures before approval?", "product": "ALM",
                                      "version": "2612", "top_k": 8, "filters": {}}},
    }


@router.get("/integrations/adf-pipeline")
def adf_pipeline(request: Request, workspace: str = "", _: Principal = Depends(admin)):
    st = get_settings()
    data = json.loads(resources.files("graphbuilder.integrations").joinpath("adf_pipeline.json").read_text())
    params = data["properties"]["parameters"]
    params["graphbuilderUrl"]["defaultValue"] = _public(request)
    params["workspace"]["defaultValue"] = workspace
    text = json.dumps(data, indent=2)
    if st.oidc_audience:
        text = text.replace("api://<graphbuilder-app-id>", st.oidc_audience)
    return Response(text, media_type="application/json",
                    headers={"Content-Disposition": 'attachment; filename="graphbuilder-index-sync.pipeline.json"'})


# ── runtime settings (read only) ─────────────────────────────────────────────
@router.get("/settings")
def settings_view(_: Principal = Depends(admin)):
    st = get_settings()
    tf = "Terraform extra_env (GB_{}), then ./deploy/azure.sh"

    def item(key: str, label: str, value: Any, how: str | None = None) -> dict[str, Any]:
        return {"key": key, "label": label, "value": "—" if value in ("", None) else str(value),
                "how_to_change": how or tf.format(key.upper())}

    groups = [
        {"name": "Graph store", "items": [
            item("graph_backend", "Graph store", st.graph_backend, "Terraform variable graph_store"),
            item("cosmos_concurrency", "Parallel Cosmos writes", getattr(st, "cosmos_concurrency", "")),
            item("cosmos_pk_lookups", "Single-partition reads", st.cosmos_pk_lookups)]},
        {"name": "Retrieval", "items": [
            item("retrieve_rerank", "Final judge", st.retrieve_rerank, "Terraform variable retrieve_rerank"),
            item("rerank_url", "Cohere endpoint", st.rerank_url, "Terraform variable rerank_url"),
            item("retrieve_rerank_candidates", "Chunks sent to the judge", st.retrieve_rerank_candidates),
            item("fusion_index_weight", "Weight of index results", st.fusion_index_weight),
            item("fusion_graph_weight", "Weight of graph results", st.fusion_graph_weight),
            item("entity_search", "Entity search", st.entity_search)]},
        {"name": "Retries and timeouts", "items": [
            item("http_retries", "Search / Cohere retries", "6 per page (sync), 2 per query; Retry-After honoured",
                 "Built in"),
            item("cosmos_timeout", "Cosmos call timeout", "120 s, transient errors retried", "Built in"),
            item("blob_retries", "Blob storage retries", st.blob_retries),
            item("worker_poll_s", "Worker poll interval (s)", st.worker_poll_s)]},
        {"name": "Schedule and storage", "items": [
            item("sync_cron", "Nightly sync (cron, UTC)", st.sync_cron, "Terraform variable sync_cron"),
            item("blob_container", "Export container", st.blob_container if st.blob_account_url or
                 st.blob_connection_string else "", "Terraform (created automatically)")]},
        {"name": "Sign-in", "items": [
            item("auth_mode", "Sign-in mode", st.auth_mode, "Terraform: oidc_* or saml_* variables"),
            item("oidc_role_map", "Group → role map", ", ".join(f"{k}→{v}" for k, v in st.oidc_role_map.items()),
                 "Terraform variable oidc_role_map")]},
    ]
    secrets = [{"name": n, "set": bool(v), "where": "Key Vault"} for n, v in [
        ("Cohere key", st.rerank_api_key), ("Search API key (optional; managed identity preferred)",
                                            st.azure_search_key),
        ("SSO client secret", st.oidc_client_secret),
        ("Session signing key", st.secret_key and not st.secret_key.startswith("change-me")),
        ("Cosmos key", getattr(st, "cosmos_key", "")), ("LLM API key", getattr(st, "foundry_api_key", ""))]]
    return {"groups": groups, "secrets": secrets}


# ── generated questions, regression set, explicit check ──────────────────────
class GenerateIn(BaseModel):
    source: str
    n: int = Field(30, ge=1, le=100)
    unanswerable: int = Field(6, ge=0, le=50)
    offtopic: bool = True
    seed: int = 7
    save_as_set: bool = False


@router.post("/rag/eval/generate")
def eval_generate(body: GenerateIn, s: Session = Depends(get_session), p: Principal = Depends(admin)):
    """Questions written from sampled chunks by the configured (in-tenant) LLM, labelled with their source chunk,
    plus unanswerable ones. Larger sets: `rag gen-questions` on the CLI."""
    from .llm import LLMError, get_llm
    from .rag.questions import generate_questions

    cfg = _current(s)
    try:
        src = cfg.get(body.source)
    except KeyError as e:
        raise HTTPException(404, str(e)) from e
    try:
        out = generate_questions(cfg, src, get_llm(), n=body.n, unanswerable=body.unanswerable,
                                 offtopic=body.offtopic, seed=body.seed, workspace=src.ws)
    except LLMError as e:
        raise HTTPException(503, f"the LLM could not write questions: {e}") from e
    except (httpx.HTTPError, PermissionError, ValueError, FileNotFoundError) as e:
        raise HTTPException(502, f"can't read sample chunks: {str(e)[:200]}") from e
    if body.save_as_set and out["items"]:
        record_check(s, "evalset", "*", "ok", {"items": out["items"], "k": 8}, p.sub)
        out["saved_as_set"] = len(out["items"])
    audit(s, src.ws, p.sub, "admin.eval_generate", "rag", src.name, answerable=out["answerable"],
          unanswerable=out["unanswerable"])
    return out


@router.get("/rag/eval/set")
def get_eval_set(s: Session = Depends(get_session), _: Principal = Depends(admin)):
    es = _eval_set(s) or {"items": [], "k": 8}
    st = get_settings()
    return {**es, "count": len(es.get("items", [])), "gate": st.change_gate, "sample": st.gate_sample,
            "tolerance": st.gate_tolerance, "max_lost": st.gate_max_lost}


class EvalSetIn(BaseModel):
    items: list[dict[str, Any]] = Field(max_length=2000)
    k: int = Field(8, ge=1, le=50)


@router.put("/rag/eval/set")
def put_eval_set(body: EvalSetIn, s: Session = Depends(get_session), p: Principal = Depends(admin)):
    from .rag.evaluate import EvalItem

    for i, x in enumerate(body.items):
        try:
            EvalItem(**x)
        except (ValidationError, ValueError) as e:
            raise HTTPException(422, f"question {i + 1}: {str(e).splitlines()[-1][:200]}") from e
    record_check(s, "evalset", "*", "ok", {"items": body.items, "k": body.k}, p.sub)
    return {"count": len(body.items)}


class CheckIn(BaseModel):
    config: dict[str, Any]


@router.post("/rag/config/check")
def check_config(body: CheckIn, s: Session = Depends(get_session), _: Principal = Depends(admin)):
    """Run the regression check for a candidate catalog without saving it."""
    gate = _run_gate(s, _validate(body.config))
    return gate or {"pass": None, "skipped": "the regression check is off (GB_CHANGE_GATE=off)"}
