"""Worker entry point, extraction evals, document parsing/chunking, structured mapping service and the build monitor's
less common detection / fix / notify paths."""

import datetime as dt
import json
import signal
import sys

import pytest

from graphbuilder import evals, monitor, worker
from graphbuilder.config import get_settings
from graphbuilder.db import Alert, Candidate, Document, Job, LlmCall, MappingProject, get_flag, now, session_scope, set_flag
from graphbuilder.llm import FakeLLM, set_llm
from graphbuilder.ontology.seeds import load_seed
from graphbuilder.pipeline.ingest import Page, UnsupportedDocument, chunk_pages, parse_document, redact_pii
from graphbuilder.structured.mapping import ColumnMap, Mapping, RelationMap, TableMap
from graphbuilder.structured.service import (
    StructuredError,
    introspect,
    resolve_connection,
    summary,
    touch,
    validate_mapping,
)
from graphbuilder.structured.sources import SchemaSnapshot, SourceColumn, SourceTable

from .test_structured import _om_transport

# ── worker ──────────────────────────────────────────────────────────────────


def test_worker_main_wires_signals_to_stop_event(monkeypatch):
    handlers, seen = {}, {}
    monkeypatch.setattr(worker, "init_engine", lambda: seen.setdefault("init", True))
    monkeypatch.setattr(worker.signal, "signal", lambda sig, fn: handlers.__setitem__(sig, fn))

    def loop(stop):
        seen["stop"] = stop
        assert not stop.is_set()
        handlers[signal.SIGTERM]()
        assert stop.is_set()

    monkeypatch.setattr(worker, "worker_loop", loop)
    worker.main()
    assert seen["init"] and set(handlers) == {signal.SIGTERM, signal.SIGINT}
    seen["stop"].clear()
    handlers[signal.SIGINT](signal.SIGINT, None)
    assert seen["stop"].is_set()


# ── evals ───────────────────────────────────────────────────────────────────

def test_prf_edge_cases():
    assert evals.prf(set(), set())["f1"] == 1.0
    assert evals.prf(set(), {1})["f1"] == 0.0 and evals.prf(set(), {1})["precision"] == 0.0
    r = evals.prf({1, 2, 3, 4}, {1, 2})
    assert (r["precision"], r["recall"], r["f1"], r["tp"]) == (0.5, 1.0, 0.667, 2)


def _gold(tmp_path):
    text = "HDFC Bank Ltd is a private sector bank. HDFC Bank is regulated by the Reserve Bank of India (RBI)."
    g = tmp_path / "gold.jsonl"
    g.write_text(json.dumps({
        "text": text,
        "entities": [{"class_name": "FinancialInstitution", "name": "HDFC Bank Ltd"},
                     {"class_name": "Regulator", "name": "Reserve Bank of India"},
                     {"class_name": "Person", "name": "Sashidhar Jagdishan"}],
        "relations": [{"source": "HDFC Bank Ltd", "relation": "regulatedBy", "target": "Reserve Bank of India"}],
    }) + "\n\n")
    return g


def test_evaluate_against_gold(fake_llm, tmp_path):
    out = evals.evaluate(_gold(tmp_path), "bfsi")
    assert out["entities"] == {"precision": 1.0, "recall": 0.667, "f1": 0.8, "tp": 2, "pred": 2, "gold": 3}
    assert out["relations"]["f1"] == 1.0 and out["relations"]["tp"] == 1


def test_evals_main_quality_gate(fake_llm, tmp_path, monkeypatch, capsys):
    g = str(_gold(tmp_path))
    monkeypatch.setattr(sys, "argv", ["evals", g, "--seed", "bfsi", "--min-f1", "0.5"])
    evals.main()
    assert json.loads(capsys.readouterr().out)["entities"]["f1"] == 0.8
    monkeypatch.setattr(sys, "argv", ["evals", g, "--min-f1", "0.9"])
    with pytest.raises(SystemExit) as e:
        evals.main()
    assert e.value.code == 1


# ── ingest ──────────────────────────────────────────────────────────────────

def _pdf(text: str | None) -> bytes:
    """A one-page PDF built by hand (no PDF library needed); text=None gives a page with no text (a 'scan')."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode() if text else b""
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % off for off in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return out


def test_parse_pdf_html_text_and_unsupported():
    pages = parse_document("report.PDF", _pdf("RBI Master Direction on Credit Cards"))
    assert len(pages) == 1 and pages[0].number == 1 and "Master Direction" in pages[0].text
    assert "Master" in parse_document("noext", _pdf("Master Direction"))[0].text      # sniffed by magic bytes
    with pytest.raises(UnsupportedDocument, match="OCR"):
        parse_document("scan.pdf", _pdf(None))
    html = b"<html><style>p{}</style><script>x()</script><h1>Title</h1><p>A &amp; B</p>line<br/>two</html>"
    (page,) = parse_document("x.htm", html)
    assert page.number is None and "x()" not in page.text and "p{}" not in page.text
    assert "A & B" in page.text and "Title" in page.text and "\n" in page.text
    assert parse_document("notes", b"caf\xc3\xa9 \xff")[0].text.startswith("café")
    with pytest.raises(UnsupportedDocument, match="'.docx'"):
        parse_document("a.docx", b"PK")


def test_chunking_skips_empty_pages_and_splits_long_paragraphs():
    long_para = " ".join(f"Sentence number {i} is here." for i in range(60))       # ~1.7k chars, one paragraph
    pages = [Page(1, "  \n\n "), Page(2, "Intro paragraph.\n\n" + long_para + "\n\nOutro.")]
    chunks = chunk_pages(pages, size=400, overlap=50)
    assert all(c.page == 2 for c in chunks) and chunks[0].text == "Intro paragraph."
    body = chunks[1:-1]
    assert len(body) >= 4 and all(len(c.text) <= 400 for c in body)
    assert all(c.text.endswith(".") for c in body[:-1])                            # cut on sentence boundaries
    assert body[1].text[:20] in body[0].text                                      # overlap between pieces
    assert chunks[-1].text.endswith("Outro.")
    assert [c.seq for c in chunks] == list(range(len(chunks)))
    unbroken = chunk_pages([Page(None, "x" * 1000)], size=300, overlap=0)          # no sentence end: hard cut
    assert [len(c.text) for c in unbroken] == [300, 300, 300, 100]


def test_redact_pii_counts():
    text, counts = redact_pii("Card 4111 1111 1111 1111, PAN ABCPE1234F, mail a@b.co, call +91 9876543210")
    assert counts == {"CARD": 1, "PAN": 1, "EMAIL": 1, "PHONE": 1}
    assert "4111" not in text and "[PAN]" in text


# ── structured service ──────────────────────────────────────────────────────

def test_resolve_connection_requires_a_value():
    with pytest.raises(StructuredError, match="no database connection"):
        resolve_connection("")
    assert resolve_connection("sqlite:///plain.db") == "sqlite:///plain.db"


def test_introspect_openmetadata_qualifies_tables_and_errors(client, monkeypatch):
    import httpx

    client.post("/api/workspaces", json={"id": "om", "name": "om", "seed": "bfsi"})
    onto = load_seed("bfsi")
    transport, seen = _om_transport()
    http = httpx.Client(base_url="http://om", transport=transport, headers={"Authorization": "Bearer tok"})
    with session_scope() as s:
        p = introspect(s, "om", onto, name="core", origin="openmetadata", actor="t", connection="sqlite:///x.db",
                       sql_schema="core", om_url="http://om", om_token="tok", om_database_schema="pg.bank.core",
                       om_client=http)
        assert [t["name"] for t in p.snapshot["tables"]] == ["core.clients", "core.cards"]
        assert p.snapshot["tables"][1]["foreign_keys"][0]["ref_table"] == "core.clients"
        assert p.connection == "sqlite:///x.db" and p.origin == "openmetadata"
        x = summary(p)
        assert (x["tables"], x["name"], x["origin"]) == (2, "core", "openmetadata")
        before = p.updated_at
        touch(p)
        assert p.updated_at >= before

    empty = httpx.Client(base_url="http://om", transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"data": [], "paging": {}})))
    with session_scope() as s:
        with pytest.raises(StructuredError, match="no tables"):
            introspect(s, "om", onto, name="e", origin="openmetadata", actor="t", om_url="http://om",
                       om_database="pg.bank", om_client=empty)
        with pytest.raises(StructuredError, match="source name or a database URL"):
            introspect(s, "om", onto, name="e", origin="database", actor="t")
        with pytest.raises(StructuredError, match="unknown origin"):
            introspect(s, "om", onto, name="e", origin="csv", actor="t")
        assert s.query(MappingProject).count() == 1


def test_validate_mapping_reports_every_problem():
    snap = SchemaSnapshot(source="database", location="x", tables=[
        SourceTable(name="core.customers", columns=[SourceColumn(name="id"), SourceColumn(name="name")]),
        SourceTable(name="core.accounts", columns=[SourceColumn(name="acc"), SourceColumn(name="cust")]),
    ])
    good = TableMap(table="core.customers", class_name="Customer", subject_columns=["id"], label_column="name",
                    columns=[ColumnMap(column="name", property="name")])
    assert validate_mapping(Mapping(tables=[good]), snap) == []
    bad = Mapping(tables=[
        TableMap(table="ghost", class_name="X"),
        TableMap(table="core.accounts", class_name="Account", subject_columns=[], label_column="nope",
                 columns=[ColumnMap(column="acc", property=""), ColumnMap(column="missing", property="m")],
                 relations=[RelationMap(columns=["cust"], ref_table="other.customers", ref_columns=["id", "x"],
                                        relation="owner"),
                            RelationMap(columns=["cust"], ref_table="lost", ref_columns=["id"], relation="r2")]),
    ])
    errs = validate_mapping(bad, snap)
    assert errs == [
        "unknown table ghost",
        "core.accounts: choose subject (key) columns; the table has no primary key",
        "core.accounts: unknown column nope",
        "core.accounts: unknown column missing",
        "core.accounts.owner: column count mismatch",
        "core.accounts: relation to unknown table lost",
        "core.accounts.acc: property name required",
    ]


# ── monitor ─────────────────────────────────────────────────────────────────

@pytest.fixture
def mws(client):
    client.post("/api/workspaces", json={"id": "m2", "name": "m2", "seed": "bfsi"})
    return client


def _kinds(findings):
    return {f.kind: f for f in findings}


def test_aware_and_hint_fallback():
    assert monitor._aware(None) is None
    naive = dt.datetime(2026, 1, 1)
    assert monitor._aware(naive).tzinfo is dt.UTC
    aware = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    assert monitor._aware(aware) is aware
    assert monitor.hint_for("weird").startswith("Check the worker logs")
    assert "OCR" in monitor.hint_for("PDF has no extractable text")


def test_stalled_job_requeued_and_alert_updated(mws):
    old = now() - dt.timedelta(minutes=30)
    with session_scope() as s:
        s.add(Job(id="st1", workspace_id="m2", kind="extract_document", status="running", worker="w1",
                  updated_at=old, params={}))
    monitor.run_workspace("m2")
    with session_scope() as s:
        assert s.get(Job, "st1").status == "queued" and s.get(Job, "st1").worker == ""
        s.get(Job, "st1").status, s.get(Job, "st1").updated_at = "running", old
    monitor.run_workspace("m2")
    with session_scope() as s:
        a = s.query(Alert).filter_by(workspace_id="m2", fingerprint="job_stalled:st1").one()
        assert a.count == 2 and a.auto_action == "Requeued the stalled job." and a.severity == "warning"
        assert s.get(Job, "st1").status == "queued"


def test_llm_error_rate_and_slow_extraction(mws):
    with session_scope() as s:
        for i in range(10):
            s.add(LlmCall(workspace_id="m2", purpose="extract", model="qwen", ok=i >= 3, latency_ms=120_000))
        f = _kinds(monitor.check_llm(s, "m2"))
        assert f["llm_errors"].severity == "warning" and f["llm_errors"].title.startswith("30%")
        assert f["llm_errors"].detail["top"] == [("extract on qwen", 3)]
        assert "median 120s" in f["llm_slow"].title
        for _ in range(10):
            s.add(LlmCall(workspace_id="m2", purpose="chat", model="m", ok=False))
        assert _kinds(monitor.check_llm(s, "m2"))["llm_errors"].severity == "critical"
        assert monitor.check_llm(s, "nobody") == []


def test_invalid_spike_and_domain_range_gap(mws):
    with session_scope() as s:
        for _ in range(20):
            s.add(Candidate(workspace_id="m2", kind="relation", payload={}, evidence_verified=True, evidence="x",
                            errors=["'offers' domain is FinancialInstitution, got Regulator"]))
        f = _kinds(monitor.check_quality(s, "m2", None))
    assert "100% of recent facts break the ontology" in f["invalid_spike"].title
    assert "hallucination_spike" not in f
    assert f["ontology_gap"].detail == {
        "pattern": "'offers' domain is FinancialInstitution but documents use Regulator", "blocked": 20}


def test_failed_and_zero_yield_documents(mws):
    with session_scope() as s:
        s.add(Document(id="dfail", workspace_id="m2", filename="scan.pdf", sha256="1", status="failed",
                       error="PDF has no extractable text (scanned?)"))
        s.add(Document(id="dzero", workspace_id="m2", filename="empty.txt", sha256="2", status="done", n_chunks=4))
        s.add(Job(workspace_id="m2", kind="extract_document", status="done", params={"document_id": "dzero"}))
        f = _kinds(monitor.check_documents(s, "m2"))
    assert "OCR" in f["documents_failed"].suggestion and f["documents_failed"].detail["documents"][0]["id"] == "dfail"
    assert f["zero_yield"].detail == {"documents": ["empty.txt"], "of": 1}


def test_autobuild_without_consensus(mws):
    with session_scope() as s:
        s.add(Job(id="ab1", workspace_id="m2", kind="autobuild", status="done",
                  result={"induce": {"proposal": {"classes": []}, "rejected_low_support": ["A", "B", "C"]}}))
        f = _kinds(monitor.check_ontology(s, "m2"))
    assert f["induction_no_consensus"].detail == {"job_id": "ab1", "rejected": ["A", "B", "C"]}


def test_graph_unreachable_and_backlog(mws, monkeypatch):
    import graphbuilder.graph as graph_pkg

    class Broken:
        def stats(self, ws):
            raise ConnectionError("gremlin down")

    with session_scope() as s:
        s.add_all([Candidate(workspace_id="m2", kind="entity", payload={}, status="approved") for _ in range(5)])
        s.add_all([Candidate(workspace_id="m2", kind="entity", payload={}) for _ in range(500)])
        s.flush()
        monkeypatch.setattr(graph_pkg, "get_graph_store", lambda: Broken())
        assert monitor.check_graph_sync(s, "m2") == []
        (b,) = monitor.check_backlog(s, "m2")
    assert b.kind == "review_backlog" and b.detail == {"pending": 500} and b.severity == "info"


def test_endpoint_reports_missing_ollama_models(mws, monkeypatch):
    monkeypatch.setattr(get_settings(), "llm_provider", "ollama")

    class Ollamaish(FakeLLM):
        def list_models(self):
            return [{"name": "llama3.1:latest"}, {"name": "qwen2.5:7b"}]

    llm = Ollamaish()
    llm.model = "llama3.1"
    llm.routes = {"extract": "qwen2.5:14b", "schema": "anthropic:claude", "chat": "qwen2.5:7b"}
    set_llm(llm)
    (f,) = monitor.check_llm_endpoint()
    assert f.kind == "models_missing" and f.detail == {"missing": ["qwen2.5:14b"]}
    llm.routes["extract"] = "qwen2.5:7b"
    assert monitor.check_llm_endpoint() == []
    set_llm(FakeLLM())
    assert monitor.check_llm_endpoint() == []                               # no list_models -> nothing to check


def test_apply_fix_noops(mws):
    f = monitor.Finding("x", "warning", "t", "s", "fp", {"job_id": "missing"})
    with session_scope() as s:
        set_flag(s, "m2", "auto_approve_paused", {"reason": "earlier"})
        assert monitor.apply_fix(s, "m2", monitor.Finding(**{**f.__dict__, "fix": "pause_auto_approve"})) == ""
        assert get_flag(s, "m2", "auto_approve_paused") == {"reason": "earlier"}
        assert monitor.apply_fix(s, "m2", monitor.Finding(**{**f.__dict__, "fix": "retry_transient"})) == ""
        assert monitor.apply_fix(s, "m2", monitor.Finding(**{**f.__dict__, "fix": "requeue_stalled"})) == ""
        assert monitor.apply_fix(s, "m2", monitor.Finding(**{**f.__dict__, "fix": "unknown"})) == ""


def test_diagnose_skips_and_survives_llm_failure(monkeypatch):
    st = get_settings()
    f = monitor.Finding("job_failed", "critical", "t", "s", "fp")
    assert monitor.diagnose(f, "w") == ""                                    # fake provider: skipped
    monkeypatch.setattr(st, "llm_provider", "ollama")
    assert monitor.diagnose(monitor.Finding("i", "info", "t", "s", "fp"), "w") == ""

    def down(s, u):
        raise RuntimeError("endpoint down")

    set_llm(FakeLLM({"text": down}))
    try:
        assert monitor.diagnose(f, "w") == ""
        set_llm(FakeLLM({"text": lambda s, u: "  " + "x" * 2000}))
        assert monitor.diagnose(f, "w") == "x" * 1200
    finally:
        set_llm(None)


def test_notify_formats_auto_action_and_survives_webhook_errors(monkeypatch, caplog):
    st = get_settings()
    posted = []
    monkeypatch.setattr(st, "alert_webhook_url", "https://hooks.example/x")
    monkeypatch.setattr(monitor.httpx, "post", lambda url, json, timeout: posted.append(json["text"]))
    a = Alert(workspace_id="w", severity="warning", title="Stalled", suggestion="check", auto_action="Requeued.")
    monitor.notify(a)
    assert posted == ["🟠 GraphBuilder [w] Stalled\n→ check\n✔ Requeued."]
    monitor.notify(Alert(workspace_id="w", severity="info", title="i", suggestion="s"))
    assert len(posted) == 1                                                 # info never posts

    def fail(*a, **k):
        raise OSError("dns")

    monkeypatch.setattr(monitor.httpx, "post", fail)
    monitor.notify(a)
    assert "alert webhook failed" in caplog.text
