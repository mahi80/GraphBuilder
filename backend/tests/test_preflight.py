"""rag preflight: definition + sample checks against a fake Azure AI Search, JSONL, ontology clashes, API."""

import json

import httpx

from graphbuilder.ontology.model import ClassDef, Ontology, RelationDef
from graphbuilder.rag.preflight import format_result, preflight
from graphbuilder.rag.sources import SourcesFile

FIELDS = {"id": "chunk_id", "text": "content", "parent": "parents", "url": "url", "title": "title",
          "breadcrumb": ["book_title", "chapter_title", "title"], "product": "product", "version": "version"}
META = {"entities": [{"field": "application", "class": "Application"},
                     {"field": "command_context", "class": "Command"}],
        "topic": {"id": "parents", "name": "title", "type": "topic_type"},
        "relations": [{"from": "command_context", "relation": "availableIn", "to": "application"},
                      {"from": "topic", "relation": "usesCommand", "to": "command_context"}],
        "skip_if": {"access": ["internal"]}}
NAMES = ["chunk_id", "content", "parents", "url", "title", "book_title", "chapter_title", "product", "version",
         "application", "command_context", "topic_type", "access", "embedding"]


def docs(cmd="Hole"):
    return [{"chunk_id": f"c{i}", "content": f"Step {i}.", "parents": "t1", "url": "u", "title": "Create a hole",
             "book_title": "Guide", "chapter_title": "Parts", "product": "Solid Edge", "version": "2027",
             "application": ["Part", "Sheet Metal"], "command_context": cmd, "topic_type": "task", "access": "public"}
            for i in range(3)]


def fake(definition=True, sortable=True, drop=(), cmd="Hole"):
    fields = [{"name": n, "type": "Collection(Edm.Single)" if n == "embedding" else "Edm.String",
               "key": n == "chunk_id", "retrievable": True, "sortable": sortable if n == "chunk_id" else False,
               "filterable": True, **({"dimensions": 1536} if n == "embedding" else {})} for n in NAMES if n not in drop]

    def handler(req):
        if req.method == "GET":
            return httpx.Response(200, json={"name": "idx", "fields": fields}) if definition else \
                httpx.Response(403, json={"error": {"message": "Forbidden"}})
        body = json.loads(req.content)
        if "orderby" in body and not sortable:
            return httpx.Response(400, json={"error": {"message": "The property 'chunk_id' cannot be used in $orderby."}})
        missing = [x for x in body.get("select", "").split(",") if x and x in drop]
        if missing:
            return httpx.Response(400, json={"error": {"message": f"Could not find a property named '{missing[0]}'"}})
        return httpx.Response(200, json={"value": docs(cmd)[: body["top"]], "@odata.count": 1_204_551})
    return httpx.Client(transport=httpx.MockTransport(handler))


def cfg(**src):
    return SourcesFile(endpoint="https://x.search.windows.net", fields=FIELDS, metadata=META, order_by="chunk_id",
                       indexes=[{"index": "techdocs_designcenter_solid_edge_2027_index", "product": "Solid Edge",
                                 "version": "2027", "workspace": "se", "vector_field": "embedding", **src}])


def by_name(r):
    return {c.name: c for c in r.checks}


def test_preflight_ok(monkeypatch):
    monkeypatch.setenv("GB_AZURE_SEARCH_KEY", "k")
    c = cfg()
    r = preflight(c, c.indexes[0], client=fake(), ontology=Ontology())
    ch = by_name(r)
    assert r.status == "ok", format_result(r)
    assert r.total == 1_204_551 and ch["paging"].status == "ok" and ch["key"].status == "ok"
    assert "1536 dims" in ch["vectors"].detail and "adds" in ch["ontology"].detail
    assert r.preview["entities"]["Application"] == ["Part", "Sheet Metal"]
    assert "Hole —availableIn→ Part" in r.preview["relations"]
    assert "Create a hole —usesCommand→ Hole" in r.preview["relations"]


def test_preflight_catches_the_usual_problems(monkeypatch):
    monkeypatch.setenv("GB_AZURE_SEARCH_KEY", "k")
    c = cfg()
    r = preflight(c, c.indexes[0], client=fake(sortable=False, drop=("topic_type",), cmd="Hole; Extrude"))
    ch = by_name(r)
    assert r.status == "fail"
    assert ch["paging"].status == "fail" and "sortable" in ch["paging"].detail
    assert ch["fields"].status == "fail" and "topic_type" in ch["fields"].detail
    assert ch["access"].status == "fail"                    # the sample query itself fails on the missing field


def test_preflight_without_definition_probes_paging_and_flags_split(monkeypatch):
    monkeypatch.setenv("GB_AZURE_SEARCH_KEY", "k")
    c = cfg()
    r = preflight(c, c.indexes[0], client=fake(definition=False, sortable=False, cmd="Hole; Extrude"))
    ch = by_name(r)
    assert ch["definition"].status == "warn"
    assert ch["paging"].status == "fail" and "orderby" in ch["paging"].detail
    assert ch["metadata"].status == "warn" and 'split: ";"' in ch["metadata"].detail


def test_preflight_jsonl_ontology_clash_and_api(client, tmp_path, monkeypatch):
    f = tmp_path / "se.jsonl"
    f.write_text("\n".join(json.dumps(d) for d in docs()))
    c = SourcesFile(fields=FIELDS, metadata=META, indexes=[{"jsonl": str(f), "name": "se", "product": "Solid Edge",
                                                            "version": "2027", "workspace": "se"}])
    clash = Ontology(classes=[ClassDef(name="Feature"), ClassDef(name="Client")],
                     relations=[RelationDef(name="availableIn", domain="Feature", range="Client")])
    r = preflight(c, c.indexes[0], ontology=clash)
    assert by_name(r)["ontology"].status == "fail" and r.total == 3

    yml = tmp_path / "rag-sources.yaml"
    yml.write_text(json.dumps(c.model_dump(by_alias=True)))
    from graphbuilder.config import get_settings

    monkeypatch.setattr(get_settings(), "rag_sources_file", str(yml))
    out = client.get("/api/rag/preflight", params={"source": "se"}).json()
    assert out["status"] == "ok" and out["preview"]["entity_counts"]["Command"] == 1
    assert client.get("/api/rag/preflight", params={"source": "nope"}).status_code == 404
