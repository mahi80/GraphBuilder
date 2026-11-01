"""Bulk / automatic building: folder ingestion, consensus ontology induction, autobuild, CLI."""

import json
from pathlib import Path

import pytest

from graphbuilder import cli, jobs
from graphbuilder.config import get_settings
from graphbuilder.llm import FakeLLM, set_llm

from .conftest import fake_extract

DOCS = {
    "a/hdfc.txt": "HDFC Bank Ltd is a private sector bank headquartered in Mumbai. HDFC Bank is regulated by the Reserve Bank of India (RBI).",
    "a/regalia.md": "HDFC Bank offers the Regalia Credit Card, a premium card product.",
    "b/rbi.txt": "The RBI issued the Master Direction on Credit Cards on 2022-04-21. This direction applies to HDFC Bank.",
    "b/puri.txt": "HDFC Bank Limited reported strong growth. Aditya Puri served as director of HDFC Bank Limited.",
    "b/broken.pdf": "%PDF-1.4 this is not really a pdf",
    "b/ignore.exe": "MZ",
}


def schema_rounds():
    """Each induction round proposes slightly different names, like a real LLM would."""
    rounds = iter([
        {"classes": [{"name": "CreditCard", "parent": "FinancialProduct", "properties": [{"name": "annualFee", "datatype": "float"}]},
                     {"name": "LoanAccount", "parent": "FinancialProduct"}],
         "relations": [{"name": "issuedTo", "domain": "CreditCard", "range": "Person", "view": "entity"}]},
        {"classes": [{"name": "CreditCardProduct", "parent": "FinancialProduct", "properties": [{"name": "annualFee", "datatype": "float"}]}],
         "relations": [{"name": "issuedTo", "domain": "CreditCardProduct", "range": "Person", "view": "entity"}]},
        {"classes": [{"name": "CreditCard", "parent": "FinancialProduct"}, {"name": "Branch", "parent": "Location"}],
         "relations": [{"name": "rewardsPartner", "domain": "CreditCard", "range": "Organization", "view": "entity"}]},
    ] * 10)
    return lambda system, user: next(rounds)


@pytest.fixture
def inbox(tmp_path, monkeypatch):
    for rel, text in DOCS.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    monkeypatch.setattr(get_settings(), "inbox_dir", str(tmp_path))
    return tmp_path


@pytest.fixture
def bulk_llm(client):
    set_llm(FakeLLM({"ExtractionResult": fake_extract, "SchemaProposal": schema_rounds(),
                     "text": lambda s, u: "ok [F1]"}))
    yield
    set_llm(None)


def test_consensus_induction_merges_and_filters(client, bulk_llm, inbox):
    client.post("/api/workspaces", json={"id": "bulk", "name": "Bulk", "seed": "bfsi"})
    r = client.post("/api/workspaces/bulk/documents/inbox", json={"path": "", "extract": False}).json()
    jobs.drain()
    job = client.get(f"/api/workspaces/bulk/jobs/{r['job_id']}").json()
    assert job["result"]["ingested"] == 4 and job["result"]["failed"] == 1  # broken.pdf; .exe ignored

    jid = client.post("/api/workspaces/bulk/ontology/induce", json={"rounds": 3, "min_support": 2}).json()["job_id"]
    jobs.drain()
    res = client.get(f"/api/workspaces/bulk/jobs/{jid}").json()["result"]
    prop = res["proposal"]
    assert [c["name"] for c in prop["classes"]] == ["CreditCard"]          # CreditCardProduct merged in
    assert res["merged"] == {"CreditCardProduct": "CreditCard"}
    assert res["support"]["CreditCard"] == 3
    assert "LoanAccount" in res["rejected_low_support"] and "Branch" in res["rejected_low_support"]
    assert [r["name"] for r in prop["relations"]] == ["issuedTo"]            # 2 votes, domain resolved
    assert prop["relations"][0]["domain"] == "CreditCard"
    assert prop["classes"][0]["properties"][0]["name"] == "annualFee"
    assert "applied_version" not in res                                      # review first by default


def test_autobuild_end_to_end_via_api(client, bulk_llm, inbox):
    client.post("/api/workspaces", json={"id": "auto", "name": "Auto", "seed": "bfsi"})
    jid = client.post("/api/workspaces/auto/autobuild",
                      json={"path": "", "rounds": 3, "min_support": 2, "auto_approve_threshold": 0.9}).json()["job_id"]
    jobs.drain()
    res = client.get(f"/api/workspaces/auto/jobs/{jid}").json()["result"]
    assert res["ingest"]["ingested"] == 4 and res["extraction_jobs"] == 4
    assert res["induce"]["applied_version"] == 2
    onto = client.get("/api/workspaces/auto/ontology").json()["ontology"]
    assert "CreditCard" in {c["name"] for c in onto["classes"]}

    prog = client.get("/api/workspaces/auto/progress").json()
    assert prog["documents"] == {"done": 4} and prog["pending_chunks"] == 0
    assert prog["auto_approved"] > 0
    stats = client.get("/api/workspaces/auto/stats").json()
    assert stats["graph"]["nodes"] >= 4
    # only verified, valid, >=0.9 facts were auto-approved; the hallucinated ones wait for review
    pending = client.get("/api/workspaces/auto/candidates").json()["items"]
    assert pending and all(not c["evidence_verified"] or c["errors"] or c["confidence"] < 0.9 for c in pending)
    # QA sample of auto-approved facts
    qa = client.get("/api/workspaces/auto/candidates", params={"status": "approved", "reviewer": "system:auto",
                                                               "sample": True, "limit": 3}).json()
    assert len(qa["items"]) == 3 and all(i["reviewer"] == "system:auto" for i in qa["items"])


def test_inbox_path_traversal_blocked(client, inbox):
    client.post("/api/workspaces", json={"id": "safe", "name": "Safe"})
    r = client.post("/api/workspaces/safe/documents/inbox", json={"path": "../../etc"})
    assert r.status_code == 422
    listing = client.get("/api/inbox").json()
    assert {f["path"] for f in listing["folders"]} >= {"", "a", "b"}


def test_cli_autobuild_and_export(client, bulk_llm, inbox, tmp_path, capsys):
    cli.main(["autobuild", str(inbox), "--ws", "clix", "--seed", "bfsi", "--rounds", "3", "--auto-approve", "0.9"])
    out = capsys.readouterr().out
    assert "created workspace clix" in out and "queued 4 documents" in out and "applied as ontology v2" in out
    jobs.drain()
    cli.main(["status", "--ws", "clix"])
    st = json.loads(capsys.readouterr().out.split(" ", 1)[1])
    assert st["documents"] == {"done": 4} and st["auto_approved"] > 0
    target = tmp_path / "g.ttl"
    cli.main(["export", "--ws", "clix", "-o", str(target)])
    assert Path(target).read_text().count("prov:wasDerivedFrom") > 0
