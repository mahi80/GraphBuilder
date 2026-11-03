"""End to end through the HTTP API, as Azure Data Factory and the retrieval pipeline use it:

POST /api/rag/sync -> worker runs the job -> GET /api/rag/jobs/summary until finished -> graph built from titles and
text (metadata fields empty, as on Polarion) -> POST /api/rag/retrieve finds a topic the index alone misses, through a
cross-reference -> GET /api/rag/profile -> OKF bundle exported to Blob Storage (Azurite, when available)."""

import json

import pytest

from graphbuilder import jobs
from graphbuilder.rag.sources import SourcesFile

FIELDS = {"id": "chunk_id", "text": "content", "parent": "topic_id", "url": "url", "title": "title",
          "breadcrumb": ["book_title", "chapter_title", "title"], "product": "product", "version": "version"}
META = {
    "entities": [{"field": "application", "class": "Application"},
                 {"field": "book_title", "class": "Book", "scope": "book_id"},
                 {"field": "chapter_title", "class": "Chapter", "scope": "book_id"}],
    "topic": {"id": "topic_id", "name": "title", "type": "topic_type"},
    "relations": [{"from": "topic", "relation": "inChapter", "to": "chapter_title"}],
    "content": {},
}


def doc(cid, topic, title, text, chapter="Sign Documents"):
    return {"chunk_id": cid, "topic_id": topic, "title": title, "topic_type": "concept", "content": text,
            "book_id": "b1", "book_title": "Administrator and User Help", "chapter_title": chapter,
            "url": f"https://docs/pl/{cid}", "application": [], "command_context": "[]",
            "product": "Polarion", "version": "2612"}


DOCS = [
    doc("rc_chunk_0", "rc", "Regulatory compliance",
        "Regulatory compliance: record who approved each specification. Electronic signatures comply with "
        "21 CFR Part 11. Configure this in the  Document workflow configuration ."),
    doc("wf_chunk_0", "wf", "Document workflow configuration",
        "Open <menucascade><uicontrol>Administration</uicontrol><uicontrol>Documents</uicontrol>"
        "<uicontrol>Workflow</uicontrol></menucascade> and require signatures on the Mark Approved action."),
    doc("tr_chunk_0", "tr", "Test runs", "Test runs record the execution of test cases.", chapter="Testing"),
    doc("in_chunk_0", "in", "Install on Windows", "Run the installer and choose a folder.", chapter="Installation"),
]


def test_adf_style_sync_then_retrieve_with_graph(client, tmp_path, monkeypatch, request):
    f = tmp_path / "pl.jsonl"
    f.write_text("\n".join(json.dumps(d) for d in DOCS))
    cfg = SourcesFile(fields=FIELDS, metadata=META, seed_tiers=[["Concept", "Topic", "Chapter", "Book"],
                                                                ["Standard", "MenuPath", "UIElement", "Term"]],
                      indexes=[{"jsonl": str(f), "name": "techdocs-polarion-2612", "product": "Polarion",
                                "version": "2612", "workspace": "polarion"}])
    monkeypatch.setattr("graphbuilder.api_rag._cfg", lambda: cfg)
    monkeypatch.setattr("graphbuilder.rag.service.sources", lambda: cfg)

    # 1. scheduler starts the sync and polls one summary
    start = client.post("/api/rag/sync", json={"workspace": "polarion"})
    assert start.status_code == 202
    ids = start.json()["job_ids"]
    assert client.get("/api/rag/jobs/summary", params={"ids": ids}).json()["finished"] is False
    assert jobs.drain() == 1                                              # the gb-worker replica runs it
    summ = client.get("/api/rag/jobs/summary", params={"ids": ids}).json()
    assert summ["finished"] and summ["succeeded"], summ

    # 2. the graph came from titles and text (no application metadata at all)
    g = client.get("/api/workspaces/polarion/graph/export").json()
    names = {(n["class_name"], n["name"]) for n in g["nodes"]}
    assert ("Concept", "Regulatory compliance") in names and ("Standard", "21 CFR Part 11") in names
    assert ("MenuPath", "Administration > Documents > Workflow") in names
    assert any(e["relation"] == "refersTo" for e in g["edges"])

    # 3. the retrieval pipeline's call: the workflow topic shares no words with the question, the graph adds it
    body = {"query": "regulatory compliance record", "product": "Polarion", "version": "2612",
            "top_k": 5, "rerank": "off"}
    idx_only = client.post("/api/rag/retrieve", json={**body, "use_graph": False}).json()
    fused = client.post("/api/rag/retrieve", json=body).json()
    assert fused["results"][0]["parent_id"] == "rc"
    assert "wf" not in [r["parent_id"] for r in idx_only["results"]]
    wf = [r for r in fused["results"] if r["parent_id"] == "wf"]
    assert wf and "graph" in wf[0]["reasons"]

    # 4. profile of the same index (reads only)
    prof = client.get("/api/rag/profile", params={"workspace": "polarion", "sample": 50}).json()
    assert prof["summary"]["chunks"] == 4 and prof["indexes"][0]["fill"]["application"] == 0.0

    # 5. OKF bundle to Blob Storage, when Azurite is available
    try:
        request.getfixturevalue("blob_env")
    except pytest.skip.Exception:           # Azurite not installed: the API flow above still counts
        return
    r = client.post("/api/workspaces/polarion/export/okf/blob")
    assert r.status_code == 200 and r.json()["blob"].startswith("okf/polarion/")
