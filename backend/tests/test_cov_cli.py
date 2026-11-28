"""CLI: argument dispatch, exit codes and output for ingest/induce/autobuild/status/export/library/structured/work and
every `rag` sub-command (JSONL sources stand in for Azure AI Search / OpenSearch)."""

import argparse
import json
import zipfile
from types import SimpleNamespace

import pytest

from graphbuilder import cli, jobs
from graphbuilder.db import Job, MappingProject, session_scope
from graphbuilder.ontology.model import Ontology
from graphbuilder.rag.sources import SourcesFile

from .conftest import DOC1, DOC2
from .test_rag import _build
from .test_retrieve import _cfg as se_cfg


def run(*argv):
    cli.main([str(a) for a in argv])


def exit_of(*argv):
    with pytest.raises(SystemExit) as e:
        run(*argv)
    return e.value.code


@pytest.fixture
def ws(client):
    client.post("/api/workspaces", json={"id": "c1", "name": "c1", "seed": "bfsi"})
    return client


@pytest.fixture
def folder(tmp_path):
    d = tmp_path / "docs"
    (d / "sub").mkdir(parents=True)
    (d / "a.txt").write_text(DOC1)
    (d / "sub" / "b.md").write_text(DOC2)
    return d


@pytest.fixture
def use_sources(monkeypatch):
    def setter(cfg):
        monkeypatch.setattr("graphbuilder.rag.service.sources", lambda: cfg)
        return cfg
    return setter


# ── ingest / induce / extract / autobuild / status ──────────────────────────

def test_ingest_requires_existing_workspace_and_folder(client, folder, tmp_path):
    assert "workspace 'ghost' does not exist" in exit_of("ingest", folder, "--ws", "ghost")
    assert "not a folder" in exit_of("ingest", tmp_path / "missing", "--ws", "ghost", "--create")


def test_ingest_non_recursive_then_extract(client, folder, capsys):
    run("ingest", folder, "--ws", "c2", "--seed", "bfsi", "--no-recursive")
    out = capsys.readouterr().out
    assert "created workspace c2 with seed bfsi" in out
    assert json.loads(out.split("\n", 1)[1])["seconds"] >= 0
    with session_scope() as s:
        assert s.query(Job).filter_by(workspace_id="c2", kind="extract_document").count() == 0
    run("extract", "--ws", "c2")
    assert "(all facts go to Review)" in capsys.readouterr().out


def test_induce_failure_exits_with_first_error_line(ws, monkeypatch):
    def broken(job_id):
        with session_scope() as s:
            j = s.get(Job, job_id)
            j.status, j.error = "failed", "LLMError: model offline\nTraceback ..."

    monkeypatch.setattr(jobs, "run_job", broken)
    assert exit_of("induce", "--ws", "c1") == "job failed: LLMError: model offline"


def test_induce_reports_rejected_and_not_applied(ws, monkeypatch, capsys):
    result = {"rounds": 2, "sampled_documents": 3, "support": {"Card": 3},
              "proposal": {"classes": [{"name": "Card"}, {"name": "Fee"}],
                           "relations": [{"domain": "Card", "name": "hasFee", "range": "Fee"}]},
              "rejected_low_support": ["Lounge", "Reward"], "applied_version": None}

    def done(job_id):
        with session_scope() as s:
            j = s.get(Job, job_id)
            j.status, j.result = "done", result

    monkeypatch.setattr(jobs, "run_job", done)
    run("induce", "--ws", "c1", "--rounds", "2", "--seed-rng", "7")
    out = capsys.readouterr().out
    assert "classes  (+2): Card[3], Fee[?]" in out and "Card-hasFee->Fee" in out
    assert "rejected (low support): Lounge, Reward" in out and "not applied" in out
    with session_scope() as s:
        j = s.query(Job).filter_by(workspace_id="c1", kind="induce_ontology").one()
        assert j.params["seed"] == 7 and j.worker == "cli"


def test_autobuild_with_library_pack_and_no_induce(client, folder, monkeypatch, capsys):
    import graphbuilder.ontology.library as lib

    pack = Ontology(classes=[{"name": "Loan"}, {"name": "Borrower"}])
    imported = []

    def fake_import(pack_id):
        imported.append(pack_id)
        return pack, SimpleNamespace(classes=2, relations=0, datatype_properties=0), \
            SimpleNamespace(files=["a.ttl"], unresolved=[])

    monkeypatch.setattr(lib, "import_pack", fake_import)
    run("autobuild", folder, "--ws", "ab", "--library", "test-loans", "--no-induce", "--auto-approve", "0.8")
    out = capsys.readouterr().out
    assert imported == ["test-loans"] and "importing ontology pack test-loans" in out
    assert "saved ontology v1 for workspace ab (2 classes)" in out
    assert "2/3" not in out and "queued 2 documents for extraction (auto-approve >= 0.8)" in out


def test_status_watch_polls_until_done(client, monkeypatch, capsys):
    states = iter([{"pending_chunks": 5}, {"pending_chunks": 0}])
    sleeps = []
    monkeypatch.setattr(cli, "_status", lambda ws: next(states))
    monkeypatch.setattr(cli.time, "sleep", sleeps.append)
    run("status", "--ws", "c1", "--watch", "--interval", "3")
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 2 and sleeps == [3] and '"pending_chunks": 0' in lines[1]


def test_sync_line_formats_progress(capsys):
    cli._sync_line({"source": "tc", "seen": 500, "total": 2000, "rate_per_s": 25.0, "eta_s": 600,
                    "new_chunks": 450, "deduplicated": 50})
    out = capsys.readouterr().out
    assert "tc: 500 of 2,000 (25%) · 25/s · ~10 min left · 450 new · 50 dedup" in out and out.endswith("\r")
    cli._sync_line({"seen": 7})
    assert "7 · 0/s · 0 new · 0 dedup" in capsys.readouterr().out


# ── export / library / rebuild ──────────────────────────────────────────────

def test_export_json_okf_dir_and_zip(ws, tmp_path, capsys):
    ws.post("/api/workspaces/c1/documents/text", json={"title": "d", "text": DOC1})
    jobs.drain()
    items = ws.get("/api/workspaces/c1/candidates", params={"limit": 500}).json()["items"]
    ws.post("/api/workspaces/c1/candidates/bulk",
            json={"ids": [c["id"] for c in items if not c["errors"]], "action": "approve"})
    capsys.readouterr()
    run("export", "--ws", "c1", "--format", "json")
    data = json.loads(capsys.readouterr().out)
    assert any(n["name"] == "HDFC Bank Ltd" for n in data["nodes"]) and data["edges"]
    run("export", "--ws", "c1", "--format", "okf", "-o", tmp_path / "bundle")
    out = capsys.readouterr().out
    assert out.startswith("wrote OKF bundle") and any((tmp_path / "bundle").iterdir())
    run("export", "--ws", "c1", "--format", "okf", "-o", tmp_path / "b.zip")
    assert zipfile.ZipFile(tmp_path / "b.zip").namelist()


def test_library_usage_and_dry_run(client, monkeypatch, capsys):
    import graphbuilder.ontology.library as lib

    monkeypatch.setattr(lib, "import_pack", lambda p: (Ontology(), SimpleNamespace(
        classes=4, relations=1, datatype_properties=2), SimpleNamespace(files=[1, 2], unresolved=["x"])))
    assert exit_of("library", "import").startswith("usage: library import")
    run("library", "import", "pk", "--ws", "dry", "--dry-run")
    assert capsys.readouterr().out.strip() == "pk: 2 files, 4 classes, 1 relations, 2 properties, 1 unresolved imports"
    from graphbuilder.db import Workspace

    with session_scope() as s:
        assert s.get(Workspace, "dry") is None                              # dry run never creates the workspace


# ── structured ──────────────────────────────────────────────────────────────

@pytest.fixture
def bank(tmp_path):
    import sqlite3

    p = tmp_path / "bank.db"
    c = sqlite3.connect(p)
    c.executescript("""
    create table customers(customer_id integer primary key, full_name text, segment text);
    create table widgets(wid integer primary key, label text);
    insert into customers values (1,'Asha','retail');
    insert into widgets values (1,'w');
    """)
    c.commit()
    c.close()
    return f"sqlite:///{p}"


def _pid(out):
    return next(ln.split()[2] for ln in out.splitlines() if ln.startswith("mapping project"))


def test_structured_list_llm_apply_twice_and_missing(ws, bank, capsys, fake_llm):
    fake_llm.handlers["MappingSuggestions"] = lambda s, u: {"tables": [
        {"table": "widgets", "class_name": "Gadget", "parent": "Product", "label_column": "label"}]}
    run("structured", "introspect", "--ws", "c1", "--name", "core", "--url", bank, "--llm")
    out = capsys.readouterr().out
    pid = _pid(out)
    assert "Gadget" in out and "[llm]" in out and "note:" not in out
    run("structured", "list", "--ws", "c1")
    listing = capsys.readouterr().out
    assert pid in listing and "core" in listing and "2/2 tables" in listing
    run("structured", "apply", pid, "--ws", "c1")
    assert "classes" in capsys.readouterr().out
    run("structured", "apply", pid, "--ws", "c1")
    assert capsys.readouterr().out.strip() == "ontology already covers this mapping"
    assert "not found in c1" in exit_of("structured", "export", "nope", "--ws", "c1")
    assert "not found in other" in exit_of("structured", "export", pid, "--ws", "other")


def test_structured_without_stored_connection(ws, bank, monkeypatch, capsys, tmp_path):
    from graphbuilder.structured import service as svc
    from graphbuilder.structured.sources import SchemaSnapshot, SourceColumn, SourceTable

    snap = SchemaSnapshot(source="openmetadata", location="om:pg.bank.core", tables=[
        SourceTable(name="clients", primary_key=["id"], columns=[SourceColumn(name="id", primary_key=True),
                                                                  SourceColumn(name="name")])])
    seen = {}
    monkeypatch.setattr(svc, "from_openmetadata", lambda *a, **k: seen.update(k) or snap)
    run("structured", "introspect", "--ws", "c1", "--om-schema", "pg.bank.core", "--tables", "clients")
    out = capsys.readouterr().out
    assert "note: no stored connection" in out and seen["tables"] == ["clients"]
    pid = _pid(out)
    with session_scope() as s:
        assert s.get(MappingProject, pid).connection == ""
    assert "no database connection" in exit_of("structured", "load", pid, "--ws", "c1", "--nt", tmp_path / "x.nt")


# ── work ────────────────────────────────────────────────────────────────────

def test_work_runs_the_worker(client, monkeypatch):
    from graphbuilder import worker

    calls = []
    monkeypatch.setattr(worker, "init_engine", lambda: calls.append("init"))
    monkeypatch.setattr(worker, "worker_loop", lambda stop: calls.append(("loop", stop.is_set())))
    monkeypatch.setattr(worker.signal, "signal", lambda *a: None)
    run("work")
    assert calls == ["init", ("loop", False)]


# ── rag ─────────────────────────────────────────────────────────────────────

def test_rag_list_and_requires_ws(client, tmp_path, use_sources, capsys):
    cfg = se_cfg(tmp_path)
    cfg.indexes[1].enabled = False
    use_sources(cfg)
    run("rag", "list")
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 3 and lines[0].split()[:3] == ["se_2027", "jsonl", "ws=se"] and "(disabled)" in lines[1]
    assert exit_of("rag", "estimate") == "rag estimate needs --ws"


def test_rag_unknown_action_exits(client, use_sources, tmp_path):
    use_sources(se_cfg(tmp_path))
    with pytest.raises(SystemExit, match="unknown rag action bogus"):
        cli.cmd_rag(argparse.Namespace(action="bogus", ws="x"))


def test_rag_preflight_ok_json_and_failure(client, tmp_path, use_sources, capsys):
    client.post("/api/workspaces", json={"id": "se", "name": "se"})
    use_sources(se_cfg(tmp_path))
    assert exit_of("rag", "preflight", "--sample", "3") == 0
    out = capsys.readouterr()
    assert "se_2027" in out.out and "3 index(es)" in out.err and "0 failing" in out.err
    assert exit_of("rag", "preflight", "tc_2412", "--json") == 0
    res = json.loads(capsys.readouterr().out)
    assert [r["source"] for r in res] == ["tc_2412"] and res[0]["kind"] == "jsonl"
    bad = tmp_path / "bad.jsonl"
    bad.write_text(json.dumps({"nothing": "here"}))
    use_sources(SourcesFile(indexes=[{"jsonl": str(bad), "name": "bad", "workspace": "b"}]))
    assert exit_of("rag", "preflight") == 1
    assert "1 failing" in capsys.readouterr().err


def test_rag_profile_csv_json_and_blob(client, tmp_path, use_sources, monkeypatch, capsys):
    from graphbuilder import blobstore

    use_sources(se_cfg(tmp_path))
    assert "no matching indexes" in exit_of("rag", "profile", "--ws", "nobody")
    csv = tmp_path / "p.csv"
    assert exit_of("rag", "profile", "--ws", "se", "--csv", csv) == 0
    out = capsys.readouterr()
    assert "se_2027" in out.out and "profiled se_2026" in out.err and csv.read_text().count("\n") >= 3
    uploads = []
    monkeypatch.setattr(blobstore, "upload", lambda name, data, ct: uploads.append((name, ct)) or {"url": f"mem://{name}"})
    assert exit_of("rag", "profile", "tc_2412", "--json", "--blob") == 0
    out = capsys.readouterr()
    body = json.loads(out.out)
    assert [r["source"] for r in body["indexes"]] == ["tc_2412"] and "summary" in body
    assert [ct for _, ct in uploads] == ["text/csv", "application/json"] and "uploaded mem://" in out.err

    def fail(*a):
        raise blobstore.BlobError("no storage configured")

    monkeypatch.setattr(blobstore, "upload", fail)
    assert exit_of("rag", "profile", "tc_2412", "--blob") == 2
    assert "profile not uploaded: no storage configured" in capsys.readouterr().err


def test_rag_sync_all_by_ws_single_and_failures(client, tmp_path, use_sources, capsys):
    cfg = use_sources(se_cfg(tmp_path))
    assert exit_of("rag", "sync") == "usage: rag sync <source> | --all"
    assert exit_of("rag", "sync", "--all", "--ws", "cad") == "no source writes to workspace 'cad'"
    run("rag", "sync", "--all", "--ws", "se", "--limit", "3")
    res = [json.loads(ln.split("\r")[-1]) for ln in capsys.readouterr().out.splitlines() if "{" in ln]
    assert {r["source"] for r in res} == {"se_2027", "se_2026"} and all(r["workspace"] == "se" for r in res)
    assert next(r for r in res if r["source"] == "se_2027")["new_chunks"] == 3
    run("rag", "sync", "tc_2412")
    assert '"workspace": "tc"' in capsys.readouterr().out
    cfg.indexes[0].jsonl = str(tmp_path / "gone.jsonl")
    msg = exit_of("rag", "sync", "--all")
    assert msg.startswith("1 of 3 source(s) failed: se_2027")


def test_rag_retrieve_text_json_and_errors(client, tmp_path, use_sources, capsys):
    cfg = use_sources(se_cfg(tmp_path))
    from graphbuilder.rag.importer import sync_source

    client.post("/api/workspaces", json={"id": "se", "name": "se"})
    sync_source("se", cfg, cfg.get("se_2027"), "t")
    assert exit_of("rag", "retrieve").startswith("usage: rag retrieve")
    run("rag", "retrieve", "-q", "hole diameter and depth", "--product", "CAD Lite", "--k", "3")
    out = capsys.readouterr()
    assert "scope: CAD Lite 2027 (se_2027)" in out.out and "1. [" in out.out and "t-hole" in out.out
    assert "results in" in out.err
    run("rag", "retrieve", "-q", "hole diameter", "--product", "CAD Lite", "--version", "2027", "--json",
        "--no-graph")
    r = json.loads(capsys.readouterr().out)
    assert r["results"] and all(x["reasons"] == ["index"] for x in r["results"])
    run("rag", "retrieve", "-q", "how do I place a hole?")
    assert "ambiguous, choose one of" in capsys.readouterr().out
    assert exit_of("rag", "retrieve", "-q", "x", "--product", "CAD")


def test_rag_eval_retrieve_modes(client, tmp_path, use_sources, capsys):
    use_sources(se_cfg(tmp_path))
    f = tmp_path / "eval.jsonl"
    f.write_text(json.dumps({"question": "hole diameter", "product": "CAD Lite", "relevant": ["se_2027:h_3"]}) +
                 "\n\n" + json.dumps({"question": "extrude material", "product": "CAD Lite", "relevant": ["e_1"]}))
    assert exit_of("rag", "eval", "--retrieve").startswith("usage: rag eval --retrieve")
    run("rag", "eval", "--retrieve", "--file", f, "--k", "3", "--no-graph")
    out = capsys.readouterr().out
    assert out.startswith("2 questions, k=3") and "recall" in out
    run("rag", "eval", "--retrieve", "--file", f, "--compare", "--json")
    runs = json.loads(capsys.readouterr().out)
    assert len(runs) >= 2 and all("results" in r for r in runs)


def test_rag_estimate_extract_context_eval(client, tmp_path, use_sources, capsys):
    cfg = use_sources(_build(client, tmp_path))
    assert cfg.indexes
    capsys.readouterr()
    run("rag", "estimate", "--ws", "bank", "--workers", "2")
    out = capsys.readouterr().out
    assert "Bank" in out and "unique chunks 3" in out and "with 2 worker(s)" in out
    run("rag", "extract", "--ws", "bank", "--max-chunks", "1")
    assert "queued 0 extraction jobs for 0 chunks" in capsys.readouterr().out     # everything already extracted
    run("rag", "context", "--ws", "bank", "-q", "Who regulates HDFC Bank?", "--product", "Bank", "--version", "2412")
    out = capsys.readouterr().out
    assert out.startswith("Verified facts from the knowledge graph") and "[F1] HDFC Bank" in out
    assert "  chunk bank-2412:2412-0" in out and "bank-2406" not in out          # scoped to the 2412 version
    f = tmp_path / "e.jsonl"
    f.write_text(json.dumps({"question": "Who regulates HDFC Bank?", "relevant": ["2406-0"]}))
    assert exit_of("rag", "eval", "--ws", "bank").startswith("usage: rag eval --ws")
    run("rag", "eval", "--ws", "bank", "--file", f, "--k", "5")
    out = capsys.readouterr().out
    assert out.startswith("1 questions, k=5") and "<- best" in out and "GB_FUSION_GRAPH_WEIGHT" in out


def test_rag_extract_trims_to_max_chunks(client, tmp_path, use_sources, capsys):
    cfg = use_sources(se_cfg(tmp_path))
    from graphbuilder.rag.importer import sync_source

    client.post("/api/workspaces", json={"id": "se", "name": "se", "seed": "bfsi"})
    for name in ("se_2027", "se_2026"):
        sync_source("se", cfg, cfg.get(name), "t")
    run("rag", "extract", "--ws", "se", "--max-chunks", "2", "--product", "CAD Lite", "--auto-approve", "0.9")
    out = capsys.readouterr().out
    assert "extraction jobs for 2 chunks" in out
    with session_scope() as s:
        js = s.query(Job).filter_by(workspace_id="se", kind="extract_document").all()
        assert out.startswith(f"queued {len(js)} ") and 1 <= len(js) <= 2
        assert sum(len(j.params["chunk_ids"]) for j in js) == 2                   # capped across documents
        assert all(j.params["auto_approve_threshold"] == 0.9 for j in js)


def test_rag_index_entities_and_cosmos_check(client, monkeypatch, capsys):
    import graphbuilder.graph as graph_pkg
    import graphbuilder.rag.entity_index as ei

    calls = []
    monkeypatch.setattr(ei, "ensure_index", lambda: calls.append("ensure"))
    monkeypatch.setattr(ei, "push_entities", lambda s, ws: calls.append(ws) or 42)
    run("rag", "index-entities", "--ws", "bank")
    assert calls == ["ensure", "bank"] and "pushed 42 entities" in capsys.readouterr().out
    run("rag", "cosmos-check", "--ws", "chk")
    out = capsys.readouterr().out
    assert "ok   read: ['check A', 'check B']" in out and "ok   traverse: 1" in out and "graph store works" in out
    real = graph_pkg.get_graph_store()

    class Flaky:
        def __getattr__(self, name):
            return getattr(real, name)

        def upsert_edge(self, ws, e):
            raise RuntimeError("partition key missing")

    monkeypatch.setattr(graph_pkg, "get_graph_store", lambda: Flaky())
    assert exit_of("rag", "cosmos-check", "--ws", "chk") == "  FAIL write edge: partition key missing"
