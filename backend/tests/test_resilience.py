"""Error handling and retries: one sync per index at a time, strict job-id parsing, crash-looping jobs end, sync
failures are visible to schedulers, HTTP retry policy, search errors mapped to 502/503, Cosmos timeouts retried."""

import datetime as dt
import json

import httpx
import pytest

from graphbuilder import http_retry, jobs
from graphbuilder.db import Job, session_scope
from graphbuilder.rag.sources import SourcesFile


def _cfg(tmp_path):
    f = tmp_path / "x.jsonl"
    f.write_text(json.dumps({"chunk_id": "c1", "content": "text"}))
    return SourcesFile(indexes=[
        {"jsonl": str(f), "name": "pl_2612", "product": "ALM", "version": "2612", "workspace": "pl"},
        {"jsonl": str(tmp_path / "missing.jsonl"), "name": "pl_2512", "product": "ALM", "version": "2512",
         "workspace": "pl"}])


def test_sync_reuses_running_job_and_parses_ids(client, tmp_path, monkeypatch):
    monkeypatch.setattr("graphbuilder.api_rag._cfg", lambda: _cfg(tmp_path))
    client.post("/api/workspaces", json={"id": "pl", "name": "pl"})
    first = client.post("/api/rag/sync", json={"source": "pl_2612"}).json()
    again = client.post("/api/rag/sync", json={"source": "pl_2612"}).json()      # e.g. an ADF re-send
    assert again["job_ids"] == first["job_ids"] and again["jobs"][0]["reused"] is True
    r = client.get("/api/rag/jobs/summary", params={"ids": f" {first['job_ids']} , "})
    assert r.status_code == 200 and r.json()["total"] == 1 and r.json()["missing"] == 0
    assert client.get("/api/rag/jobs/summary", params={"ids": " , "}).status_code == 400
    assert client.get("/api/rag/jobs/summary", params={"ids": ",".join(f"j{i}" for i in range(1001))}).status_code == 400
    with session_scope() as s:
        s.get(Job, first["job_ids"]).status = "done"
    third = client.post("/api/rag/sync", json={"source": "pl_2612"}).json()       # finished: a new run is allowed
    assert third["job_ids"] != first["job_ids"]


def test_crash_looping_job_is_failed_not_requeued_forever():
    with session_scope() as s:
        old = dt.datetime.now(dt.UTC) - dt.timedelta(hours=2)
        a = Job(workspace_id="w", kind="rag_sync", params={}, status="running", attempts=1, updated_at=old)
        b = Job(workspace_id="w", kind="rag_sync", params={}, status="running", attempts=jobs.MAX_ATTEMPTS,
                updated_at=old)
        s.add_all([a, b])
        s.flush()
        ida, idb = a.id, b.id
    assert jobs.requeue_stale() == 1
    with session_scope() as s:
        assert s.get(Job, ida).status == "queued"
        jb = s.get(Job, idb)
        assert jb.status == "failed" and "worker lost" in jb.error


def test_sync_all_failure_marks_job_failed(client, tmp_path, monkeypatch):
    monkeypatch.setattr("graphbuilder.rag.service.sources", lambda: _cfg(tmp_path))
    client.post("/api/workspaces", json={"id": "pl", "name": "pl"})
    with session_scope() as s:
        jid = jobs.enqueue(s, "pl", "rag_sync", {}, "t").id                    # no source: every index
    jobs.drain()
    with session_scope() as s:
        j = s.get(Job, jid)
        assert j.status == "failed" and "1 of 2 index(es) failed" in j.error and "pl_2512" in j.error


def test_worker_loop_survives_errors(monkeypatch):
    import threading

    calls = {"n": 0}
    stop = threading.Event()

    def boom():
        calls["n"] += 1
        if calls["n"] >= 2:
            stop.set()
        raise RuntimeError("db down")

    monkeypatch.setattr(jobs, "claim_next", boom)
    jobs.worker_loop(stop, poll_s=0.01)
    assert calls["n"] >= 2                                                     # the loop kept going after an error


def test_http_retry_policy():
    seq = [httpx.ConnectError("x"), httpx.Response(429, headers={"retry-after": "3"}), httpx.Response(200)]
    waits = []

    def send():
        x = seq.pop(0)
        if isinstance(x, Exception):
            raise x
        return x

    r = http_retry.request(send, attempts=5, sleep=waits.append)
    assert r.status_code == 200 and len(waits) == 2 and waits[1] == 3.0           # Retry-After honoured
    waits.clear()
    r = http_retry.request(lambda: httpx.Response(503), attempts=3, sleep=waits.append)
    assert r.status_code == 503 and len(waits) == 2                               # no sleep after the last try
    r = http_retry.request(lambda: httpx.Response(400), attempts=3, sleep=waits.append)
    assert r.status_code == 400 and len(waits) == 2                               # 4xx: returned at once
    with pytest.raises(httpx.ConnectError):
        http_retry.request(lambda: (_ for _ in ()).throw(httpx.ConnectError("down")), attempts=2, sleep=lambda s: None)


def test_retrieve_maps_search_errors(client, monkeypatch):
    def fail(*a, **k):
        raise httpx.HTTPStatusError("x", request=httpx.Request("POST", "http://s"),
                                    response=httpx.Response(429, text="throttled"))

    monkeypatch.setattr("graphbuilder.api_rag._cfg", lambda: SourcesFile())
    monkeypatch.setattr("graphbuilder.api_rag.retrieve", fail)
    r = client.post("/api/rag/retrieve", json={"query": "hello", "product": "ALM"})
    assert r.status_code == 503 and "429" in r.json()["detail"]

    def down(*a, **k):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr("graphbuilder.api_rag.retrieve", down)
    assert client.post("/api/rag/retrieve", json={"query": "hello"}).status_code == 503


def test_cosmos_timeout_is_retried():
    import concurrent.futures

    from graphbuilder.graph.cosmos_gremlin import CosmosGremlinGraphStore

    calls = {"n": 0}

    def submit(graph, script, bindings):
        calls["n"] += 1
        if calls["n"] == 1:
            raise concurrent.futures.TimeoutError()
        return [1]

    st = CosmosGremlinGraphStore("h", "k", "db", submit=submit, timeout_s=1)
    st._drop_client = lambda g: None
    import graphbuilder.graph.cosmos_gremlin as cg
    orig = cg.time.sleep
    cg.time.sleep = lambda s: None
    try:
        assert st.q("ws", "g.V()") == [1] and calls["n"] == 2
    finally:
        cg.time.sleep = orig


def test_shared_client_is_pooled_and_recreated_when_closed():
    a = http_retry.shared_client(7)
    assert http_retry.shared_client(7) is a and http_retry.shared_client(8) is not a
    a.close()
    assert http_retry.shared_client(7) is not a and not http_retry.shared_client(7).is_closed
