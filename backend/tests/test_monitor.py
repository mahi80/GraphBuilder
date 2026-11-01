"""Build monitor agent: detection, diagnosis, safe auto-fixes, dedupe/auto-resolve, webhook, API."""

import pytest

from graphbuilder import jobs, monitor
from graphbuilder.config import get_settings
from graphbuilder.db import Candidate, Job, get_flag, session_scope
from graphbuilder.llm import FakeLLM, set_llm
from graphbuilder.ontology.model import Ontology

from .conftest import DOC1

WS = "/api/workspaces/mon"


@pytest.fixture
def ws(client):
    client.post("/api/workspaces", json={"id": "mon", "name": "Mon", "seed": "bfsi"})
    return client


def alerts(client, status="active"):
    return client.get(f"{WS}/alerts", params={"status": status}).json()


def test_failed_job_alert_with_hint_and_transient_retry(ws):
    with session_scope() as s:
        s.add(Job(id="j1", workspace_id="mon", kind="extract_document", status="failed",
                  error="LLMError: cannot reach Ollama at http://localhost:11434 (ConnectError)", params={}))
    ws.post(f"{WS}/monitor/run")
    a = alerts(ws)["alerts"]
    job_alert = next(x for x in a if x["kind"] == "job_failed")
    assert job_alert["severity"] == "critical" and "ollama serve" in job_alert["suggestion"]
    assert "retried the job once" in job_alert["auto_action"]
    with session_scope() as s:
        assert s.get(Job, "j1").status == "queued"                         # transient -> requeued once
        s.get(Job, "j1").status = "failed"
        s.get(Job, "j1").error = "ConnectError again"
    ws.post(f"{WS}/monitor/run")
    with session_scope() as s:
        assert s.get(Job, "j1").status == "failed"                         # only one automatic retry
    assert next(x for x in alerts(ws)["alerts"] if x["kind"] == "job_failed")["count"] == 2   # deduplicated


def test_hallucination_spike_pauses_auto_approve(ws, monkeypatch):
    monkeypatch.setattr(get_settings(), "auto_approve_threshold", 0.9)
    with session_scope() as s:
        for i in range(25):
            s.add(Candidate(workspace_id="mon", kind="entity", payload={"class_name": "Person", "name": f"p{i}"},
                            evidence="made up", evidence_verified=i < 5, confidence=0.95))
    ws.post(f"{WS}/monitor/run")
    data = alerts(ws)
    spike = next(x for x in data["alerts"] if x["kind"] == "hallucination_spike")
    assert "80%" in spike["title"] and "Paused auto-approve" in spike["auto_action"]
    assert data["auto_approve_paused"]["reason"].startswith("80%")
    # extraction honours the pause: nothing gets auto-approved while paused
    ws.post(f"{WS}/documents/text", json={"title": "d", "text": DOC1})
    jobs.drain()
    assert ws.get(f"{WS}/progress").json()["auto_approved"] == 0
    ws.post(f"{WS}/monitor/resume-auto-approve")
    with session_scope() as s:
        assert get_flag(s, "mon", "auto_approve_paused") is None


def test_ontology_gap_detection(ws):
    with session_scope() as s:
        for i in range(6):
            s.add(Candidate(workspace_id="mon", kind="entity", payload={"class_name": "Handler", "name": f"h{i}"},
                            errors=["unknown class 'Handler'"], evidence="x"))
    ws.post(f"{WS}/monitor/run")
    gap = next(x for x in alerts(ws)["alerts"] if x["kind"] == "ontology_gap")
    assert gap["title"] == "Ontology gap: unknown class 'Handler' (6 facts blocked)"


def test_ontology_shrank_and_restore(ws):
    big = Ontology(classes=[{"name": f"C{i}"} for i in range(30)])
    ws.put(f"{WS}/ontology", json={"ontology": big.model_dump(), "note": "big"})           # v2
    ws.put(f"{WS}/ontology", json={"ontology": {"classes": [{"name": "Only"}]}, "note": "oops"})  # v3
    ws.post(f"{WS}/monitor/run")
    a = next(x for x in alerts(ws)["alerts"] if x["kind"] == "ontology_shrank")
    assert a["severity"] == "critical" and a["detail"]["restore_version"] == 2
    assert ws.post(f"{WS}/ontology/versions/2/restore").json()["version"] == 4
    ws.post(f"{WS}/monitor/run")                                        # condition cleared -> auto-resolved
    assert not [x for x in alerts(ws)["alerts"] if x["kind"] == "ontology_shrank"]
    assert [x for x in alerts(ws, "resolved")["alerts"] if x["kind"] == "ontology_shrank"]


def test_llm_diagnosis_webhook_and_ack(ws, monkeypatch):
    st = get_settings()
    monkeypatch.setattr(st, "llm_provider", "ollama")      # diagnosis is skipped for the fake provider
    monkeypatch.setattr(st, "alert_webhook_url", "https://hooks.example/abc")
    posted = []
    monkeypatch.setattr(monitor.httpx, "post", lambda url, json, timeout: posted.append((url, json)))
    set_llm(FakeLLM({"text": lambda s, u: "Root cause: the extraction model is not installed. Pull it."}))
    with session_scope() as s:
        s.add(Job(id="j2", workspace_id="mon", kind="extract_document", status="failed",
                  error="Ollama model 'qwen2.5:14b' not found — run: ollama pull qwen2.5:14b", params={}))
    monitor.run_workspace("mon")
    a = next(x for x in alerts(ws)["alerts"] if x["kind"] == "job_failed")
    assert a["diagnosis"].startswith("Root cause") and "ollama pull" in a["suggestion"]
    assert posted and "🔴 GraphBuilder [mon]" in posted[0][1]["text"]
    r = ws.post(f"{WS}/alerts/{a['id']}/ack").json()
    assert r["status"] == "acknowledged"
    acts = {e["action"] for e in ws.get(f"{WS}/audit", params={"limit": 200}).json()}
    assert {"monitor.alert", "alert.ack"} <= acts


def test_endpoint_checks(ws, monkeypatch):
    class Down(FakeLLM):
        def list_models(self):
            raise RuntimeError("Connection refused")

    set_llm(Down())
    f = monitor.check_llm_endpoint()
    assert f[0].kind == "llm_unreachable" and f[0].severity == "critical"
