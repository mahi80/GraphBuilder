"""Reasoning: OWL / SHACL export of axioms and the round trip through the importer, built-in packs, unknown terms."""

import json
from importlib import resources

import httpx
import pytest
from rdflib import Graph, URIRef
from rdflib.namespace import OWL, RDF, RDFS, SH

from graphbuilder import cli
from graphbuilder.db import AuditEvent, session_scope
from graphbuilder.ontology import library
from graphbuilder.ontology.export import owl_turtle, shacl_turtle, to_owl
from graphbuilder.ontology.importer import import_files
from graphbuilder.ontology.model import Ontology
from graphbuilder.reasoning import service as svc
from graphbuilder.reasoning.rules import compile_rules

from .test_reasoning import BASE, WS, onto, setup

NS = "https://graphbuilder.local/onto#"
AXIOM_FIELDS = ("transitive", "symmetric", "asymmetric", "irreflexive", "functional", "inverse_functional",
                "inverse_of", "sub_relation_of", "chain")


def test_owl_export_contains_axioms_and_round_trips():
    o = onto()
    g = to_owl(o)

    def u(name):
        return URIRef(NS + name)

    assert (u("partOf"), RDF.type, OWL.TransitiveProperty) in g and (u("partOf"), RDF.type, OWL.AsymmetricProperty) in g
    assert (u("partOf"), RDF.type, OWL.IrreflexiveProperty) in g and (u("partOf"), OWL.inverseOf, u("hasPart")) in g
    assert (u("knows"), RDF.type, OWL.SymmetricProperty) in g and (u("bornIn"), RDF.type, OWL.FunctionalProperty) in g
    assert (u("hasBadge"), RDF.type, OWL.InverseFunctionalProperty) in g
    assert (u("headOf"), RDFS.subPropertyOf, u("memberOf")) in g and (u("Person"), OWL.disjointWith, u("Org")) in g
    ttl = owl_turtle(o)
    assert "owl:propertyChainAxiom ( onto:hasMembership onto:inOrg )" in ttl and "owl:TransitiveProperty" in ttl
    assert (u("hasPart"), RDF.type, OWL.TransitiveProperty) not in g        # nothing is emitted for axioms that are off

    back, rep = import_files([("onto.ttl", ttl.encode())])
    assert rep.warnings == [] and {r.name for r in back.relations} == {r.name for r in o.relations}
    for r in o.relations:
        for f in AXIOM_FIELDS:
            assert getattr(back.rel(r.name), f) == getattr(r, f), (r.name, f)
    assert back.cls("Person").disjoint_with == ["Org"] and back.cls("Org").disjoint_with == []
    assert {x.id for x in compile_rules(back)} == {x.id for x in compile_rules(o)}

    shacl = Graph().parse(data=shacl_turtle(o), format="turtle")
    assert len(list(shacl.subject_objects(SH["not"]))) == 1                 # Person is not an Org
    assert len(list(shacl.subject_objects(SH.inversePath))) >= 1            # hasBadge: one holder per badge
    born = [s for s in shacl.subjects(SH.path, u("bornIn"))]
    assert born and all((s, SH.maxCount, None) in shacl for s in born)


def test_importer_maps_owl_axioms_and_drops_inconsistent_ones():
    ttl = """
    @prefix : <http://ex.org/o#> . @prefix owl: <http://www.w3.org/2002/07/owl#> .
    @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> . @prefix schema: <https://schema.org/> .
    :A a owl:Class . :B a owl:Class ; rdfs:subClassOf :A ; owl:disjointWith :A . :C a owl:Class . :D a owl:Class .
    [] a owl:AllDisjointClasses ; owl:members ( :A :C :D ) .
    [] a owl:AllDisjointClasses ; owl:members "broken" .
    :same a owl:ObjectProperty ; rdfs:domain :A ; rdfs:range :A ; rdfs:subPropertyOf :alias .
    :alias a owl:ObjectProperty ; rdfs:domain :A ; rdfs:range :A ; rdfs:subPropertyOf :same .
    :odd a owl:ObjectProperty, owl:SymmetricProperty, owl:AsymmetricProperty ; rdfs:domain :A ; rdfs:range :A ;
         owl:propertyChainAxiom ( :same :alias ), ( :same :missing ), "broken" .
    :owns a owl:ObjectProperty ; rdfs:domain :A ; rdfs:range :C ; schema:inverseOf :ownedBy .
    :ownedBy a owl:ObjectProperty ; rdfs:domain :C ; rdfs:range :A .
    """
    o, rep = import_files([("x.ttl", ttl.encode())])
    assert rep.skipped["inconsistent_axiom"] == 3
    text = " | ".join(rep.warnings)
    assert "dropped disjoint_with of" in text and "dropped asymmetric of odd" in text and "sub-relation cycle" in text
    assert o.rel("odd").symmetric and not o.rel("odd").asymmetric and o.rel("odd").chain == [["same", "alias"]]
    assert [o.rel("same").sub_relation_of, o.rel("alias").sub_relation_of].count(None) == 1     # the cycle is broken
    assert o.rel("owns").inverse_of == "ownedBy"                                               # schema:inverseOf
    assert o.cls("A").disjoint_with == ["C", "D"] and o.cls("C").disjoint_with == ["D"] and o.cls("B").disjoint_with == []
    assert o.consistency() == [] or all(f.severity == "warning" for f in o.consistency())


def test_builtin_packs_listed(client):
    packs = client.get("/api/reasoning/packs").json()
    by_id = {p["id"]: p for p in packs}
    assert set(by_id) == {"builtin-schema-org", "builtin-w3c-org", "builtin-prov-o", "builtin-foaf", "builtin-iof-core"}
    for p in packs:
        assert p["builtin"] is True and p["license"] and p["license_note"] and p["source_iri"].startswith("http")
        assert p["classes"] > 5 and p["relations"] > 10 and p["homepage"] and p["description"]
    assert by_id["builtin-w3c-org"]["axioms"] >= 10 and by_id["builtin-iof-core"]["classes"] == 102
    # they are part of the normal library listing too, flagged as built in
    lib = {p["id"]: p for p in client.get("/api/ontology/library").json()}
    assert lib["builtin-foaf"]["builtin"] is True and lib["fibo-loans"]["builtin"] is False
    assert lib["builtin-prov-o"]["source_iri"] == "http://www.w3.org/ns/prov#"
    # every pack file: header + a valid ontology whose terms all keep their original IRI
    for p in library.builtin_packs():
        header, o = library.load_builtin(p["id"])
        assert header["id"] == p["id"] and header["license"] == p["license"] and header["source_iri"] == p["source_iri"]
        assert all(c.iri for c in o.classes) and all(r.iri for r in o.relations)
        assert all(pr.iri for c in o.classes for pr in c.properties)
        assert not [f for f in o.consistency() if f.severity == "error"]
    schema = library.load_builtin("builtin-schema-org")[1]
    assert {"Thing", "Person", "Organization", "Place", "Event", "CreativeWork", "Product"} <= {c.name for c in schema.classes}
    assert schema.rel("worksFor").iri == "https://schema.org/worksFor" and schema.rel("memberOf").inverse_of == "member"
    assert schema.cls("Person").iri == "https://schema.org/Person" and schema.is_a("Corporation", "Organization")
    org = library.load_builtin("builtin-w3c-org")[1]
    assert org.rel("transitiveSubOrganizationOf").transitive and org.rel("headOf").sub_relation_of == "memberOf"
    assert org.cls("Organization").iri == "http://www.w3.org/ns/org#Organization"
    prov = library.load_builtin("builtin-prov-o")[1]
    assert prov.cls("Entity").disjoint_with == ["Activity"] and prov.rel("wasGeneratedBy").inverse_of == "generated"
    foaf = library.load_builtin("builtin-foaf")[1]
    assert foaf.rel("primaryTopic").functional and foaf.rel("homepage").inverse_functional
    assert foaf.rel("topicInterest").iri == "http://xmlns.com/foaf/0.1/topic_interest"
    iof = library.load_builtin("builtin-iof-core")[1]
    assert iof.cls("Supplier").iri == "https://spec.industrialontologies.org/ontology/construct/Supplier"
    assert iof.cls("Process").iri == "http://purl.obolibrary.org/obo/BFO_0000015" and iof.rel("occursDuring").transitive


def test_builtin_packs_merge_offline(client, monkeypatch, tmp_path):
    def no_network(*a, **k):
        raise AssertionError("a built-in pack must not download anything")

    monkeypatch.setattr(httpx.Client, "get", no_network)
    monkeypatch.setattr(library, "Fetcher", no_network)
    setup(client)                                                  # workspace with its own ontology (version 1)
    lib = f"{BASE}/ontology/library"
    dry = client.post(f"{lib}/builtin-w3c-org", json={"dry_run": True}).json()
    assert dry["dry_run"] is True and dry["report"]["files"] == 1 and dry["report"]["classes"] == 11
    r = client.post(f"{lib}/builtin-w3c-org", json={})
    assert r.status_code == 200 and r.json()["version"] == 2 and r.json()["report"]["unresolved_imports"] == 0
    assert client.post(f"{lib}/builtin-prov-o").json()["version"] == 3
    assert client.post(f"{lib}/builtin-foaf").json()["version"] == 4
    assert client.post(f"{lib}/builtin-schema-org").json()["version"] == 5
    assert client.post(f"{lib}/builtin-iof-core").json()["version"] == 6
    o = Ontology.model_validate(client.get(f"{BASE}/ontology").json()["ontology"])
    assert o.cls("Part") is not None and o.rel("partOf").transitive            # the workspace's own terms survive
    assert o.cls("Person").parent == "Agent" and o.cls("Person").iri is None   # existing names win on merge
    assert o.rel("subOrganizationOf").iri == "http://www.w3.org/ns/org#subOrganizationOf"
    assert o.cls("Activity").iri == "http://www.w3.org/ns/prov#Activity" and o.cls("Supplier") and o.cls("CreativeWork")
    # the merged axioms become rules like any other
    rules = {x["id"] for x in client.get(f"{BASE}/reasoning/rules").json()["rules"]}
    assert {"transitive:transitiveSubOrganizationOf", "sub:subOrganizationOf:transitiveSubOrganizationOf",
            "inverse:wasGeneratedBy:generated", "transitive:containedInPlace"} <= rules
    versions = client.get(f"{BASE}/ontology/versions").json()
    assert versions[0]["note"] == "library merge: builtin-iof-core"
    # export keeps the original IRIs
    ttl = client.get(f"{BASE}/ontology/export", params={"format": "owl"}).text
    assert "http://www.w3.org/ns/org#" in ttl and "TransitiveProperty" in ttl
    assert client.post(f"{lib}/builtin-nope").status_code == 404
    assert client.post(f"{lib}/builtin-iof-core", json={"max_classes": 5}).status_code == 422
    # and through the CLI
    monkeypatch.setattr(cli, "_ensure_ws", lambda *a, **k: None)
    import argparse

    cli.cmd_library(argparse.Namespace(action="import", pack="builtin-foaf", ws=WS, replace=False, dry_run=False))
    assert client.get(f"{BASE}/ontology/versions").json()[0]["note"] == "library merge: builtin-foaf"


def test_builtin_pack_errors(monkeypatch):
    with pytest.raises(KeyError):
        library.load_builtin("fibo-loans")                         # a download pack is not built in
    with pytest.raises(KeyError):
        library.load_builtin("nope")
    real = library.get_pack
    monkeypatch.setattr(library, "get_pack", lambda pid: real("builtin-foaf") | {"file": "missing.json"})
    with pytest.raises(library.OntologyImportError, match="could not be loaded"):
        library.load_builtin("builtin-foaf")
    files = sorted(p.name for p in resources.files("graphbuilder.ontology").joinpath("packs").iterdir())
    assert files == ["foaf.json", "iof-core.json", "prov-o.json", "schema-org.json", "w3c-org.json"]
    assert all(json.loads(resources.files("graphbuilder.ontology").joinpath("packs", f).read_text("utf-8"))["ontology"]
               for f in files)


def test_unknown_terms_count_promote_ignore(client):
    setup(client)
    with session_scope() as s:
        assert svc.count_unknown_term(s, WS, "  ", "class") is None
        with pytest.raises(svc.ReasoningError):
            svc.count_unknown_term(s, WS, "x", "property")
        svc.count_unknown_term(s, WS, "supply contract", "class", "the supply contract with Acme")
        for i in range(7):
            row = svc.count_unknown_term(s, WS, "supply contract", "class", f"example {i}")
        assert row["count"] == 8 and len(row["examples"]) == 5 and row["status"] == "seen"
        svc.count_unknown_term(s, WS, "supplied by", "relation", "bolts supplied by Acme", n=3)
        svc.count_unknown_term(s, WS, "9lives", "class")
        svc.count_unknown_term(s, WS, "Part", "class")
        svc.count_unknown_term(s, WS, "noise", "relation")
    terms = client.get(f"{BASE}/reasoning/unknown-terms").json()
    assert [(t["term"], t["kind"], t["count"]) for t in terms][:2] == [("supply contract", "class", 8),
                                                                       ("supplied by", "relation", 3)]
    ids = {t["term"]: t["id"] for t in terms}
    assert [t["term"] for t in client.get(f"{BASE}/reasoning/unknown-terms", params={"kind": "relation"}).json()] == [
        "supplied by", "noise"]
    promote = f"{BASE}/reasoning/unknown-terms"

    r = client.post(f"{promote}/{ids['supply contract']}/promote", json={"parent": "Thing", "description": "A contract"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["name"] == "SupplyContract" and out["status"] == "promoted" and out["version"] == out["promoted_version"] == 2
    o = Ontology.model_validate(client.get(f"{BASE}/ontology").json()["ontology"])
    assert o.cls("SupplyContract").parent == "Thing" and o.cls("SupplyContract").description == "A contract"
    assert client.get(f"{BASE}/ontology/versions").json()[0]["note"] == "promoted unknown class: supply contract -> SupplyContract"
    assert client.post(f"{promote}/{ids['supply contract']}/promote", json={}).status_code == 409
    assert client.post(f"{promote}/{ids['supply contract']}/ignore").status_code == 409

    # relation: needs domain and range; bad input is refused in plain language and changes nothing
    rid = ids["supplied by"]
    assert "needs a domain and a range" in client.post(f"{promote}/{rid}/promote", json={}).json()["detail"]
    r = client.post(f"{promote}/{rid}/promote", json={"domain": "Part", "range": "Nope"})
    assert r.status_code == 422 and "unknown class 'Nope'" in r.json()["detail"]
    r = client.post(f"{promote}/{rid}/promote", json={"domain": "Part", "range": "Org", "name": "Bad Name"})
    assert r.status_code == 422 and "camelCase" in r.json()["detail"]
    r = client.post(f"{promote}/{rid}/promote", json={"domain": "Part", "range": "Org", "name": "partOf"})
    assert r.status_code == 409 and "already exists" in r.json()["detail"]
    r = client.post(f"{promote}/{rid}/promote", json={"domain": "Part", "range": "Org", "view": "causal"})
    assert r.status_code == 200 and r.json()["name"] == "suppliedBy" and r.json()["version"] == 3
    o = Ontology.model_validate(client.get(f"{BASE}/ontology").json()["ontology"])
    assert (o.rel("suppliedBy").domain, o.rel("suppliedBy").range, o.rel("suppliedBy").view) == ("Part", "Org", "causal")
    assert "Promoted from 3 unknown-term sightings" in o.rel("suppliedBy").description

    assert client.post(f"{promote}/{ids['9lives']}/promote").json()["name"] == "C9lives"     # made a valid class name
    assert client.post(f"{promote}/{ids['Part']}/promote").status_code == 409                # class already exists
    assert client.post(f"{promote}/missing/promote").status_code == 404
    assert client.post(f"{promote}/missing/ignore").status_code == 404

    r = client.post(f"{promote}/{ids['noise']}/ignore")
    assert r.status_code == 200 and r.json()["status"] == "ignored"
    with session_scope() as s:
        again = svc.count_unknown_term(s, WS, "noise", "relation")
        assert again["status"] == "ignored" and again["count"] == 2                          # keeps counting quietly
        assert s.query(AuditEvent).filter_by(action="reasoning.unknown_term_promoted").count() == 3
        assert s.query(AuditEvent).filter_by(action="reasoning.unknown_term_ignored").count() == 1
    by_status = client.get(f"{BASE}/reasoning/unknown-terms", params={"status": "seen"}).json()
    assert [t["term"] for t in by_status] == ["Part"]
    # another workspace cannot touch this workspace's terms
    setup(client, ws="other")
    assert client.post(f"/api/workspaces/other/reasoning/unknown-terms/{ids['Part']}/ignore").status_code == 404
