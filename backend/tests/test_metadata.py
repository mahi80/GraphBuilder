"""Index metadata -> graph (no LLM): entities from fields, topic nodes shared by chunks, relations from fields on
the same chunk, ontology auto-extended, idempotent re-sync, skip rules, review mode and the extractor header."""

import json

import pytest

from graphbuilder.db import Candidate, Chunk, ElementMention, session_scope
from graphbuilder.ontology.model import ClassDef, Ontology, RelationDef
from graphbuilder.rag.importer import sync_source
from graphbuilder.rag.metadata import MetadataError, required_ontology
from graphbuilder.rag.sources import MetadataMap, SourcesFile

FIELDS = {"id": "chunk_id", "text": "content", "parent": "parents", "url": "url", "title": "title",
          "breadcrumb": ["book_title", "chapter_title", "title"], "product": "product", "version": "version"}
META = {
    "entities": [{"field": "application", "class": "Application"},
                 {"field": "taskEnvironment", "class": "TaskEnvironment"},
                 {"field": "addonApplications", "class": "Application"},
                 {"field": "toggleApplications", "class": "Application"},
                 {"field": "command_context", "class": "Command"},
                 {"field": "product", "class": "Product"}],
    "topic": {"id": "parents", "name": "title", "type": "topic_type"},
    "relations": [{"from": "command_context", "relation": "availableIn", "to": "application"},
                  {"from": "command_context", "relation": "usedInEnvironment", "to": "taskEnvironment"},
                  {"from": "application", "relation": "partOf", "to": "product"},
                  {"from": "addonApplications", "relation": "addOnOf", "to": "product"},
                  {"from": "topic", "relation": "usesCommand", "to": "command_context"},
                  {"from": "topic", "relation": "appliesTo", "to": "application"}],
    "prompt": ["application", "taskEnvironment", "command_context"],
    "skip_if": {"access": ["internal"]},
}


def doc(cid, parent, title, ttype, text, apps, env, cmd, access="public", addons=()):
    return {"chunk_id": cid, "content": text, "parents": parent, "title": title, "topic_type": ttype,
            "book_title": "Acme MCAD User Guide", "chapter_title": "Part modeling", "url": f"https://docs/mcad/{cid}",
            "application": list(apps), "taskEnvironment": list(env), "addonApplications": list(addons),
            "toggleApplications": [], "command_context": cmd, "product": "Acme MCAD", "version": "2027",
            "product_id": 7, "release_id": "MCAD2027", "access": access}


DOCS = [
    doc("c1", "t-hole", "Create a hole", "task", "Choose Home tab, Solids group, Hole. Click the face.",
        ["Part", "Sheet Metal"], ["Synchronous"], "Hole"),
    doc("c2", "t-hole", "Create a hole", "task", "Set the hole diameter, then click Finish.",
        ["Part", "Sheet Metal"], ["Synchronous"], "Hole"),
    doc("c3", "t-ext", "Extrude overview", "concept", "Extrude adds material along a direction.",
        ["Part"], ["Ordered"], "Extrude", addons=["Simulation"]),
    doc("c4", "t-int", "Internal build notes", "reference", "Not for customers.", ["Part"], [], "Debug", access="internal"),
]


def _cfg(tmp_path, **meta_over):
    f = tmp_path / "mcad.jsonl"
    f.write_text("\n".join(json.dumps(d) for d in DOCS))
    return SourcesFile(fields=FIELDS, metadata={**META, **meta_over}, indexes=[
        {"jsonl": str(f), "name": "techdocs_acme_mcad_2027_index", "product": "Acme MCAD",
         "version": "2027", "workspace": "mcad"}])


def _graph(client):
    g = client.get("/api/workspaces/mcad/graph/export").json()
    names = {(n["class_name"], n["name"]): n["id"] for n in g["nodes"]}
    by_id = {n["id"]: n for n in g["nodes"]}
    edges = {(by_id[e["source"]]["name"], e["relation"], by_id[e["target"]]["name"]) for e in g["edges"]}
    return names, edges


def test_metadata_builds_graph_without_llm(client, tmp_path):
    client.post("/api/workspaces", json={"id": "mcad", "name": "Acme MCAD"})
    cfg = _cfg(tmp_path)
    st = sync_source("mcad", cfg, cfg.indexes[0], "t")
    assert st["seen"] == 3 and st["new_chunks"] == 3                      # access=internal never imported
    assert st["metadata_entities"] > 0 and st["metadata_errors"] == 0

    onto = client.get("/api/workspaces/mcad/ontology").json()
    classes = {c["name"]: c for c in onto["ontology"]["classes"]}
    assert {"Application", "Command", "TaskEnvironment", "Product", "Topic", "Task", "Concept"} <= set(classes)
    assert classes["Task"]["parent"] == "Topic"

    names, edges = _graph(client)
    assert ("Application", "Part") in names and ("Application", "Simulation") in names
    assert ("Task", "Create a hole") in names and ("Concept", "Extrude overview") in names
    assert not any(n == "Debug" for _, n in names)
    for e in [("Hole", "availableIn", "Part"), ("Hole", "availableIn", "Sheet Metal"),
              ("Hole", "usedInEnvironment", "Synchronous"), ("Part", "partOf", "Acme MCAD"),
              ("Simulation", "addOnOf", "Acme MCAD"), ("Create a hole", "usesCommand", "Hole"),
              ("Extrude overview", "appliesTo", "Part")]:
        assert e in edges, e

    with session_scope() as s:
        topic = names[("Task", "Create a hole")]
        # one topic node, mentioned by both of its chunks
        assert s.query(ElementMention).filter_by(element_id=topic).count() == 2
        cands = s.query(Candidate).filter(Candidate.workspace_id == "mcad").all()
        assert cands and all(c.status == "approved" and c.reviewer == "process:metadata" for c in cands)
        text = s.query(Chunk).filter(Chunk.workspace_id == "mcad").first().text
        assert text.startswith("[Acme MCAD User Guide > Part modeling >")
        assert "Metadata: application: Part" in text and "command_context:" in text
        n = len(cands)

    again = sync_source("mcad", cfg, cfg.indexes[0], "t")                   # idempotent: mentions only, no duplicates
    assert again["metadata_entities"] == 0 and again["metadata_relations"] == 0
    with session_scope() as s:
        assert s.query(Candidate).filter(Candidate.workspace_id == "mcad").count() == n

    ov = client.get("/api/workspaces/mcad/graph/overview").json()           # Task -> Topic keeps the overview connected
    assert {"relation": "subClassOf", "source": "Task", "target": "Topic", "count": 1, "view": "semantic"} in ov["edges"]

    exp = client.get("/api/workspaces/mcad/export/okf/summary",
                     params={"product": "Acme MCAD", "version": "2027"}).json()
    assert exp["entities"] == len(names)                                   # scope works through the mentions


def test_review_mode_leaves_facts_pending(client, tmp_path):
    client.post("/api/workspaces", json={"id": "mcad", "name": "Acme MCAD"})
    cfg = _cfg(tmp_path, review=True)
    sync_source("mcad", cfg, cfg.indexes[0], "t")
    with session_scope() as s:
        cands = s.query(Candidate).filter(Candidate.workspace_id == "mcad").all()
        assert cands and all(c.status == "pending" and c.evidence_verified for c in cands)
    assert client.get("/api/workspaces/mcad/stats").json()["graph"]["nodes"] == 0


def test_mapping_validation():
    with pytest.raises(ValueError):
        MetadataMap(entities=[{"field": "application", "class": "Application"}],
                    relations=[{"from": "command_context", "relation": "availableIn", "to": "application"}])
    mm = MetadataMap(**META)
    clash = Ontology(classes=[ClassDef(name="Feature"), ClassDef(name="Client")],
                     relations=[RelationDef(name="availableIn", domain="Feature", range="Client")])
    with pytest.raises(MetadataError, match="availableIn"):
        required_ontology(mm, clash)
    ok, changes = required_ontology(mm, Ontology())
    assert ok.rel("availableIn").domain == "Command" and any("Application" in c for c in changes)
    assert required_ontology(mm, ok)[1] == []                             # second pass: nothing to add


def test_techdocs_example_config_loads():
    from pathlib import Path

    from graphbuilder.rag.sources import load_sources, select_fields

    cfg = load_sources(Path(__file__).parents[2] / "config" / "rag-sources.techdocs.example.yaml")
    src = cfg.indexes[0]
    assert cfg.metadata and src.vector_field == "embedding"
    sel = select_fields(cfg, src)
    for f in ("book_title", "chapter_title", "application", "taskEnvironment", "command_context", "topic_id",
              "topic_type", "access", "book_id"):
        assert f in sel
    ok, _ = required_ontology(cfg.metadata, Ontology())
    assert ok.rel("usesCommand").domain == "Topic" and ok.rel("availableIn").range == "Application"


# --- titles first, content fallback (indexes whose metadata fields are empty, e.g. Acme ALM) -------------------

CONTENT_META = {
    "entities": [{"field": "application", "class": "Application"},
                 {"field": "book_title", "class": "Book", "scope": "book_id"},
                 {"field": "chapter_title", "class": "Chapter", "scope": "book_id"}],
    "topic": {"id": "topic_id", "name": "title", "type": "topic_type"},
    "relations": [{"from": "topic", "relation": "inChapter", "to": "chapter_title"},
                  {"from": "chapter_title", "relation": "inBook", "to": "book_title"}],
    "content": {"when": "always"},
}


def pdoc(cid, topic, title, ttype, text, book="Admin Help", book_id="b1", chapter="Sign Documents"):
    return {"chunk_id": cid, "topic_id": topic, "content": text, "title": title, "topic_type": ttype,
            "book_id": book_id, "book_title": book, "chapter_title": chapter, "url": f"https://docs/alm/{cid}",
            "parents": f"{book} -> {chapter} -> {title}", "application": [], "taskEnvironment": [],
            "command_context": "[]", "product": "Acme ALM", "version": "5.2"}


PDOCS = [
    pdoc("t1_chunk_0", "t1", "Regulatory compliance", "concept",
         "Signatures are compliant with CFR 21 Part 11. Configure the <uicontrol>Mark Approved</uicontrol> action "
         "and click <uicontrol>Save</uicontrol>. See  Document workflow configuration . Also  Nonexistent topic ."),
    pdoc("t2_chunk_0", "t2", "Document workflow configuration", "task",
         "Open <menucascade><uicontrol>Administration</uicontrol><uicontrol>Documents</uicontrol>"
         "<uicontrol>Workflow</uicontrol></menucascade>. U.S. 21 CFR Part 11 signatures. Set <keyword>Draft</keyword>."),
    pdoc("t3_chunk_0", "t3", "Install on Windows", "task", "Supports ISO 26262 and ISO 13485:2016 projects.",
         book="Deployment Guide", book_id="b2", chapter="Installation"),
    pdoc("t4_chunk_0", "t4", "Install on Linux", "task", "Run the installer.",
         book="Admin Help", book_id="b1", chapter="Installation"),
]


def _pcfg(tmp_path, **over):
    f = tmp_path / "alm.jsonl"
    f.write_text("\n".join(json.dumps(d) for d in PDOCS))
    fields = {**FIELDS, "parent": "topic_id"}
    return SourcesFile(fields=fields, metadata={**CONTENT_META, **over}, indexes=[
        {"jsonl": str(f), "name": "techdocs-acme-alm-5-2", "product": "Acme ALM", "version": "5.2",
         "workspace": "mcad"}])


def test_content_entities_and_xrefs_when_metadata_is_empty(client, tmp_path):
    client.post("/api/workspaces", json={"id": "mcad", "name": "Acme ALM"})
    cfg = _pcfg(tmp_path)
    st = sync_source("mcad", cfg, cfg.indexes[0], "t")
    assert st["metadata_errors"] == 0 and st["content_entities"] > 0
    assert st["xrefs_resolved"] == 1                                      # "Nonexistent topic" matches no title

    names, edges = _graph(client)
    assert ("Standard", "21 CFR Part 11") in names                        # "CFR 21 Part 11" normalised, one node
    assert ("Standard", "ISO 13485") in names and ("Standard", "ISO 26262") in names
    assert ("MenuPath", "Administration > Documents > Workflow") in names
    assert ("UIElement", "Mark Approved") in names and ("Term", "Draft") in names
    assert not any(n == "Save" for _, n in names)                         # generic button ignored
    g = client.get("/api/workspaces/mcad/graph/export").json()
    chapters = [n for n in g["nodes"] if n["class_name"] == "Chapter" and n["name"] == "Installation"]
    assert len(chapters) == 2                                             # same title, two books -> two chapters
    for e in [("Regulatory compliance", "mentions", "21 CFR Part 11"),
              ("Document workflow configuration", "mentions", "21 CFR Part 11"),
              ("Regulatory compliance", "refersTo", "Document workflow configuration"),
              ("Regulatory compliance", "inChapter", "Sign Documents"), ("Sign Documents", "inBook", "Admin Help")]:
        assert e in edges, e

    onto = {c["name"]: c for c in client.get("/api/workspaces/mcad/ontology").json()["ontology"]["classes"]}
    assert onto["Standard"]["parent"] == "DocEntity" and onto["Concept"]["parent"] == "Topic"

    again = sync_source("mcad", cfg, cfg.indexes[0], "t")                   # idempotent, xref already known
    assert again["metadata_relations"] == 0 and again["xrefs_resolved"] == 0


def test_no_metadata_mode_skips_chunks_with_metadata(tmp_path):
    from graphbuilder.rag.metadata import content_entities, xref_texts
    from graphbuilder.rag.sources import ContentRules

    r = ContentRules(max_per_chunk=2)
    assert len(content_entities("ISO 26262, ISO 21434, IEC 62304 and <keyword>Draft</keyword>", r)) == 2
    assert xref_texts("For more, see  Reviewing and Approving Work Items ). And  Tracker .") == [
        "Reviewing and Approving Work Items", "Tracker"]
    with pytest.raises(ValueError, match="needs metadata.topic"):
        MetadataMap(entities=[], content={})


def test_seed_tiers_search_titles_first(client, tmp_path):
    from graphbuilder.db import session_scope as ss
    from graphbuilder.rag.context import ContextRequest, _seed_entities

    client.post("/api/workspaces", json={"id": "mcad", "name": "Acme ALM"})
    cfg = _pcfg(tmp_path)
    sync_source("mcad", cfg, cfg.indexes[0], "t")
    tiers = [["Concept", "Task", "Topic", "Chapter", "Book"], ["Standard", "UIElement", "Term", "MenuPath"]]
    req = ContextRequest(question="regulatory compliance for ISO 26262", k_entities=3)
    with ss() as s:
        got = [(t, row.class_name, row.name) for t, (row, _) in _seed_entities(s, "mcad", None, req, tiers)]
    assert got[0][:2] == (1, "Concept") and got[0][2] == "Regulatory compliance"
    assert (2, "Standard", "ISO 26262") in got                            # content tier fills the rest
    req1 = ContextRequest(question="regulatory compliance", k_entities=1)
    with ss() as s:
        got1 = [t for t, _ in _seed_entities(s, "mcad", None, req1, tiers)]
    assert got1 == [1]                                                    # titles were enough: no content search
    from graphbuilder.rag.context import _without_product
    assert _without_product("How does Acme ALM support ISO 26262?", "Acme ALM", ["ALM"]) == "How does support ISO 26262?"
