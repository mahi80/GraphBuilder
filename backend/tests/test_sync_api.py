"""Scheduler-facing sync API: start per product line, one summary to poll (Azure Data Factory / Container Apps Jobs)."""

import json

from graphbuilder.db import Job, session_scope
from graphbuilder.rag.sources import SourcesFile


def _cfg(tmp_path):
    f = tmp_path / "x.jsonl"
    f.write_text(json.dumps({"chunk_id": "c1", "content": "text"}))
    return SourcesFile(indexes=[
        {"jsonl": str(f), "name": "se_2027", "product": "Solid Edge", "version": "2027", "workspace": "se"},
        {"jsonl": str(f), "name": "se_2026", "product": "Solid Edge", "version": "2026", "workspace": "se"},
        {"jsonl": str(f), "name": "tc_2412", "product": "Teamcenter", "version": "2412", "workspace": "tc"}])


def test_sync_by_workspace_and_summary(client, tmp_path, monkeypatch):
    monkeypatch.setattr("graphbuilder.api_rag._cfg", lambda: _cfg(tmp_path))
    for ws in ("se", "tc"):
        client.post("/api/workspaces", json={"id": ws, "name": ws})
    r = client.post("/api/rag/sync", json={"workspace": "se"})
    assert r.status_code == 202
    body = r.json()
    assert {j["source"] for j in body["jobs"]} == {"se_2027", "se_2026"}
    assert body["job_ids"] == ",".join(j["job_id"] for j in body["jobs"])
    assert client.post("/api/rag/sync", json={"workspace": "nx"}).status_code == 404
    assert client.post("/api/rag/sync", json={"source": "nope"}).status_code == 404

    s1 = client.get("/api/rag/jobs/summary", params={"ids": body["job_ids"]}).json()
    assert s1["total"] == 2 and s1["queued"] == 2 and not s1["finished"] and not s1["succeeded"]
    a, b = body["job_ids"].split(",")
    with session_scope() as s:
        s.get(Job, a).status = "done"
        j = s.get(Job, b)
        j.status, j.error = "failed", "boom\ntrace"
    s2 = client.get("/api/rag/jobs/summary", params={"ids": body["job_ids"]}).json()
    assert s2["finished"] and not s2["succeeded"] and s2["failed"] == 1
    assert s2["failed_jobs"] == [{"job_id": b, "workspace": "se", "error": "boom"}]
    with session_scope() as s:
        s.get(Job, b).status = "done"
    s3 = client.get("/api/rag/jobs/summary", params={"ids": body["job_ids"] + ",unknown"}).json()
    assert s3["finished"] and s3["missing"] == 1 and not s3["succeeded"]       # unknown ids never count as success
