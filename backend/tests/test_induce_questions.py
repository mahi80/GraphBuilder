"""Question-guided ontology induction: real user questions steer the sample and the schema proposals."""

from pathlib import Path

import pytest

from graphbuilder import cli, jobs
from graphbuilder.config import get_settings
from graphbuilder.llm import FakeLLM, set_llm
from graphbuilder.pipeline.induce import question_terms

from .test_bulk import DOCS, schema_rounds


@pytest.fixture
def recorded(client, tmp_path, monkeypatch):
    for rel, text in DOCS.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    monkeypatch.setattr(get_settings(), "inbox_dir", str(tmp_path))
    llm = FakeLLM({"SchemaProposal": schema_rounds(), "text": lambda s, u: "ok"})
    set_llm(llm)
    client.post("/api/workspaces", json={"id": "qs", "name": "Questions", "seed": "bfsi"})
    client.post("/api/workspaces/qs/documents/inbox", json={"path": "", "extract": False})
    jobs.drain()
    yield llm
    set_llm(None)


def schema_prompts(llm):
    return [u for key, u in llm.calls if key == "SchemaProposal"]


def test_question_terms_pick_the_specific_words():
    assert question_terms("Which credit card does HDFC Bank offer?") == ["credit", "offer"]
    assert question_terms("what is it?") == []


def test_questions_reach_every_round_and_pull_matching_chunks(client, recorded):
    questions = ["Which premium card does the bank offer?", "Who regulates HDFC Bank?",
                 "When was the Master Direction on Credit Cards issued?", "  ", "Who regulates HDFC Bank?"]
    jid = client.post("/api/workspaces/qs/ontology/induce",
                      json={"rounds": 3, "chunks_per_round": 2, "min_support": 2, "seed": 7,
                            "questions": questions}).json()["job_id"]
    jobs.drain()
    res = client.get(f"/api/workspaces/qs/jobs/{jid}").json()["result"]
    assert res["questions_used"] == 3  # blank and duplicate dropped by the API
    assert res["question_chunks"] >= 2
    assert "guided by 3 user questions" in res["proposal"]["rationale"]
    prompts = schema_prompts(recorded)
    assert len(prompts) == 3 and all("QUESTIONS USERS ACTUALLY ASK" in p for p in prompts)
    asked = "\n".join(prompts)
    assert all(q in asked for q in questions[:3])
    assert "Regalia Credit Card" in asked  # the chunk matching "premium card ... offer" was sampled


def test_without_questions_nothing_changes(client, recorded):
    jid = client.post("/api/workspaces/qs/ontology/induce", json={"rounds": 3, "min_support": 2}).json()["job_id"]
    jobs.drain()
    res = client.get(f"/api/workspaces/qs/jobs/{jid}").json()["result"]
    assert res["questions_used"] == 0 and res["question_chunks"] == 0
    assert not any("QUESTIONS USERS ACTUALLY ASK" in p for p in schema_prompts(recorded))
    assert [c["name"] for c in res["proposal"]["classes"]] == ["CreditCard"]


def test_autobuild_passes_questions(client, recorded):
    jid = client.post("/api/workspaces/qs/autobuild",
                      json={"rounds": 3, "min_support": 2, "questions": ["Who regulates HDFC Bank?"]}).json()["job_id"]
    jobs.drain()
    res = client.get(f"/api/workspaces/qs/jobs/{jid}").json()["result"]
    assert res["induce"]["questions_used"] == 1


def test_cli_reads_a_questions_file(client, recorded, tmp_path, capsys):
    qfile = Path(tmp_path) / "questions.txt"
    qfile.write_text("# top questions from the search logs\nWho regulates HDFC Bank?\n\nWhich premium card is offered?\n")
    cli.main(["induce", "--ws", "qs", "--rounds", "3", "--min-support", "2", "--questions", str(qfile)])
    out = capsys.readouterr().out
    assert "questions=2" in out


def test_induced_proposal_can_be_reviewed_and_applied_selectively(client, recorded):
    jid = client.post("/api/workspaces/qs/ontology/induce", json={"rounds": 3, "min_support": 2}).json()["job_id"]
    jobs.drain()
    prop = client.get(f"/api/workspaces/qs/jobs/{jid}").json()["result"]["proposal"]
    r = client.post("/api/workspaces/qs/ontology/apply-proposal",
                    json={"job_id": jid, "classes": [c["name"] for c in prop["classes"]],
                          "relations": [x["name"] for x in prop["relations"]]})
    assert r.status_code == 200, r.text
    onto = client.get("/api/workspaces/qs/ontology").json()["ontology"]
    assert "CreditCard" in {c["name"] for c in onto["classes"]}
    assert "issuedTo" in {x["name"] for x in onto["relations"]}
