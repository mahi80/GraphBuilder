"""Admin console API: catalog in the database (versions, restore, YAML), connection test, mapping preview, setup
checklist, job retry / cancel, evaluation, integrations (prefilled ADF pipeline) and read-only settings."""

import json

import httpx

from graphbuilder import jobs
from graphbuilder.api_admin import connection_check
from graphbuilder.db import Job, session_scope
from graphbuilder.rag.sources import SourceDef, SourcesFile

FIELDS = {"id": "chunk_id", "text": "content", "parent": "topic_id", "url": "url", "title": "title",
          "breadcrumb": ["book_title", "chapter_title", "title"], "product": "product", "version": "version"}


def _jsonl(tmp_path):
    rows = [{"chunk_id": f"t{i}_chunk_0", "topic_id": f"t{i}", "title": f"Topic {i}", "topic_type": "concept",
             "content": "Complies with 21 CFR Part 11. See  Topic 1 .", "book_id": "b1", "book_title": "Help",
             "chapter_title": "Sign", "url": "", "application": [], "product": "ALM", "version": "2612"}
            for i in range(6)]
    f = tmp_path / "pl.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in rows))
    return str(f)


def _catalog(tmp_path):
    return {"fields": FIELDS, "metadata": {
        "entities": [{"field": "application", "class": "Application"},
                     {"field": "chapter_title", "class": "Chapter", "scope": "book_id"}],
        "topic": {"id": "topic_id", "name": "title", "type": "topic_type"},
        "relations": [{"from": "topic", "relation": "inChapter", "to": "chapter_title"}], "content": {}},
        "indexes": [{"jsonl": _jsonl(tmp_path), "name": "pl-2612", "product": "ALM", "version": "2612",
                     "workspace": "alm"}]}


def test_catalog_versions_restore_yaml_and_index_edits(client, tmp_path):
    assert client.get("/api/admin/rag/config").json()["source"] == "none"
    v1 = client.put("/api/admin/rag/config", json={"config": _catalog(tmp_path), "note": "first"}).json()["version"]
    got = client.get("/api/admin/rag/config").json()
    assert got["source"] == "db" and got["version"] == v1 and got["config"]["indexes"][0]["name"] == "pl-2612"
    assert client.get("/api/rag/sources").status_code == 200          # the rest of the app reads the DB catalog
    bad = client.put("/api/admin/rag/config", json={"config": {"indexes": [{"name": "x"}]}})
    assert bad.status_code == 422 and "invalid catalog" in bad.json()["detail"]
    v2 = client.put("/api/admin/rag/indexes/cad-2412", json={"index": "techdocs-cad-2412", "product": "CAD",
                                                             "version": "2412", "workspace": "cad"}).json()["version"]
    names = [x["name"] for x in client.get("/api/admin/rag/config").json()["config"]["indexes"]]
    assert names == ["pl-2612", "cad-2412"]
    v3 = client.delete("/api/admin/rag/indexes/cad-2412").json()["version"]
    assert client.delete("/api/admin/rag/indexes/nope").status_code == 404
    hist = client.get("/api/admin/rag/config/versions").json()
    assert [h["version"] for h in hist] == [v3, v2, v1] and hist[1]["note"] == "added index cad-2412"
    v4 = client.post("/api/admin/rag/config/restore", json={"version": v2}).json()["version"]
    assert len(client.get("/api/admin/rag/config").json()["config"]["indexes"]) == 2 and v4 > v3
    y = client.get("/api/admin/rag/config/yaml")
    assert y.status_code == 200 and "techdocs-cad-2412" in y.text and "attachment" in y.headers["content-disposition"]
    v5 = client.post("/api/admin/rag/config/yaml", json={"yaml": y.text, "note": "round trip"}).json()["version"]
    assert v5 == v4 + 1
    assert client.post("/api/admin/rag/config/yaml", json={"yaml": "a: [1"}).status_code == 422


def test_connection_test_jsonl_and_azure(client, tmp_path, monkeypatch):
    monkeypatch.setenv("GB_AZURE_SEARCH_KEY", "test-key")
    client.put("/api/admin/rag/config", json={"config": _catalog(tmp_path)})
    r = client.post("/api/admin/rag/test-connection", json={"source": "pl-2612"}).json()
    assert r["ok"] and r["count"] == 6 and any(f["name"] == "title" for f in r["fields"])

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            return httpx.Response(200, json={"fields": [
                {"name": "chunk_id", "type": "Edm.String", "sortable": False, "filterable": True},
                {"name": "content", "type": "Edm.String"},
                {"name": "embedding", "type": "Collection(Edm.Single)", "dimensions": 3072}],
                "semantic": {"configurations": [{"name": "default"}]}})
        return httpx.Response(200, json={"@odata.count": 482113, "value": []})

    cfg = SourcesFile(endpoint="https://svc.search.windows.net", fields=FIELDS, order_by="chunk_id")
    res = connection_check(cfg, SourceDef(index="techdocs-pl"), client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert res["ok"] and res["count"] == 482113 and res["vector_fields"] == ["embedding"]
    assert res["semantic_configs"] == ["default"] and any("not sortable" in w for w in res["warnings"])
    deny = connection_check(cfg, SourceDef(index="x"), client=httpx.Client(transport=httpx.MockTransport(
        lambda req: httpx.Response(403))))
    assert not deny["ok"] and "Search Index Data Reader" in deny["hint"]
    gone = connection_check(cfg, SourceDef(index="x"), client=httpx.Client(transport=httpx.MockTransport(
        lambda req: httpx.Response(404))))
    assert not gone["ok"] and "not found" in gone["error"]


def test_mapping_preview_with_unsaved_config(client, tmp_path):
    cat = _catalog(tmp_path)
    client.put("/api/admin/rag/config", json={"config": cat})
    r = client.post("/api/admin/rag/mapping-preview", json={"source": "pl-2612", "sample": 50, "config": cat}).json()
    assert r["sampled"] == 6 and r["fill"]["application"] == 0.0 and r["fill"]["title"] == 1.0
    assert {"class": "Standard", "name": "21 CFR Part 11", "count": 6} in r["content"]
    assert any(x["relation"] == "inChapter" for x in r["relations"]) and r["xrefs"][0]["text"] == "Topic 1"
    assert any("application" in w for w in r["warnings"])


def test_setup_checklist_jobs_and_eval(client, tmp_path):
    s0 = client.get("/api/admin/setup").json()
    assert s0["total"] == 11 and s0["steps"][0]["status"] == "todo"
    client.put("/api/admin/rag/config", json={"config": _catalog(tmp_path)})
    client.post("/api/admin/rag/test-connection", json={"source": "pl-2612"})
    client.get("/api/rag/preflight", params={"source": "pl-2612"})
    client.get("/api/rag/profile", params={"sample": 20})
    start = client.post("/api/rag/sync", json={"source": "pl-2612"}).json()
    jid = start["jobs"][0]["job_id"]
    assert client.post(f"/api/admin/jobs/{jid}/retry").status_code == 409          # not failed
    jobs.drain()
    rows = client.get("/api/admin/jobs").json()
    assert rows[0]["id"] == jid and rows[0]["status"] == "done" and rows[0]["stats"]["seen"] == 6
    steps = {x["id"]: x for x in client.get("/api/admin/setup").json()["steps"]}
    for sid in ("config", "connections", "preflight", "profile", "mapping", "sync", "graph"):
        assert steps[sid]["status"] in ("done", "warn"), (sid, steps[sid])

    with session_scope() as s:
        q = jobs.enqueue(s, "alm", "rag_sync", {"source": "pl-2612"}, "t")
        f = Job(workspace_id="alm", kind="rag_sync", params={"source": "pl-2612"}, status="failed", error="x")
        s.add(f)
        s.flush()
        qid, fid = q.id, f.id
    assert client.post(f"/api/admin/jobs/{qid}/cancel").json()["status"] == "failed"
    assert client.post(f"/api/admin/jobs/{fid}/retry").json()["status"] == "queued"
    assert client.post(f"/api/admin/jobs/{fid}/cancel").json()["status"] == "failed"   # queued again -> cancellable

    ev = client.post("/api/admin/rag/eval", json={"k": 5, "compare": True, "items": [
        {"question": "21 CFR Part 11 signatures", "product": "ALM", "relevant": ["pl-2612:t1_chunk_0"]}]})
    assert ev.status_code == 200, ev.text
    body = ev.json()
    assert body["questions"] == 1 and {r["mode"] for r in body["runs"]} >= {"index only", "fused"} and body["best"]
    assert client.post("/api/admin/rag/eval", json={"items": [{"question": "x"}]}).status_code == 422
    assert {x["id"]: x for x in client.get("/api/admin/setup").json()["steps"]}["eval"]["status"] == "done"


def test_integrations_pipeline_and_settings(client):
    i = client.get("/api/admin/integrations").json()
    assert i["retrieval_api"]["url"].endswith("/api/rag/retrieve") and len(i["adf"]["steps"]) >= 5
    r = client.get("/api/admin/integrations/adf-pipeline", params={"workspace": "alm"})
    p = json.loads(r.text)["properties"]["parameters"]
    assert p["workspace"]["defaultValue"] == "alm" and p["graphbuilderUrl"]["defaultValue"].startswith("http")
    st = client.get("/api/admin/settings").json()
    assert any(g["name"] == "Retries and timeouts" for g in st["groups"])
    assert all(set(x) == {"name", "set", "where"} for x in st["secrets"])            # never values


def test_packaged_pipeline_matches_deploy_copy():
    from importlib import resources
    from pathlib import Path

    packaged = json.loads(resources.files("graphbuilder.integrations").joinpath("adf_pipeline.json").read_text())
    deploy = json.loads((Path(__file__).parents[2] / "deploy/adf/graphbuilder-index-sync.pipeline.json").read_text())
    assert packaged == deploy


def test_admin_routes_need_admin(client, monkeypatch):
    from graphbuilder.config import get_settings

    st = get_settings()
    monkeypatch.setattr(st, "auth_mode", "local")
    monkeypatch.setattr(st, "local_users", "viewer1:pw:viewer")
    assert client.get("/api/admin/setup").status_code == 401
