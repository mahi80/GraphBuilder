"""rag profile: counts, fill rates, structure, text entities, encoding problems, shared text across versions and
graph estimates, from JSONL sources (the Azure path shares iter_records with the sync)."""

import json

from graphbuilder.rag.profile import format_table, profile_many, summary, to_csv
from graphbuilder.rag.sources import SourcesFile

FIELDS = {"id": "chunk_id", "text": "content", "parent": "topic_id", "url": "url", "title": "title",
          "breadcrumb": ["book_title", "chapter_title", "title"], "product": "product", "version": "version"}
META = {
    "entities": [{"field": "application", "class": "Application"},
                 {"field": "command_context", "class": "Command"},
                 {"field": "book_title", "class": "Book", "scope": "book_id"},
                 {"field": "chapter_title", "class": "Chapter", "scope": "book_id"}],
    "topic": {"id": "topic_id", "name": "title", "type": "topic_type"},
    "content": {},
}


def chunk(i, version, text, app=()):
    t = i // 2
    return {"chunk_id": f"t{t}_chunk_{i % 2}", "topic_id": f"t{t}", "content": text, "title": f"Topic {t}",
            "topic_type": "concept", "book_id": f"b{t % 3}", "book_title": f"Book {t % 3}",
            "chapter_title": f"Chapter {t % 5}", "url": "", "application": list(app), "command_context": "",
            "product": "Polarion", "version": version}


def _src(tmp_path, version, docs):
    f = tmp_path / f"pl{version}.jsonl"
    f.write_text("\n".join(json.dumps(d) for d in docs))
    return {"jsonl": str(f), "name": f"pl-{version}", "product": "Polarion", "version": version,
            "workspace": "polarion"}


def test_profile_reports_fill_structure_entities_and_estimates(tmp_path):
    texts = [f"Topic {i}: complies with ISO 26262 and CFR 21 Part 11. Click <uicontrol>Mark Approved</uicontrol>. "
             f"See  Document workflow configuration ." for i in range(40)]
    texts[0] = "Bullets â€¢ broken. ISO 13485:2016"
    v1 = [chunk(i, "2512", texts[i]) for i in range(40)]
    v2 = [chunk(i, "2612", texts[i] if i < 30 else texts[i] + " changed") for i in range(40)]
    cfg = SourcesFile(fields=FIELDS, metadata=META, indexes=[_src(tmp_path, "2512", v1), _src(tmp_path, "2612", v2)])
    res = profile_many(cfg, cfg.indexes, sample=100)
    a, b = res
    assert a.total == 40 and a.sampled == 40 and a.chunks_per_topic == 2.0
    assert a.fill["title"] == 1.0 and a.fill["application"] == 0.0 and a.fill["book_title"] == 1.0
    assert a.books_in_sample == 3 and a.chapters_in_sample == 15        # chapters are counted per book
    assert a.per_chunk["standards"] > 1.5 and a.per_chunk["xrefs"] >= 0.9
    assert ("ISO 26262", 39) in a.top_standards and a.encoding_issue_rate == 0.025
    assert a.shared_text["pl-2612"] == 0.75                             # 30 of 40 chunks have the same text
    assert a.estimate["topics"] == 20 and a.estimate["edges"] > a.estimate["topics"]
    assert any("application, command_context" in p for p in a.problems)
    assert any("encoding" in p for p in a.problems)
    s = summary(res)
    assert s["chunks"] == 80 and s["indexes_without_metadata"] == []   # titles / books are filled
    assert "pl-2612" in format_table(res) and to_csv(res).count("\n") == 3


def test_profile_unreadable_index_is_reported(tmp_path):
    cfg = SourcesFile(fields=FIELDS, metadata=META, indexes=[
        {"jsonl": str(tmp_path / "missing.jsonl"), "name": "gone", "product": "X", "version": "1", "workspace": "x"}])
    (r,) = profile_many(cfg, cfg.indexes, sample=10)
    assert r.error and "can't read" in r.problems[0]
    assert "ERROR" in format_table([r])


def test_profile_api(client, tmp_path, monkeypatch):
    v1 = [chunk(i, "2612", "ISO 26262 text") for i in range(6)]
    cfg = SourcesFile(fields=FIELDS, metadata=META, indexes=[_src(tmp_path, "2612", v1)])
    monkeypatch.setattr("graphbuilder.api_rag._cfg", lambda: cfg)
    r = client.get("/api/rag/profile", params={"workspace": "polarion", "sample": 50}).json()
    assert r["summary"]["chunks"] == 6 and r["indexes"][0]["estimate"]["topics"] == 3
    assert client.get("/api/rag/profile", params={"source": "nope"}).status_code == 404


def test_json_list_strings_are_parsed():
    from graphbuilder.rag.sources import _values

    assert _values("[]") == []
    assert _values('["Sketch", "Extrude"]') == ["Sketch", "Extrude"]
    assert _values("[not json") == ["[not json"]
