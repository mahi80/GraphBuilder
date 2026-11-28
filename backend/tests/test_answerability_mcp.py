"""Ideas adopted from NVIDIA Auto-Ontology: an answerability verdict on every retrieval (say "not covered" instead
of guessing), a control-vs-treatment evaluation report, and read-only MCP tools for agents."""

import asyncio
import json

import httpx
import pytest

from graphbuilder import jobs
from graphbuilder.mcp_server import (
    TOOLS,
    GBClient,
    check_coverage,
    create_server,
    entity_neighborhood,
    get_entity,
    graph_query,
    list_products,
    retrieve_chunks,
    search_entities,
)
from graphbuilder.rag.evaluate import comparison_report
from graphbuilder.rag.retrieve import Result, assess_coverage, key_terms
from graphbuilder.rag.sources import SourcesFile

FIELDS = {"id": "chunk_id", "text": "content", "parent": "topic_id", "url": "url", "title": "title",
          "breadcrumb": ["book_title", "title"], "product": "product", "version": "version"}
META = {"entities": [{"field": "book_title", "class": "Book"}],
        "topic": {"id": "topic_id", "name": "title", "type": "topic_type"}, "content": {}}


def _docs(tmp_path):
    rows = [
        {"chunk_id": "rc_chunk_0", "topic_id": "rc", "title": "Regulatory compliance", "topic_type": "concept",
         "content": "Electronic signatures comply with 21 CFR Part 11 and FDA rules. See  Electronic signatures .",
         "book_title": "Help", "url": "https://docs/rc", "product": "ALM", "version": "2612"},
        {"chunk_id": "es_chunk_0", "topic_id": "es", "title": "Electronic signatures", "topic_type": "concept",
         "content": "Signatures can be required on workflow actions such as Mark Approved.",
         "book_title": "Help", "url": "https://docs/es", "product": "ALM", "version": "2612"},
        {"chunk_id": "in_chunk_0", "topic_id": "in", "title": "Install", "topic_type": "task",
         "content": "Run the installer.", "book_title": "Setup", "url": "https://docs/in", "product": "ALM",
         "version": "2612"}]
    f = tmp_path / "alm.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in rows))
    return SourcesFile(fields=FIELDS, metadata=META, indexes=[
        {"jsonl": str(f), "name": "alm-2612", "product": "ALM", "version": "2612", "workspace": "alm"}])


@pytest.fixture
def synced(client, tmp_path, monkeypatch):
    cfg = _docs(tmp_path)
    monkeypatch.setattr("graphbuilder.api_rag._cfg", lambda: cfg)
    monkeypatch.setattr("graphbuilder.rag.service.sources", lambda: cfg)
    client.post("/api/rag/sync", json={"workspace": "alm"})
    jobs.drain()
    return cfg


def test_key_terms():
    q = "How does ALM support compliance for medical devices (FDA/ISO 13485:2016) or automotive (ISO 26262)?"
    assert key_terms(q, "ALM") == ["ISO 13485", "ISO 26262", "FDA"]
    assert key_terms('What does "license expired" E1042 mean in CAD 2412?', "CAD") == ["license expired", "E1042"]
    assert key_terms("How do I install it?") == []


def _res(score=None, text="Electronic signatures comply with 21 CFR Part 11"):
    return Result(rank=1, score=1.0, reasons=["index"], index="i", product="ALM", version="1", workspace="w",
                  parent_id="p", chunk_ids=["c"], hit_chunk_ids=["c"], breadcrumb="Help > Sig", title="Signatures",
                  url="", text=text, facts=[], rerank_score=score)


def test_assess_coverage_verdicts():
    assert assess_coverage("anything", [], "off").answerable == "no"
    yes = assess_coverage("How do signatures work with 21 CFR Part 11?", [_res()], "off")
    assert yes.answerable == "yes" and yes.top_score is None
    part = assess_coverage("Does it support ISO 13485 and 21 CFR Part 11?", [_res()], "off")
    assert part.answerable == "partial" and part.missing_terms == ["ISO 13485"]
    low = assess_coverage("signatures?", [_res(score=0.05)], "cohere")
    assert low.answerable == "no" and low.threshold == 0.2 and "below" in low.reason
    assert assess_coverage("signatures?", [_res(score=3.1)], "semantic").answerable == "yes"
    assert assess_coverage("ISO 13485?", [_res(text="")], "off", with_text=False).answerable == "yes"


def test_retrieve_reports_coverage(client, synced):
    r = client.post("/api/rag/retrieve", json={"query": "FDA electronic signatures and ISO 13485", "product": "ALM",
                                               "rerank": "off"}).json()
    assert r["coverage"]["answerable"] == "partial" and r["coverage"]["missing_terms"] == ["ISO 13485"]
    ok = client.post("/api/rag/retrieve", json={"query": "electronic signatures 21 CFR Part 11", "product": "ALM",
                                                "rerank": "off"}).json()
    assert ok["coverage"]["answerable"] == "yes"
    none = client.post("/api/rag/retrieve", json={"query": "anything", "product": "Unknown"})
    assert none.status_code in (200, 400)


def _run(mode, ranks, pm, answerable=None):
    per = [{"question": f"q{i}", "rank": r, "recall": 1.0 if r else 0.0, "answerable": (answerable or {}).get(i, "yes"),
            "missing_terms": ["ISO 13485"] if (answerable or {}).get(i) else []} for i, r in enumerate(ranks)]
    return {"mode": mode, "k": 8, "questions": len(ranks), "per_question": per,
            "results": {"recall": 0.5, "mrr": pm, "parent_recall": 0.6, "parent_mrr": pm, "ms": 120.0}}


def test_comparison_report():
    md = comparison_report([_run("index only", [1, 3, 0, 2], 0.4),
                            _run("fused", [1, 1, 2, 4], 0.6, {2: "partial"}),
                            _run("fused + cohere rerank", [2, 2, 2, 2], 0.5)])
    assert md.startswith("# Retrieval evaluation: index only vs fused")
    assert "| fused (treatment) |" in md and "| index only (control) |" in md
    assert "treatment better on 2, worse on 1, same on 1" in md
    assert "| q2 | – | 2 |" in md and "| q3 | 2 | 4 |" in md
    assert "marked not (fully) covered" in md and "| q2 | partial | ISO 13485 |" in md
    assert comparison_report([]).endswith("No runs.\n")


def test_eval_report_from_cli_and_admin(client, synced, tmp_path, monkeypatch, capsys):
    from graphbuilder import cli

    f = tmp_path / "eval.jsonl"
    f.write_text(json.dumps({"question": "electronic signatures 21 CFR Part 11", "product": "ALM",
                             "relevant": ["alm-2612:rc_chunk_0"]}))
    out = tmp_path / "report.md"
    monkeypatch.setattr(cli, "sources", lambda: synced, raising=False)
    cli.main(["rag", "eval", "--retrieve", "--compare", "--file", str(f), "--report", str(out)])
    assert out.read_text().startswith("# Retrieval evaluation") and "wrote" in capsys.readouterr().err
    client.put("/api/admin/rag/config", json={"config": json.loads(synced.model_dump_json(by_alias=True))})
    r = client.post("/api/admin/rag/eval", json={"items": [json.loads(f.read_text())], "k": 5}).json()
    assert r["report_markdown"].startswith("# Retrieval evaluation")


def test_mcp_tools_against_the_api(client, synced):
    gb = GBClient("http://testserver", token="", client=client)   # the real API through FastAPI's test client
    r = retrieve_chunks(gb, "electronic signatures FDA", product="ALM", top_k=3, max_chars=40)
    assert r["searched"] == ["ALM 2612"] and r["results"][0]["url"].startswith("https://docs/")
    assert all(len(x["text"]) <= 40 for x in r["results"])
    cov = check_coverage(gb, "Is ISO 13485 supported?", product="ALM")
    assert cov["answerable"] in ("partial", "no") and "searched" in cov
    assert list_products(gb)[0]["product"] == "ALM"
    hits = search_entities(gb, "alm", "Regulatory compliance")
    assert hits and hits[0]["name"] == "Regulatory compliance"
    node = get_entity(gb, "alm", hits[0]["id"])
    assert node["name"] == "Regulatory compliance"
    hood = entity_neighborhood(gb, "alm", [hits[0]["id"]], depth=1)
    assert "nodes" in hood
    plan = graph_query(gb, "alm", "Concept", ["Regulatory compliance"], [])
    assert isinstance(plan, dict)
    with pytest.raises(RuntimeError, match="404"):
        get_entity(gb, "alm", "missing")


def test_mcp_auth_errors_and_server_registration():
    deny = GBClient("http://gb", token="x", client=httpx.Client(transport=httpx.MockTransport(
        lambda req: httpx.Response(401, json={"detail": "no"}))))
    assert deny.headers == {"Authorization": "Bearer x"}
    with pytest.raises(PermissionError, match="viewer role"):
        list_products(deny)
    text = GBClient("http://gb", client=httpx.Client(transport=httpx.MockTransport(
        lambda req: httpx.Response(500, text="boom"))))
    with pytest.raises(RuntimeError, match="500: boom"):
        list_products(text)

    s = create_server(deny)
    tools = asyncio.run(s.list_tools())
    assert {t.name for t in tools} == {f.__name__ for f in TOOLS}
    assert all(t.annotations.read_only_hint and not t.annotations.destructive_hint for t in tools)
    assert "gb" not in json.dumps([t.input_schema for t in tools])
