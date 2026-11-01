import json
from pathlib import Path

from rdflib import Graph, URIRef

from graphbuilder import jobs
from graphbuilder.ontology.importer import import_files
from graphbuilder.ontology.model import Ontology

FIBO = (Path(__file__).parent / "fixtures" / "mini_fibo.ttl").read_bytes()
FSE = "https://spec.edmcouncil.org/fibo/ontology/FBC/FunctionalEntities/FinancialServicesEntities/"


def test_import_mini_fibo_mapping():
    onto, rep = import_files([("mini_fibo.ttl", FIBO)])
    names = {c.name for c in onto.classes}
    assert {"Organization", "LegalPerson", "BusinessEntity", "FinancialInstitution", "Bank", "Contract", "Thing"} <= names
    be = onto.cls("BusinessEntity")
    assert be.parent == "LegalPerson" and "Organization" in be.description  # multi-inheritance noted
    assert onto.cls("Bank").label == "bank" and onto.cls("Bank").iri == FSE + "Bank"
    assert onto.is_a("Bank", "LegalPerson")
    # datatype properties attached and inherited
    assert onto.all_properties("Bank")["hasLegalName"].datatype == "string"
    assert onto.cls("Contract").properties[0].datatype == "date"
    # unionOf domain -> generic Thing; missing range -> Thing; inverse kept
    party = onto.rel("isPartyTo")
    assert party.domain == "Thing" and party.range == "Contract"
    assert onto.rel("hasParty").inverse_of == "isPartyTo"
    assert onto.rel("isRegulatedBy").domain == "FinancialInstitution"
    assert rep.generic_relations == 2 and rep.skipped.get("extra_superclasses") == 1


def test_namespace_filter_and_json_roundtrip():
    onto, _ = import_files([("mini_fibo.ttl", FIBO)], include_namespaces=[FSE])
    names = {c.name for c in onto.classes}
    # FSE classes plus their (out-of-namespace) superclasses are kept so the hierarchy stays intact
    assert {"FinancialInstitution", "Bank", "BusinessEntity"} <= names and "Contract" not in names
    again, _ = import_files([("o.json", json.dumps(onto.model_dump()).encode())])
    assert again == onto


def test_large_ontology_prompt_subset():
    classes = [{"name": f"Filler{i}", "description": "unrelated"} for i in range(200)]
    classes += [{"name": "Bank"}, {"name": "CreditCard", "label": "credit card"}]
    onto = Ontology(classes=classes, relations=[{"name": "offers", "domain": "Bank", "range": "CreditCard"}])
    sub = onto.subset_for("The bank offers a premium credit card.", max_classes=10)
    assert {"Bank", "CreditCard"} <= {c.name for c in sub.classes} and len(sub.classes) <= 10
    assert [r.name for r in sub.relations] == ["offers"]


def test_import_api_dry_run_merge_and_export(client):
    client.post("/api/workspaces", json={"id": "fibo", "name": "FIBO", "seed": "bfsi"})
    ws = "/api/workspaces/fibo"
    files = [("files", ("mini_fibo.ttl", FIBO, "text/turtle"))]
    dry = client.post(f"{ws}/ontology/import", files=files, data={"dry_run": "true", "mode": "merge"}).json()
    assert dry["dry_run"] and dry["report"]["classes"] == 7
    assert client.get(f"{ws}/ontology").json()["version"] == 1  # nothing saved

    r = client.post(f"{ws}/ontology/import", files=files, data={"mode": "replace"})
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 2
    onto = client.get(f"{ws}/ontology").json()["ontology"]
    assert "Bank" in {c["name"] for c in onto["classes"]} and "Regulator" not in {c["name"] for c in onto["classes"]}

    # exports keep FIBO IRIs
    g = Graph().parse(data=client.get(f"{ws}/ontology/export").text, format="turtle")
    assert (URIRef(FSE + "Bank"), None, None) in g

    # extraction now uses FIBO classes; validation is subclass-aware
    client.app  # noqa: B018
    from graphbuilder.llm import FakeLLM, set_llm

    set_llm(FakeLLM({"ExtractionResult": lambda s, u: {
        "entities": [
            {"ref": "a", "class_name": "Bank", "name": "Axis Bank", "properties": {"hasLegalName": "Axis Bank Limited"},
             "evidence": "Axis Bank signed", "confidence": 0.9},
            {"ref": "b", "class_name": "Contract", "name": "Card Services Agreement",
             "properties": {"hasEffectiveDate": "2024-01-01"}, "evidence": "Card Services Agreement", "confidence": 0.9}],
        "relations": [{"source_ref": "a", "relation": "isPartyTo", "target_ref": "b",
                       "evidence": "Axis Bank signed the Card Services Agreement", "confidence": 0.9}]}}))
    client.post(f"{ws}/documents/text", json={"title": "c", "text": "Axis Bank signed the Card Services Agreement on 1 Jan 2024."})
    jobs.drain()
    cands = client.get(f"{ws}/candidates").json()["items"]
    assert len(cands) == 3 and all(not c["errors"] for c in cands)

    bad = client.post(f"{ws}/ontology/import", files=[("files", ("x.ttl", b"not turtle {{", "text/turtle"))])
    assert bad.status_code == 422
