"""Coverage for the REST API error paths: api.py (workspaces, ontology, documents, inbox, review, graph, export,
alerts, audit, usage), api_admin.py (catalog, connection test, mapping preview, jobs, eval, integrations) and
api_structured.py (projects, mappings, suggestions, materialize). Network-free: MockTransport and monkeypatch."""

import io
import json
import zipfile

import httpx
import pytest

from graphbuilder import http_retry, jobs
from graphbuilder.config import get_settings
from graphbuilder.db import Alert, Job, LlmCall, session_scope
from graphbuilder.ontology.importer import ImportReport, OntologyImportError
from graphbuilder.ontology.model import ClassDef, Ontology

from .conftest import DOC1

WS = "/api/workspaces/cov"


@pytest.fixture
def ws(client):
    assert client.post("/api/workspaces", json={"id": "cov", "name": "Cov", "seed": "bfsi"}).status_code == 201
    return client


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setitem(http_retry.request.__kwdefaults__, "sleep", lambda s: None)


# ── api.py: auth, llm, workspaces ───────────────────────────────────────────

def test_login_only_in_local_mode(client):
    r = client.post("/api/auth/login", json={"username": "a", "password": "b"})
    assert r.status_code == 400 and r.json()["detail"] == "login is not used in auth_mode=none"
    assert client.post("/api/auth/logout").json() == {"ok": True}


def test_llm_info_lists_missing_local_models(client, fake_llm, monkeypatch):
    st = get_settings()
    monkeypatch.setattr(st, "llm_provider", "ollama")
    monkeypatch.setattr(st, "embedding_model", "nomic-embed-text")
    fake_llm.routes = {"extract": "ollama:qwen2.5:14b", "chat": "llama3", "schema": "anthropic:claude-x"}
    fake_llm.list_models = lambda: [{"name": "llama3:latest"}, {"name": "fake"}]
    info = client.get("/api/llm").json()
    assert info["provider"] == "ollama" and info["routes"]["extract"] == "ollama:qwen2.5:14b"
    assert info["reachable"] is True and info["missing_models"] == ["nomic-embed-text", "qwen2.5:14b"]

    def down():
        raise ConnectionError("ollama is not running")

    fake_llm.list_models = down
    info = client.get("/api/llm").json()
    assert info["reachable"] is False and info["error"] == "ollama is not running"


def test_seeds_and_workspace_errors(client):
    assert any(x for x in client.get("/api/seeds").json())
    r = client.post("/api/workspaces", json={"id": "Bad_ID", "name": "x"})
    assert r.status_code == 422 and "lowercase" in r.json()["detail"]
    assert client.post("/api/workspaces", json={"id": "dup", "name": "x"}).status_code == 201
    assert client.post("/api/workspaces", json={"id": "dup", "name": "x"}).status_code == 409
    r = client.post("/api/workspaces", json={"id": "seedless", "name": "x", "seed": "nope"})
    assert r.status_code == 404 and r.json()["detail"] == "unknown seed nope"
    assert client.get("/api/workspaces/missing/stats").status_code == 404


# ── ontology routes ─────────────────────────────────────────────────────────

def test_ontology_versions_diff_seed_export_restore(ws):
    c = ws
    assert c.get(f"{WS}/ontology/versions").json()[0]["version"] == 1
    assert c.get(f"{WS}/ontology/diff", params={"a": 1, "b": 99}).status_code == 404
    assert c.post(f"{WS}/ontology/seed/nope").status_code == 404
    assert c.post(f"{WS}/ontology/seed/bfsi").json()["version"] == 2
    assert c.post("/api/workspaces", json={"id": "blank", "name": "b"}).status_code == 201
    assert c.post("/api/workspaces/blank/ontology/seed/bfsi").json()["version"] == 1     # empty -> seed as is
    owl = c.get(f"{WS}/ontology/export", params={"format": "owl"})
    shacl = c.get(f"{WS}/ontology/export", params={"format": "shacl"})
    assert owl.status_code == 200 and "owl:Class" in owl.text and "sh:NodeShape" in shacl.text
    assert c.post(f"{WS}/ontology/versions/99/restore").status_code == 404
    assert c.post(f"{WS}/ontology/versions/1/restore").json()["version"] == 3


def test_ontology_import_errors(ws, monkeypatch):
    import graphbuilder.api as api

    r = ws.post(f"{WS}/ontology/import", files=[("files", ("x.ttl", b"this is not turtle", "text/turtle"))])
    assert r.status_code == 422 and "could not parse x.ttl" in r.json()["detail"]
    big = 101 * 1024 * 1024

    class Huge:
        filename = "big.ttl"

        async def read(self):
            return b"x" * big

    # 413 without uploading 100 MB through the test client: call the route with a fake UploadFile
    import asyncio

    from fastapi import HTTPException

    from graphbuilder.auth import Principal

    with pytest.raises(HTTPException) as e:
        asyncio.run(api.import_ontology(files=[Huge()], mode="merge", include_namespaces="", max_classes=10,
                                        generic_relations=True, dry_run=True, ws="cov", s=None,
                                        p=Principal("u", ["admin"])))
    assert e.value.status_code == 413


def test_library_pack_errors(ws, monkeypatch):
    import graphbuilder.ontology.library as lib

    def boom(pack_id, max_classes):
        if pack_id == "missing":
            raise KeyError(pack_id)
        raise OntologyImportError("download failed")

    monkeypatch.setattr(lib, "import_pack", boom)
    assert ws.post(f"{WS}/ontology/library/missing").status_code == 404
    r = ws.post(f"{WS}/ontology/library/broken")
    assert r.status_code == 422 and r.json()["detail"] == "download failed"
    bad = Ontology.model_construct(classes=[ClassDef(name="Zed", parent="Nowhere")], relations=[])
    fr = type("FR", (), {"files": [], "unresolved": []})()
    monkeypatch.setattr(lib, "import_pack", lambda pack_id, max_classes: (bad, ImportReport(), fr))
    r = ws.post(f"{WS}/ontology/library/odd", json={"mode": "merge"})
    assert r.status_code == 422 and r.json()["detail"].startswith("merge failed:") and "Nowhere" in r.json()["detail"]


def test_apply_proposal_errors(ws):
    assert ws.post(f"{WS}/ontology/apply-proposal", json={"job_id": "nope"}).status_code == 404
    with session_scope() as s:
        j = Job(workspace_id="cov", kind="propose_schema", params={}, status="done",
                result={"proposal": {"classes": [{"name": "Orphan", "parent": "Missing"}], "relations": []}})
        s.add(j)
        s.flush()
        jid = j.id
    r = ws.post(f"{WS}/ontology/apply-proposal", json={"job_id": jid, "classes": ["Orphan"]})
    assert r.status_code == 422 and "does not form a valid ontology" in r.json()["detail"]


# ── documents and bulk ──────────────────────────────────────────────────────

def test_document_errors_and_reextract(ws, monkeypatch, tmp_path):
    r = ws.post(f"{WS}/documents/text", json={"title": "empty", "text": "   "})
    assert r.status_code == 422 and "contains no text" in r.json()["detail"]
    assert ws.post(f"{WS}/documents/nope/extract").status_code == 404
    up = ws.post(f"{WS}/documents/text", json={"title": "doc", "text": DOC1, "extract": False}).json()
    jid = ws.post(f"{WS}/documents/{up['document_id']}/extract").json()["job_id"]
    assert ws.get(f"{WS}/jobs/{jid}").json()["kind"] == "extract_document"
    assert ws.get(f"{WS}/jobs/nope").status_code == 404
    assert any(j["id"] == jid for j in ws.get(f"{WS}/jobs").json())

    st = get_settings()
    monkeypatch.setattr(st, "inbox_dir", str(tmp_path / "inbox"))
    monkeypatch.setattr(st, "max_upload_mb", 0)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("a.txt", "hello")
    r = ws.post(f"{WS}/documents", files={"file": ("pkg.zip", buf.getvalue(), "application/zip")})
    assert r.status_code == 413 and "zip exceeds 0 MB" in r.json()["detail"]
    monkeypatch.setattr(st, "max_upload_mb", 5)
    bad = io.BytesIO()
    with zipfile.ZipFile(bad, "w") as z:
        z.writestr("../evil.txt", "x")
    r = ws.post(f"{WS}/documents", files={"file": ("pkg.zip", bad.getvalue(), "application/zip")})
    assert r.status_code == 422 and "unsafe path" in r.json()["detail"]


def test_inbox_routes(ws, monkeypatch, tmp_path):
    st = get_settings()
    monkeypatch.setattr(st, "inbox_dir", str(tmp_path / "missing"))
    out = ws.get("/api/inbox").json()
    assert out["exists"] is False and "inbox folder not found" in out["error"] and out["folders"] == []
    root = tmp_path / "inbox"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "a.txt").write_text("hello world")
    monkeypatch.setattr(st, "inbox_dir", str(root))
    out = ws.get("/api/inbox").json()
    assert out["exists"] and {f["path"]: f["files"] for f in out["folders"]} == {"": 1, "sub": 1}
    r = ws.post(f"{WS}/documents/inbox", json={"path": "../etc"})
    assert r.status_code == 422 and "inside the inbox" in r.json()["detail"]
    assert ws.post(f"{WS}/autobuild", json={"path": "nope"}).status_code == 422
    assert ws.post(f"{WS}/autobuild", json={"path": "sub"}).status_code == 202


# ── candidates / review ─────────────────────────────────────────────────────

def _cands(c, **params):
    return c.get(f"{WS}/candidates", params=params).json()


def test_candidate_filters_and_review_errors(ws):
    c = ws
    up = c.post(f"{WS}/documents/text", json={"title": "hdfc", "text": DOC1}).json()
    jobs.drain()
    allc = _cands(c)
    assert allc["total"] > 0
    ent = next(x for x in allc["items"] if x["kind"] == "entity")
    assert _cands(c, kind="relation", document_id=up["document_id"])["items"][0]["kind"] == "relation"
    errs = _cands(c, has_errors=True)["items"]
    assert errs and all(x["errors"] for x in errs)
    assert all(not x["errors"] for x in _cands(c, has_errors=False)["items"])
    assert _cands(c, status="", reviewer="nobody")["total"] == 0
    assert len(_cands(c, sample=True, limit=2)["items"]) == 2
    one = c.get(f"{WS}/candidates/{ent['id']}").json()
    assert one["context"]["chunk_id"] and ent["payload"]["name"].split()[0] in one["context"]["text"]
    assert c.get(f"{WS}/candidates/nope").status_code == 404

    assert c.post(f"{WS}/candidates/{ent['id']}/reject", json={"note": "no"}).status_code == 200
    r = c.patch(f"{WS}/candidates/{ent['id']}", json={"name": "X"})
    assert r.status_code == 409 and "only pending" in r.json()["detail"]
    r = c.post(f"{WS}/candidates/{ent['id']}/reject")
    assert r.status_code == 409 and "candidate is rejected" in r.json()["detail"]

    pend = _cands(c)["items"]
    ids = [x["id"] for x in pend[:2]] + [ent["id"]]
    out = c.post(f"{WS}/candidates/bulk", json={"ids": ids, "action": "reject", "note": "bulk"}).json()
    assert set(out["ok"]) == set(ids[:2]) and list(out["failed"]) == [ent["id"]]


# ── graph routes ────────────────────────────────────────────────────────────

def test_graph_node_delete_overview_and_queries(ws):
    from graphbuilder.graph import get_graph_store
    from graphbuilder.graph.base import GraphEdge, GraphNode

    c = ws
    assert c.get(f"{WS}/graph/nodes/nope").status_code == 404
    assert c.delete(f"{WS}/graph/nodes/nope").status_code == 404
    store = get_graph_store()
    store.upsert_node("cov", GraphNode(id="n_bank", class_name="FinancialInstitution", name="Bank A"))
    store.upsert_node("cov", GraphNode(id="n_org", class_name="Organization", name="Org A"))
    store.upsert_node("cov", GraphNode(id="n_ghost", class_name="RetiredClass", name="Old"))
    store.upsert_edge("cov", GraphEdge(id="e1", source="n_bank", target="n_org", relation="appliesTo"))
    ov = c.get(f"{WS}/graph/overview").json()
    assert any(e["relation"] == "subClassOf" and e["source"] == "FinancialInstitution" for e in ov["edges"])
    assert {"class_name": "RetiredClass", "label": "RetiredClass", "count": 1, "parent": None} in ov["nodes"]
    assert c.delete(f"{WS}/graph/nodes/n_ghost").json() == {"deleted": "n_ghost"}

    r = c.post(f"{WS}/query/plan", json={"start_class": "NoSuchClass"})
    assert r.status_code == 422 and "unknown class NoSuchClass" in r.json()["detail"]
    r = c.post(f"{WS}/query/plan", json={"start_names": ["Bank A"]})
    assert r.status_code == 200 and r.json()["plan"]["start_names"] == ["Bank A"]


def test_nl_query_plan_error(ws, fake_llm):
    fake_llm.handlers["QueryPlanDraft"] = lambda s, u: {"start_class": "Unicorn"}
    r = ws.post(f"{WS}/query", json={"question": "where are the unicorns?"})
    assert r.status_code == 422 and r.json()["detail"] == "could not build a valid query: unknown class Unicorn"


def test_okf_blob_export(ws, monkeypatch):
    from graphbuilder import blobstore

    monkeypatch.setattr(blobstore, "enabled", lambda: False)
    assert ws.post(f"{WS}/export/okf/blob").status_code == 503
    monkeypatch.setattr(blobstore, "enabled", lambda: True)
    got = {}

    def upload(name, data, content_type):
        got.update(name=name, size=len(data), ct=content_type)
        return {"name": name, "url": f"https://blob/{name}"}

    monkeypatch.setattr(blobstore, "upload", upload)
    r = ws.post(f"{WS}/export/okf/blob", params={"product": "CAD 2406", "version": "v1"})
    assert r.status_code == 200 and r.json()["files"] > 0 and got["ct"] == "application/zip"
    assert got["name"].startswith("okf/cov/cov-CAD-2406-v1-okf-") and got["name"].endswith(".zip")

    def fail(*a):
        raise blobstore.BlobError("container missing")

    monkeypatch.setattr(blobstore, "upload", fail)
    r = ws.post(f"{WS}/export/okf/blob")
    assert r.status_code == 503 and r.json()["detail"] == "container missing"


# ── alerts, audit, usage ────────────────────────────────────────────────────

def test_alerts_audit_usage(ws):
    c = ws
    with session_scope() as s:
        a = Alert(workspace_id="cov", fingerprint="f", kind="stuck", severity="warning", title="Stuck job")
        s.add(a)
        s.add(LlmCall(workspace_id="cov", purpose="extract", model="fake", input_tokens=10, output_tokens=5,
                      latency_ms=200, ok=True))
        s.flush()
        aid = a.id
    assert c.post(f"{WS}/alerts/nope/ack").status_code == 404
    res = c.post(f"{WS}/alerts/{aid}/resolve").json()
    assert res["status"] == "resolved" and res["resolved_at"]
    assert c.get(f"{WS}/alerts").json()["alerts"] == []
    assert [x["id"] for x in c.get(f"{WS}/alerts", params={"status": "resolved"}).json()["alerts"]] == [aid]
    assert len(c.get(f"{WS}/alerts", params={"status": "all"}).json()["alerts"]) == 1
    ev = c.get(f"{WS}/audit", params={"action": "alert.resolve"}).json()
    assert len(ev) == 1 and ev[0]["target_id"] == aid
    assert c.get(f"{WS}/usage").json() == [{"purpose": "extract", "calls": 1, "input_tokens": 10, "output_tokens": 5,
                                             "avg_latency_ms": 200}]
    prog = c.get(f"{WS}/progress").json()
    assert prog["avg_chunk_seconds"] == 0.2


# ── api_admin.py ────────────────────────────────────────────────────────────

def test_admin_catalog_from_file_and_errors(client, tmp_path, monkeypatch):
    st = get_settings()
    good = tmp_path / "rag.json"
    good.write_text(json.dumps({"endpoint": "https://e", "indexes": [{"index": "a"}]}))
    monkeypatch.setattr(st, "rag_sources_file", str(good))
    got = client.get("/api/admin/rag/config").json()
    assert got["source"] == "file" and got["config"]["indexes"][0]["name"] == "a"
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"indexes": [{"name": "no-kind"}]}))
    monkeypatch.setattr(st, "rag_sources_file", str(bad))
    assert client.get("/api/admin/rag/config").json()["source"] == "none"
    assert client.get("/api/admin/rag/config/yaml").status_code == 404
    r = client.put("/api/admin/rag/config", json={"config": {"indexes": [{"index": "a"}, {"index": "a"}]}})
    assert r.status_code == 422 and r.json()["detail"] == "duplicate index names: a"
    assert client.post("/api/admin/rag/config/restore", json={"version": 42}).status_code == 404
    r = client.post("/api/admin/rag/config/yaml", json={"yaml": "- just\n- a list"})
    assert r.status_code == 422 and "must be a mapping" in r.json()["detail"]
    r = client.put("/api/admin/rag/indexes/x", json={"index": "a", "jsonl": "b.jsonl"})
    assert r.status_code == 422 and r.json()["detail"].startswith("invalid index entry")
    assert client.put("/api/admin/rag/indexes/x", json={"index": "a"}).status_code == 200      # no catalog yet
    r = client.put("/api/admin/rag/indexes/x", json={"index": "b"})
    assert client.get("/api/admin/rag/config/versions").json()[0]["note"] == "updated index x"


def test_connection_check_branches(tmp_path, monkeypatch, no_sleep):
    from graphbuilder.api_admin import _hint, connection_check
    from graphbuilder.rag import preflight
    from graphbuilder.rag.sources import SourceDef, SourcesFile

    monkeypatch.setenv("GB_AZURE_SEARCH_KEY", "k")
    cfg = SourcesFile(endpoint="https://svc", fields={"id": "chunk_id", "text": "content", "parent": "", "url": "",
                                                      "title": "", "breadcrumb": ""})
    r = connection_check(cfg, SourceDef(jsonl=str(tmp_path / "no.jsonl")))
    assert not r["ok"] and r["error"].startswith("file not found")
    empty = tmp_path / "e.jsonl"
    empty.write_text("\n")
    assert connection_check(cfg, SourceDef(jsonl=str(empty)))["count"] == 0
    assert "only Azure AI Search" in connection_check(cfg, SourceDef(opensearch_index="o"))["error"]
    assert connection_check(SourcesFile(), SourceDef(index="i"))["error"] == "no search service endpoint"

    def no_creds(c):
        raise RuntimeError("DefaultAzureCredential failed")

    monkeypatch.setattr(preflight, "_azure_headers", no_creds)
    r = connection_check(cfg, SourceDef(index="i"))
    assert r["error"] == "no credentials: RuntimeError" and "managed identity" in r["hint"]
    monkeypatch.undo()
    monkeypatch.setenv("GB_AZURE_SEARCH_KEY", "k")
    monkeypatch.setitem(http_retry.request.__kwdefaults__, "sleep", lambda s: None)

    bodies = []

    def h(def_status, count=5, search_status=200):
        def handler(req):
            if req.method == "GET":
                return httpx.Response(def_status, json={"fields": [{"name": "chunk_id", "sortable": True}]})
            bodies.append(json.loads(req.content))
            return httpx.Response(search_status, json={"@odata.count": count})
        return httpx.Client(transport=httpx.MockTransport(handler))

    r = connection_check(cfg, SourceDef(index="i", filter="lang eq 'en'", vector_field="vec"), client=h(200))
    assert r["ok"] and bodies[-1]["filter"] == "lang eq 'en'"
    assert "mapped fields not in this index: content" in r["warnings"] and "vector field 'vec' not in the index" in r["warnings"]
    r = connection_check(cfg, SourceDef(index="i"), client=h(500, count=200_000))
    assert r["ok"] and any("can't read the index definition (500)" in w for w in r["warnings"])
    assert any("more than 100,000 chunks" in w for w in r["warnings"])
    r = connection_check(cfg, SourceDef(index="i"), client=h(403))
    assert r["ok"] and "grant 'Reader'" in r["warnings"][0]
    r = connection_check(cfg, SourceDef(index="i"), client=h(200, search_status=400))
    assert not r["ok"] and r["error"] == "query failed (400)" and r["hint"] == ""

    def unreachable(req):
        raise httpx.ConnectError("dns")

    r = connection_check(cfg, SourceDef(index="i"), client=httpx.Client(transport=httpx.MockTransport(unreachable)))
    assert r["error"] == "ConnectError" and "Can't reach the search service" in r["hint"]
    assert _hint(None) == ""


def test_admin_test_connection_route(client):
    assert client.post("/api/admin/rag/test-connection", json={"source": "nope"}).status_code == 404
    assert client.post("/api/admin/rag/test-connection", json={}).status_code == 422
    r = client.post("/api/admin/rag/test-connection", json={"index": "idx"}).json()
    assert r["ok"] is False and r["error"] == "no search service endpoint"


def test_admin_mapping_preview_edge_cases(client, tmp_path):
    rows = [{"chunk_id": f"c{i}", "content": "text", "title": f"T{i}", "app": "A"} for i in range(3)]
    f = tmp_path / "x.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in rows))
    empty = tmp_path / "empty.jsonl"
    empty.write_text("")
    cfg = {"indexes": [{"jsonl": str(f), "name": "x"}, {"jsonl": str(empty), "name": "empty"},
                       {"jsonl": str(tmp_path / "gone.jsonl"), "name": "gone"}]}
    r = client.post("/api/admin/rag/mapping-preview", json={"source": "x", "config": cfg, "sample": 5}).json()
    assert r["sampled"] == 3 and r["fill"] == {"title": 1.0} and "no mapping yet" in r["warnings"][0]
    nometa = {**cfg, "metadata": {"entities": [{"field": "app", "class": "Application"},
                                               {"field": "app2", "class": "Application"}],
                                  "relations": [{"from": "app", "relation": "relatedTo", "to": "app2"}]}}
    r = client.post("/api/admin/rag/mapping-preview", json={"source": "x", "config": nometa, "sample": 5}).json()
    assert {"class": "Application", "name": "A", "count": 3} in r["entities"]
    assert any("no topic field" in w for w in r["warnings"]) and any("app2" in w and "Extract from text" in w for w in r["warnings"])
    r = client.post("/api/admin/rag/mapping-preview", json={"source": "empty", "config": cfg, "sample": 5}).json()
    assert r["sampled"] == 0 and r["warnings"][-1] == "no chunks read from the index"
    assert client.post("/api/admin/rag/mapping-preview", json={"source": "nope", "config": cfg}).status_code == 404
    r = client.post("/api/admin/rag/mapping-preview", json={"source": "gone", "config": cfg})
    assert r.status_code == 502 and r.json()["detail"].startswith("can't read sample chunks")


def test_admin_jobs_and_eval_errors(client, tmp_path, monkeypatch):
    with session_scope() as s:
        j = Job(workspace_id="w", kind="other", params={}, status="running")
        s.add(j)
        s.flush()
        jid = j.id
    rows = client.get("/api/admin/jobs", params={"kind": "", "status": "running"}).json()
    assert [r["id"] for r in rows] == [jid]
    assert client.post("/api/admin/jobs/nope/retry").status_code == 404
    assert client.post("/api/admin/jobs/nope/cancel").status_code == 404
    r = client.post(f"/api/admin/jobs/{jid}/cancel")
    assert r.status_code == 409 and "this one is running" in r.json()["detail"]

    assert client.post("/api/admin/rag/eval", json={"items": [{"question": "q", "relevant": ["a:b"]}]}).status_code == 404
    client.put("/api/admin/rag/config", json={"config": {"indexes": [{"jsonl": str(tmp_path / "x.jsonl"), "name": "x"}]}})
    import graphbuilder.rag.evaluate as ev

    def down(*a, **k):
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(ev, "run_retrieve_eval", down)
    r = client.post("/api/admin/rag/eval", json={"compare": False, "items": [{"question": "q", "relevant": ["a:b"]}]})
    assert r.status_code == 503 and "ReadTimeout" in r.json()["detail"]


def test_adf_pipeline_uses_audience(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "oidc_audience", "api://gb-123")
    r = client.get("/api/admin/integrations/adf-pipeline", params={"workspace": "plm"})
    assert r.status_code == 200 and "api://gb-123" in r.text and "<graphbuilder-app-id>" not in r.text
    assert json.loads(r.text)["properties"]["parameters"]["workspace"]["defaultValue"] == "plm"


# ── api_structured.py ───────────────────────────────────────────────────────

@pytest.fixture
def bank(tmp_path):
    import sqlite3

    p = tmp_path / "bank.db"
    c = sqlite3.connect(p)
    c.executescript("create table customers(customer_id integer primary key, full_name text);"
                    "insert into customers values (1, 'Asha');")
    c.commit()
    c.close()
    return f"sqlite:///{p}"


SD = "/api/workspaces/sd/structured"


def test_structured_project_lifecycle_and_errors(client, bank, fake_llm, monkeypatch):
    import graphbuilder.api_structured as api_s

    client.post("/api/workspaces", json={"id": "sd", "name": "sd"})
    monkeypatch.setattr(get_settings(), "sources", {"core": bank})
    cfg = client.get(f"{SD}/config").json()
    assert cfg["sources"] == ["core"] and "openmetadata_token_set" in cfg
    assert client.get(f"{SD}/nope").status_code == 404
    r = client.post(f"{SD}/introspect", json={"name": "x"})
    assert r.status_code == 400 and r.json()["detail"] == "give a source name or a database URL"

    proj = client.post(f"{SD}/introspect", json={"name": "core db", "connection": "core"}).json()
    pid = proj["id"]
    assert client.get(f"{SD}/{pid}").json()["snapshot"]["tables"]
    r = client.put(f"{SD}/{pid}/mapping", json={"mapping": proj["mapping"], "connection": "postgresql://u:pw@h/db"})
    assert r.status_code == 400 and "contains a password" in r.json()["detail"]
    r = client.put(f"{SD}/{pid}/mapping", json={"mapping": proj["mapping"], "connection": ""})
    assert r.status_code == 200 and r.json()["connection"] == ""
    r = client.post(f"{SD}/{pid}/materialize")
    assert r.status_code == 400 and "no database connection" in r.json()["detail"]
    assert client.get(f"{SD}/{pid}/data.nt").status_code == 400

    fake_llm.handlers["MappingSuggestions"] = lambda s, u: {"tables": [
        {"table": "customers", "class_name": "Client", "label_column": "full_name"}]}
    sug = client.post(f"{SD}/{pid}/suggest").json()
    t = sug["mapping"]["tables"][0]
    assert (t["class_name"], t["matched_by"], t["label_column"]) == ("Client", "llm", "full_name")

    client.put(f"{SD}/{pid}/mapping", json={"mapping": sug["mapping"], "connection": "core"})
    monkeypatch.setattr(api_s, "materialize", lambda *a, **k: {"errors": ["table customers: no such table"]})
    r = client.get(f"{SD}/{pid}/data.nt")
    assert r.status_code == 400 and r.json()["detail"] == "table customers: no such table"
    assert "core-db-r2rml.ttl" in client.get(f"{SD}/{pid}/r2rml.ttl").headers["content-disposition"]

    assert client.delete(f"{SD}/{pid}").status_code == 204
    assert client.get(f"{SD}/{pid}").status_code == 404


def test_structured_introspection_failure_is_redacted(client, monkeypatch):
    import graphbuilder.api_structured as api_s

    client.post("/api/workspaces", json={"id": "sd", "name": "sd"})

    def boom(*a, url="", om_token="", **k):
        raise RuntimeError(f"could not connect to {url} with token {om_token}\nstack...")

    monkeypatch.setattr(api_s, "introspect", boom)
    r = client.post(f"{SD}/introspect", json={"name": "x", "url": "postgresql://h/db", "origin": "openmetadata",
                                              "om_token": "sekrit"})
    assert r.status_code == 400
    assert r.json()["detail"] == "introspection failed: could not connect to *** with token ***"
