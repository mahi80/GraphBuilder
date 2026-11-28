"""Coverage for retrieval.py (entity search variants, GraphRAG answer paths, plan compilation errors),
ontology/validate.py (datatype coercion, entity/relation validation) and ontology/importer.py (RDF edge cases)."""

import json
import types

import pytest
from rdflib import Graph

from graphbuilder import db
from graphbuilder import retrieval as rt
from graphbuilder.config import get_settings
from graphbuilder.db import ElementMention, EntityIndex, ExternalChunk, session_scope
from graphbuilder.graph.base import Filter, GraphEdge, GraphNode, Source, Subgraph
from graphbuilder.graph.memory import MemoryGraphStore
from graphbuilder.ontology import importer as imp
from graphbuilder.ontology.model import ClassDef, Ontology, PropertyDef, RelationDef
from graphbuilder.ontology.validate import coerce, validate_entity, validate_relation

ONTO = Ontology(
    classes=[ClassDef(name="Organization", properties=[PropertyDef(name="founded", datatype="date"),
                                                       PropertyDef(name="code", datatype="string", required=True),
                                                       PropertyDef(name="staff", datatype="integer")]),
             ClassDef(name="Bank", parent="Organization"), ClassDef(name="Regulation")],
    relations=[RelationDef(name="regulatedBy", domain="Bank", range="Organization", view="entity"),
               RelationDef(name="supersedes", domain="Regulation", range="Regulation", view="temporal"),
               RelationDef(name="causes", domain="Regulation", range="Organization", view="causal")])


# ── validate.py ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value,dtype,expected", [
    (" x ", "string", "x"), ("1,200", "integer", 1200), (3.0, "integer", 3), ("1,234.5", "float", 1234.5),
    (True, "boolean", True), ("Yes", "boolean", True), ("0", "boolean", False), ("21/04/2022", "date", "2022-04-21"),
    ("April 21, 2022", "date", "2022-04-21"), ("2022", "date", "2022"),
])
def test_coerce_ok(value, dtype, expected):
    assert coerce(value, dtype) == expected


@pytest.mark.parametrize("value,dtype,msg", [
    (None, "string", "null"), (True, "integer", "boolean is not an integer"), ("1.5", "integer", "not an integer"),
    ("maybe", "boolean", "not a boolean"), ("someday", "date", "not a recognised date"), ("x", "blob", "unknown datatype"),
])
def test_coerce_errors(value, dtype, msg):
    with pytest.raises(ValueError, match=msg):
        coerce(value, dtype)


def test_validate_entity_and_relation():
    props, errs = validate_entity(ONTO, "Bank", " ", {"founded": "2001-01-01", "staff": [1], "nope": 1, "code": "",
                                                      "empty": None})
    assert props == {"founded": "2001-01-01"}
    assert errs == ["entity name is empty", "property 'staff': float() argument must be a string or a real number, not 'list'",
                    "property 'nope' is not defined for class 'Bank'", "required property 'code' missing for class 'Bank'"]
    assert validate_entity(ONTO, "Ghost", "x", {"a": 1}) == ({"a": 1}, ["unknown class 'Ghost'"])
    assert validate_entity(ONTO, "Organization", "Org", {"code": "O1", "staff": "12"}) == ({"code": "O1", "staff": 12}, [])
    assert validate_relation(ONTO, "Bank", "nope", "Bank") == ["unknown relation 'nope'"]
    assert validate_relation(ONTO, "Ghost", "regulatedBy", "Phantom") == ["unknown source class 'Ghost'",
                                                                          "unknown target class 'Phantom'"]
    assert validate_relation(ONTO, "Organization", "regulatedBy", "Regulation") == [
        "'regulatedBy' domain is Bank, got Organization", "'regulatedBy' range is Organization, got Regulation"]
    assert validate_relation(ONTO, "Bank", "regulatedBy", "Bank") == []


# ── retrieval.py ────────────────────────────────────────────────────────────

def _seed():
    db.init_engine("sqlite://")
    with session_scope() as s:
        s.add(EntityIndex(id="b1", workspace_id="w", class_name="Bank", name="Alpha Bank", norm="alpha bank",
                          aliases=["AB"], search_text="alpha bank lender", embedding=[1.0, 0.0]))
        s.add(EntityIndex(id="b2", workspace_id="w", class_name="Bank", name="Beta Bank", norm="beta bank",
                          search_text="beta bank lender", embedding=[0.0, 1.0]))
        s.add(EntityIndex(id="r1", workspace_id="w", class_name="Regulation", name="Rule One", norm="rule one",
                          search_text="rule one"))
        s.add(ExternalChunk(workspace_id="w", source="s", external_id="x", content_sha="h", chunk_id="c1",
                            product="CAD", version="2406"))
        s.add(ElementMention(element_id="b2", chunk_id="c1", workspace_id="w"))


def test_cosine_and_scope_filters():
    assert rt._cos([1, 0], [0, 0]) == 0.0 and rt._cos([1, 1], [1, 1]) == pytest.approx(1.0)
    _seed()
    with session_scope() as s:
        assert [r.id for r, _ in rt.search_entities(s, "w", "bank lender", version="2406")] == ["b2"]
        assert [r.id for r, _ in rt.search_entities(s, "w", "bank lender", product="CAD", classes=["Bank"])] == ["b2"]
        assert rt.search_entities(s, "w", "bank", product="Other") == []


def test_search_entities_vector_and_failures():
    _seed()
    llm = types.SimpleNamespace(embed=lambda q: [[0.9, 0.1]])
    with session_scope() as s:
        got = rt.search_entities(s, "w", "lender", llm=llm)
        assert [r.id for r, _ in got][0] == "b1"                                   # vector breaks the BM25 tie

        def boom(q):
            raise RuntimeError("embedding endpoint down")

        assert {r.id for r, _ in rt.search_entities(s, "w", "lender", llm=types.SimpleNamespace(embed=boom))} == {"b1", "b2"}
        # stop words only: no token prefilter, ranking falls back to fuzzy name similarity
        assert [r.id for r, _ in rt.search_entities(s, "w", "the alpha bank")][0] == "b1"
        assert rt.search_entities(s, "w", "of the") == []


def test_search_entities_azure_search(monkeypatch):
    _seed()
    import graphbuilder.rag.entity_index as ei

    monkeypatch.setattr(get_settings(), "entity_search", "azure_search")
    seen = {}

    def fake(ws, q, **kw):
        seen.update(kw, ws=ws)
        return [("r1", 3.0), ("ghost", 2.0), ("b1", 1.0)]

    monkeypatch.setattr(ei, "azure_entity_search", fake)
    with session_scope() as s:
        out = rt.search_entities(s, "w", "rule", k=3, classes=["Regulation"], product="CAD")
    assert [(r.id, sc) for r, sc in out] == [("r1", 3.0), ("b1", 1.0)]
    assert seen["classes"] == ["Regulation"] and seen["product"] == "CAD" and seen["k"] == 3


def test_search_entities_postgres_branch_builds_fts_query():
    import sqlalchemy.dialects.postgresql  # noqa: F401  (registers to_tsvector types)

    captured = {}

    class Rows:
        def all(self):
            return []

    class FakeSession:
        def get_bind(self):
            return types.SimpleNamespace(dialect=types.SimpleNamespace(name="postgresql"))

        def scalars(self, q):
            from sqlalchemy.dialects import postgresql

            captured["sql"] = str(q.compile(dialect=postgresql.dialect()))
            return Rows()

    assert rt.search_entities(FakeSession(), "w", "alpha lender") == []
    assert "to_tsvector" in captured["sql"] and "ts_rank_cd" in captured["sql"] and "@@" in captured["sql"]


def test_build_facts_and_answer_paths():
    sub = Subgraph(nodes=[GraphNode(id="a", class_name="Bank", name="A", aliases=["Alpha"]),
                          GraphNode(id="b", class_name="Organization", name="B")],
                   edges=[GraphEdge(id="e1", source="a", target="b", relation="regulatedBy", sources=[Source(chunk_id="k")]),
                          GraphEdge(id="e2", source="a", target="missing", relation="regulatedBy")])
    facts = rt.build_facts(sub)
    assert [f.text for f in facts] == ["A (Bank) —regulatedBy→ B (Organization)", "A is a Bank (also known as: Alpha).",
                                       "B is a Organization."]
    assert [f.id for f in facts] == ["F1", "F2", "F3"]

    _seed()
    store = MemoryGraphStore()
    store.upsert_node("w", GraphNode(id="r1", class_name="Regulation", name="Rule One"))
    store.upsert_node("w", GraphNode(id="r0", class_name="Regulation", name="Rule Zero"))
    store.upsert_node("w", GraphNode(id="rm", class_name="Regulation", name="Rule Minus"))
    store.upsert_edge("w", GraphEdge(id="s1", source="r1", target="r0", relation="supersedes"))
    store.upsert_edge("w", GraphEdge(id="s2", source="r0", target="rm", relation="supersedes"))
    prompts = []
    llm = types.SimpleNamespace(text=lambda sys, user, **kw: prompts.append(user) or "Rule One replaced Rule Zero [F1]",
                                embed=lambda q: None)
    with session_scope() as s:
        none = rt.answer_question(s, store, ONTO, llm, "w", "zzzz qqqq")
        assert none.seeds == [] and "couldn't find" in none.answer
        ans = rt.answer_question(s, store, ONTO, llm, "w", "what came before rule one?")
    assert ans.views == ["temporal"] and ans.seeds[0] == "r1"
    assert {n.id for n in ans.subgraph.nodes} == {"r1", "r0", "rm"} and ans.subgraph.result_ids == ans.seeds
    assert ans.facts[0].text.startswith("Rule One (Regulation) —supersedes→") and "QUESTION:" in prompts[0]


@pytest.mark.parametrize("draft,msg", [
    ({}, "start class or start entity names"),
    ({"start_class": "Bank", "hops": [{"relation": "regulatedBy"}] * 5}, "at most 4 hops"),
    ({"start_class": "Bank", "hops": [{"relation": "nope"}]}, "unknown relation nope"),
    ({"start_class": "Bank", "hops": [{"relation": "regulatedBy", "target_class": "Ghost"}]}, "unknown class Ghost"),
    ({"start_names": ["A"], "filters": [{"property": "salary", "value": 1}]}, "unknown property salary"),
])
def test_compile_plan_errors(draft, msg):
    with pytest.raises(rt.PlanError, match=msg):
        rt.compile_plan(ONTO, rt.QueryPlanDraft(**draft))


def test_compile_plan_ok():
    plan = rt.compile_plan(ONTO, rt.QueryPlanDraft(start_class="Organization", limit=999,
                                                   hops=[{"relation": "regulatedBy", "direction": "in",
                                                          "target_class": "Organization"}],
                                                   filters=[Filter(property="code", value="X")]))
    assert plan.start_classes == ["Organization", "Bank"] and plan.limit == 200
    assert plan.hops[0].target_classes == ["Organization", "Bank"] and plan.hops[0].direction == "in"


# ── importer.py ─────────────────────────────────────────────────────────────

PFX = """@prefix owl: <http://www.w3.org/2002/07/owl#> . @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> . @prefix skos: <http://www.w3.org/2004/02/skos/core#> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> . @prefix ex: <https://ex.org/o#> .
@prefix sdo: <https://schema.org/> .
"""


def onto_of(ttl, **kw):
    return imp.from_rdf(Graph().parse(data=PFX + ttl, format="turtle"), **kw)


def test_import_report_caps_warnings_and_helpers():
    rep = imp.ImportReport()
    for i in range(60):
        rep.warn(f"w{i}")
    assert len(rep.warnings) == 50
    assert imp._unique("A", {"A", "A2"}) == "A3" and imp._camel("9 lives") == "c9Lives" and imp._pascal("1st") == "C1st"
    assert imp._guess_namespace({}) == "https://graphbuilder.local/onto#" and imp._guess_namespace({"urn:x": 1}) == "urn:x#"


def test_import_classes_labels_cycles_and_limits():
    ttl = """
    ex:A a owl:Class ; rdfs:label "A fr"@fr ; rdfs:label ex:notALiteral ; rdfs:subClassOf ex:B .
    ex:B a owl:Class ; rdfs:subClassOf ex:A .
    ex:a a owl:Class .
    owl:Thing a owl:Class .
    """
    onto, rep = onto_of(ttl)
    by = {c.name: c for c in onto.classes}
    assert by["A"].label == "A fr" and "A2" in by                                # non-English fallback, unique names
    assert any("subclass cycle broken" in w for w in rep.warnings)
    _, rep = onto_of(ttl, max_classes=1)
    assert "keeping the first 1" in rep.warnings[0]
    with pytest.raises(imp.OntologyImportError, match="no classes found"):
        onto_of("ex:p a owl:ObjectProperty .")


def test_import_properties_edge_cases():
    ttl = """
    ex:Org a owl:Class . ex:Thing a owl:Class .
    ex:nodomain a owl:DatatypeProperty .
    ex:name a owl:DatatypeProperty ; rdfs:domain ex:Org ; rdfs:range xsd:integer .
    ex:dupName a owl:DatatypeProperty ; rdfs:domain ex:Org .
    ex:Name a owl:DatatypeProperty ; rdfs:domain ex:Org .
    ex:litDomain a owl:ObjectProperty ; rdfs:domain "Org" ; rdfs:range ex:Org .
    ex:openEnded a owl:ObjectProperty ; rdfs:domain ex:Org .
    ex:inv a owl:ObjectProperty ; rdfs:domain ex:Org ; rdfs:range ex:Org ; owl:inverseOf ex:openEnded .
    sdo:label a rdf:Property ; sdo:domainIncludes ex:Org ; sdo:rangeIncludes sdo:Text .
    sdo:label2 a rdf:Property ; sdo:domainIncludes ex:Org ; sdo:rangeIncludes sdo:Text .
    ex:nowhere a rdf:Property ; sdo:rangeIncludes ex:Org .
    ex:norange a rdf:Property ; rdfs:domain ex:Org ; rdfs:range ex:Unknown .
    ex:multi a rdf:Property ; rdfs:domain ex:Org, ex:Thing ; rdfs:range ex:Org .
    """
    onto, rep = onto_of(ttl)
    org = next(c for c in onto.classes if c.name == "Org")
    names = [p.name for p in org.properties]
    assert names[:2] == ["hasName", "dupName"] and "hasLabel" in names and "label2" in names
    assert next(p for p in org.properties if p.name == "hasName").datatype == "string"     # ex:Name sorts first
    assert rep.skipped["datatype_property_without_named_domain"] == 1
    assert rep.skipped["object_property_without_named_domain_or_range"] == 1        # literal domain
    assert rep.skipped["property_without_known_domain"] == 1 and rep.skipped["property_without_known_range"] == 1
    rels = {r.name: r for r in onto.relations}
    assert rels["openEnded"].range == "Thing" and rels["multi"].domain == "Thing" and rels["inv"].inverse_of == "openEnded"
    assert any("class named Thing already exists" in w for w in rep.warnings) and rep.generic_relations == 2

    onto2, rep2 = onto_of(ttl, generic_relations=False)
    assert "openEnded" not in {r.name for r in onto2.relations} and "multi" not in {r.name for r in onto2.relations}
    assert rep2.skipped["object_property_without_named_domain_or_range"] == 3


def test_import_namespace_filter_skips_foreign_properties():
    ttl = """
    ex:Org a owl:Class .
    <https://other.org/X> a owl:Class .
    <https://other.org/p> a owl:DatatypeProperty ; rdfs:domain ex:Org .
    <https://other.org/q> a owl:ObjectProperty ; rdfs:domain ex:Org ; rdfs:range ex:Org .
    <https://other.org/r> a rdf:Property ; rdfs:domain ex:Org ; rdfs:range ex:Org .
    """
    onto, _ = onto_of(ttl, include_namespaces=["https://ex.org/"])
    assert [c.name for c in onto.classes] == ["Org"] and onto.relations == [] and onto.classes[0].properties == []


def test_import_files_entry_points():
    with pytest.raises(imp.OntologyImportError, match="no files"):
        imp.import_files([])
    with pytest.raises(imp.OntologyImportError, match="invalid JSON"):
        imp.import_files([("o.json", b"{nope")])
    with pytest.raises(imp.OntologyImportError, match="not a valid GraphBuilder ontology"):
        imp.import_files([("o.json", json.dumps({"classes": [{"name": "bad name"}]}).encode())])
    onto, rep = imp.import_files([("o.json", json.dumps({"ontology": {"classes": [{"name": "Org"}]}}).encode())])
    assert [c.name for c in onto.classes] == ["Org"] and rep.classes == 1
    jsonld = {"@context": {"owl": "http://www.w3.org/2002/07/owl#", "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#"},
              "@id": "https://ex.org/o#Doc", "@type": "owl:Class"}
    onto, _ = imp.import_files([("o.json", json.dumps(jsonld).encode()), ("b.ttl", (PFX + "ex:B a owl:Class .").encode())])
    assert {c.name for c in onto.classes} == {"Doc", "B"}
    onto, _ = imp.import_files([("noext", (PFX + "ex:C a owl:Class .").encode())])
    assert [c.name for c in onto.classes] == ["C"]
