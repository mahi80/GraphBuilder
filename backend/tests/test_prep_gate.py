"""AgentOnto ideas, part 2: generated test questions (preparation phase), silent-error / abstention metrics, and a
regression gate (retention check) before catalog changes are used."""

import json

import pytest

from graphbuilder import jobs
from graphbuilder.config import get_settings
from graphbuilder.llm import FakeLLM, set_llm
from graphbuilder.rag.evaluate import EvalItem, comparison_report, run_retrieve_eval
from graphbuilder.rag.questions import _copies_text, generate_questions, sample_chunks
from graphbuilder.rag.sources import SourcesFile

FIELDS = {"id": "chunk_id", "text": "content", "parent": "topic_id", "url": "url", "title": "title",
          "breadcrumb": ["book_title", "title"], "product": "product", "version": "version"}
TOPICS = [
    ("sig", "Electronic signatures", "Electronic signatures are required on the Mark Approved workflow action. Each "
     "signature records the user, the time and the meaning of the signature, as 21 CFR Part 11 requires."),
    ("wf", "Document workflow", "A document workflow moves a specification from Draft to In Review to Approved. "
     "Administrators define statuses and transitions per document type in the project configuration."),
    ("perm", "Permissions by role", "Use the By Permission tab to see which roles may delete approved requirement "
     "work items, then grant or revoke the permission for each role and save the configuration."),
    ("base", "Baselines", "A baseline is a snapshot of the project at a point in time. Compare two baselines to see "
     "which requirements and test cases changed between releases and who changed them."),
]


def _write(tmp_path, topics, name="alm.jsonl"):
    rows = [{"chunk_id": f"{t}_chunk_0", "topic_id": t, "title": title, "content": text * 2, "book_title": "Help",
             "url": f"https://docs/{t}", "product": "ALM", "version": "2612"} for t, title, text in topics]
    f = tmp_path / name
    f.write_text("\n".join(json.dumps(r) for r in rows))
    return str(f)


def _cfg(path):
    return SourcesFile(fields=FIELDS, metadata={"entities": [], "topic": {"id": "topic_id", "name": "title"},
                                                "content": {}},
                       indexes=[{"jsonl": path, "name": "alm-2612", "product": "ALM", "version": "2612",
                                 "workspace": "alm"}])


QUESTIONS = {"Electronic signatures": "Who has to sign before a requirement can be approved?",
             "Document workflow": "How do I move my spec from draft to approved?",
             "Permissions by role": "Which roles can remove an approved requirement?",
             "Baselines": "How can I see what changed between two releases?"}


def fake_questions(system, user):
    out = []
    for line in user.splitlines():
        if line.startswith("[") and "]" in line:
            ref = int(line[1:line.index("]")])
            title = line.split("] ", 1)[1].split(" > ")[-1].strip()
            q = QUESTIONS.get(title)
            if title == "Baselines":       # a copied sentence must be filtered out
                q = "A baseline is a snapshot of the project at a point in time?"
            if q:
                out.append({"ref": ref, "question": q})
    return {"questions": out}


def fake_offtopic(system, user):
    return {"questions": ["What does a licence for a competitor's tool cost per seat?", "too short"]}


@pytest.fixture
def llm():
    f = FakeLLM({"GeneratedQuestions": fake_questions, "OffTopicQuestions": fake_offtopic})
    set_llm(f)
    yield f
    set_llm(None)


def test_generate_questions_labels_filters_and_negatives(tmp_path, llm):
    cfg = _cfg(_write(tmp_path, TOPICS))
    src = cfg.indexes[0]
    assert len(sample_chunks(cfg, src, 10)) == 4                          # one chunk per topic
    assert len(sample_chunks(cfg, src, 10, min_chars=10_000)) == 0
    out = generate_questions(cfg, src, llm, n=10, unanswerable=4, batch=3)
    pos = [x for x in out["items"] if x["expect"] == "answerable"]
    neg = [x for x in out["items"] if x["expect"] == "unanswerable"]
    assert out["answerable"] == 3 and out["dropped"]["copied"] == 1          # the copied question was dropped
    assert {x["relevant"][0] for x in pos} == {"alm-2612:sig_chunk_0", "alm-2612:wf_chunk_0", "alm-2612:perm_chunk_0"}
    assert len(neg) == 3 and {x["origin"] for x in neg} == {"made-up identifier", "off-topic"}
    assert all(x["relevant"] == [] for x in neg)
    for x in out["items"]:
        EvalItem(**x)                                                       # valid evaluation items
    assert _copies_text("one two three four five six seven eight", "zero one two three four five six seven eight")
    assert not _copies_text("short question", "short question")


def test_eval_item_rules():
    with pytest.raises(ValueError, match="relevant chunk"):
        EvalItem(question="q")
    assert EvalItem(question="q", expect="unanswerable").relevant == []


def test_silent_error_and_abstention_metrics(client, tmp_path, monkeypatch):
    from graphbuilder.db import session_scope
    from graphbuilder.graph import get_graph_store

    cfg = _cfg(_write(tmp_path, TOPICS))
    monkeypatch.setattr("graphbuilder.rag.service.sources", lambda: cfg)
    monkeypatch.setattr("graphbuilder.api_rag._cfg", lambda: cfg)
    client.post("/api/rag/sync", json={"workspace": "alm"})
    jobs.drain()
    items = [EvalItem(question="electronic signatures Mark Approved", product="ALM", relevant=["alm-2612:sig_chunk_0"]),
             EvalItem(question="baselines snapshot compare releases", product="ALM", relevant=["alm-2612:nope"]),
             EvalItem(question="baselines snapshot as required by ISO 99871", product="ALM", expect="unanswerable"),
             EvalItem(question="electronic signatures workflow", product="ALM", expect="unanswerable")]
    with session_scope() as s:
        r = run_retrieve_eval(s, get_graph_store(), None, cfg, items, k=3, rerank="off")
    res, per = r["results"], {x["question"]: x for x in r["per_question"]}
    assert r["answerable"] == 2 and r["unanswerable"] == 2
    assert per["electronic signatures Mark Approved"]["outcome"] == "found"
    assert per["baselines snapshot compare releases"]["outcome"].startswith("silent error")   # covered, wrong chunk
    assert per["baselines snapshot as required by ISO 99871"]["outcome"] == "correctly not covered"
    assert per["electronic signatures workflow"]["outcome"] == "silent error: answered"
    assert res["silent_error"] == 0.5 and res["abstain_accuracy"] == 0.5 and res["recall"] == 0.5
    md = comparison_report([r])
    assert "Silent errors (fix these first)" in md and "Abstention accuracy" in md


def test_admin_generate_eval_set_and_gate(client, tmp_path, monkeypatch, llm):
    full = _write(tmp_path, TOPICS)
    cat = json.loads(_cfg(full).model_dump_json(by_alias=True))
    assert client.put("/api/admin/rag/config", json={"config": cat}).json()["gate"]["skipped"].startswith("first")
    client.post("/api/rag/sync", json={"workspace": "alm"})
    jobs.drain()

    g = client.post("/api/admin/rag/eval/generate", json={"source": "alm-2612", "n": 10, "unanswerable": 2,
                                                          "save_as_set": True}).json()
    assert g["answerable"] == 3 and g["saved_as_set"] == len(g["items"])
    es = client.get("/api/admin/rag/eval/set").json()
    assert es["count"] == len(g["items"]) and es["gate"] == "warn"
    assert client.put("/api/admin/rag/eval/set", json={"items": [{"question": "x"}]}).status_code == 422
    assert client.post("/api/admin/rag/eval/generate", json={"source": "nope"}).status_code == 404

    # an equivalent catalog passes; one that loses most of the index fails
    same = client.post("/api/admin/rag/config/check", json={"config": cat}).json()
    assert same["pass"] is True and same["lost"] == []
    small = dict(cat, indexes=[dict(cat["indexes"][0], jsonl=_write(tmp_path, TOPICS[:1], "small.jsonl"))])
    bad = client.post("/api/admin/rag/config/check", json={"config": small}).json()
    assert bad["pass"] is False and bad["lost"] and "no longer find" in bad["reasons"][0]

    warn = client.put("/api/admin/rag/config", json={"config": small, "note": "shrink"}).json()  # warn: saved
    assert warn["gate"]["pass"] is False and warn["version"]
    hist = client.get("/api/admin/rag/config/versions").json()
    assert "saved despite failed regression check" in hist[0]["note"]

    st = get_settings()
    monkeypatch.setattr(st, "change_gate", "block")
    client.put("/api/admin/rag/config", json={"config": cat})          # back to the full index (passes)
    blocked = client.put("/api/admin/rag/config", json={"config": small})
    assert blocked.status_code == 409 and "Blocked by the regression check" in blocked.json()["detail"]["message"]
    forced = client.put("/api/admin/rag/config?force=true", json={"config": small})
    assert forced.status_code == 200
    monkeypatch.setattr(st, "change_gate", "off")
    assert client.put("/api/admin/rag/config", json={"config": cat}).json()["gate"] is None
    assert client.post("/api/admin/rag/config/check", json={"config": cat}).json()["skipped"].startswith("the regression")

    ev = client.post("/api/admin/rag/eval", json={"items": g["items"], "k": 5, "compare": False,
                                                  "save_as_set": True}).json()
    assert ev["runs"][0]["silent_error"] is not None and ev["saved_as_set"] == len(g["items"])


def test_cli_gen_questions_and_gate(client, tmp_path, monkeypatch, llm, capsys):
    from graphbuilder import cli

    full = _write(tmp_path, TOPICS)
    cfg = _cfg(full)
    monkeypatch.setattr("graphbuilder.rag.service.sources", lambda: cfg)
    monkeypatch.setattr(cli, "sources", lambda: cfg, raising=False)
    client.post("/api/rag/sync", json={"workspace": "alm"})
    jobs.drain()
    out = tmp_path / "eval.jsonl"
    cli.main(["rag", "gen-questions", "alm-2612", "--n", "10", "--unanswerable", "2", "--out", str(out)])
    lines = out.read_text().splitlines()
    assert len(lines) == 5 and "answerable + " in capsys.readouterr().err
    cand = tmp_path / "cand.yaml"
    import yaml

    cand.write_text(yaml.safe_dump(json.loads(cfg.model_dump_json(by_alias=True))))
    with pytest.raises(SystemExit) as ok:
        cli.main(["rag", "gate", "--candidate", str(cand), "--file", str(out)])
    assert ok.value.code == 0 and capsys.readouterr().out.startswith("PASS")
    small = json.loads(_cfg(_write(tmp_path, TOPICS[:1], "s.jsonl")).model_dump_json(by_alias=True))
    cand.write_text(yaml.safe_dump(small))
    with pytest.raises(SystemExit) as bad:
        cli.main(["rag", "gate", "--candidate", str(cand), "--file", str(out), "--json"])
    assert bad.value.code == 1 and json.loads(capsys.readouterr().out)["pass"] is False
    with pytest.raises(SystemExit, match="usage"):
        cli.main(["rag", "gate"])
