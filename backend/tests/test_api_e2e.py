import pytest
from fastapi import HTTPException
from rdflib import Graph

from graphbuilder import jobs
from graphbuilder.auth import Principal, require

from .conftest import DOC1, DOC2

WS = "/api/workspaces/acme"


def setup_ws(client):
    r = client.post("/api/workspaces", json={"id": "acme", "name": "Acme Bank", "seed": "bfsi"})
    assert r.status_code == 201, r.text


def ingest(client, text, title):
    r = client.post(f"{WS}/documents/text", json={"title": title, "text": text})
    assert r.status_code == 201, r.text
    assert jobs.drain() >= 1
    return r.json()


def pending(client, **params):
    return client.get(f"{WS}/candidates", params={"status": "pending", **params}).json()["items"]


def test_health(client):
    assert client.get("/api/health").json()["status"] == "ok"


def test_full_governed_pipeline(client):
    setup_ws(client)
    up = ingest(client, DOC1, "hdfc")
    assert up["redactions"] == {"PAN": 1, "EMAIL": 1}

    job = client.get(f"{WS}/jobs/{up['job_id']}").json()
    assert job["status"] == "done" and job["result"]["candidates"] > 0

    cands = pending(client)
    ents = [c for c in cands if c["kind"] == "entity"]
    names = sorted(c["payload"]["name"] for c in ents)
    # within-document dedupe: "HDFC Bank Ltd" / "HDFC Bank" collapse to one pending entity; RBI too
    assert names.count("HDFC Bank Ltd") == 1 and "HDFC Bank" not in names
    assert "RBI" not in names
    assert all(c["evidence_verified"] for c in ents)

    bad = [c for c in cands if c["kind"] == "relation" and c["payload"]["relation"] == "offers"
           and c["payload"]["source"]["class_name"] == "Regulator"][0]
    assert not bad["evidence_verified"] and bad["confidence"] == 0.35 and bad["errors"]

    # invalid candidates can't be approved
    assert client.post(f"{WS}/candidates/{bad['id']}/approve").status_code == 422
    assert client.post(f"{WS}/candidates/{bad['id']}/reject", json={"note": "hallucinated"}).status_code == 200

    reg = [c for c in cands if c["kind"] == "relation" and c["payload"]["relation"] == "regulatedBy"][0]
    # relation before endpoints -> conflict, unless cascade
    assert client.post(f"{WS}/candidates/{reg['id']}/approve").status_code == 409
    r = client.post(f"{WS}/candidates/{reg['id']}/approve", json={"cascade": True})
    assert r.status_code == 200 and r.json()["status"] == "approved"

    # bulk approve the rest
    rest = [c["id"] for c in pending(client)]
    out = client.post(f"{WS}/candidates/bulk", json={"ids": rest, "action": "approve"}).json()
    assert not out["failed"], out

    stats = client.get(f"{WS}/stats").json()
    assert stats["graph"]["nodes"] == 4  # HDFC, RBI, Regalia, Master Direction
    assert stats["graph"]["edges"] == 4

    # entity resolution across documents: "HDFC Bank Limited" -> existing node
    ingest(client, DOC2, "growth")
    c2 = pending(client)
    hdfc = [c for c in c2 if c["kind"] == "entity" and c["payload"]["name"] == "HDFC Bank Limited"][0]
    assert hdfc["resolved_existing"]
    ghost = [c for c in c2 if c["payload"].get("name") == "Growth Partners"][0]
    assert not ghost["evidence_verified"]
    rel = [c for c in c2 if c["kind"] == "relation"][0]
    assert client.post(f"{WS}/candidates/{rel['id']}/approve", json={"cascade": True}).status_code == 200
    assert client.post(f"{WS}/candidates/{hdfc['id']}/approve").status_code == 200
    node = client.get(f"{WS}/graph/nodes/{hdfc['entity_id']}").json()
    assert "HDFC Bank Limited" in node["aliases"] and len(node["sources"]) >= 2
    assert node["properties"]["headquarters"] == "Mumbai"

    # search + neighborhood
    hits = client.get(f"{WS}/graph/search", params={"q": "hdfc"}).json()
    assert hits[0]["id"] == hdfc["entity_id"]
    nb = client.get(f"{WS}/graph/neighborhood", params={"ids": hdfc["entity_id"], "depth": 1}).json()
    assert {e["relation"] for e in nb["edges"]} >= {"regulatedBy", "offers", "appliesTo", "directorOf"}

    # GraphRAG chat with citations + provenance
    ans = client.post(f"{WS}/chat", json={"question": "Who regulates HDFC Bank?"}).json()
    assert "[F1]" in ans["answer"] and ans["facts"] and ans["seeds"][0] == hdfc["entity_id"]
    assert any(f["sources"] and f["sources"][0]["evidence"] for f in ans["facts"])

    # NL -> structured plan -> traversal
    q = client.post(f"{WS}/query", json={"question": "Who regulates HDFC Bank?"}).json()
    names = {n["name"] for n in q["result"]["nodes"] if n["id"] in q["result"]["result_ids"]}
    assert names == {"Reserve Bank of India"}
    assert "FinancialInstitution" in q["plan"]["start_classes"]  # subclass expansion

    bad_plan = client.post(f"{WS}/query/plan", json={"start_class": "Nope"})
    assert bad_plan.status_code == 422

    # exports
    ttl = client.get(f"{WS}/graph/export", params={"format": "ttl"}).text
    assert len(Graph().parse(data=ttl, format="turtle")) > 50
    assert "sh:NodeShape" in client.get(f"{WS}/ontology/export", params={"format": "shacl"}).text

    # audit trail
    actions = {a["action"] for a in client.get(f"{WS}/audit", params={"limit": 500}).json()}
    assert {"workspace.create", "ontology.version", "document.upload", "candidate.approve",
            "candidate.reject", "chat.ask"} <= actions


def test_edit_candidate_then_approve(client):
    setup_ws(client)
    ingest(client, DOC2, "growth")
    p = [c for c in pending(client) if c["payload"].get("name") == "Aditya Puri"][0]
    r = client.patch(f"{WS}/candidates/{p['id']}", json={"properties": {"role": "Director", "bogus": 1}})
    assert r.json()["errors"]
    r = client.patch(f"{WS}/candidates/{p['id']}", json={"properties": {"role": "Director"}, "name": "Aditya Puri"})
    assert r.json()["errors"] == []
    assert client.post(f"{WS}/candidates/{p['id']}/approve").status_code == 200


def test_schema_proposal_flow(client):
    setup_ws(client)
    client.post(f"{WS}/documents/text", json={"title": "x", "text": DOC1, "extract": False})
    job_id = client.post(f"{WS}/ontology/propose", json={}).json()["job_id"]
    jobs.drain()
    job = client.get(f"{WS}/jobs/{job_id}").json()
    assert job["status"] == "done"
    prop = job["result"]["proposal"]
    assert [c["name"] for c in prop["classes"]] == ["CreditCard"]
    assert [r["name"] for r in prop["relations"]] == ["rewardsPartner"]
    assert len(job["result"]["warnings"]) == 2
    r = client.post(f"{WS}/ontology/apply-proposal",
                    json={"job_id": job_id, "classes": ["CreditCard"], "relations": ["rewardsPartner"]})
    assert r.status_code == 200 and r.json()["version"] == 2
    d = client.get(f"{WS}/ontology/diff", params={"a": 1, "b": 2}).json()
    assert d["classes_added"] == ["CreditCard"] and d["relations_added"] == ["rewardsPartner"]


def test_duplicate_upload_and_unsupported(client):
    setup_ws(client)
    a = client.post(f"{WS}/documents/text", json={"title": "a", "text": "same text", "extract": False}).json()
    b = client.post(f"{WS}/documents/text", json={"title": "b", "text": "same text", "extract": False}).json()
    assert b["duplicate"] and b["document_id"] == a["document_id"]
    r = client.post(f"{WS}/documents", files={"file": ("x.exe", b"MZ...", "application/octet-stream")})
    assert r.status_code == 415


def test_workspace_isolation(client):
    setup_ws(client)
    ingest(client, DOC2, "growth")
    ids = [c["id"] for c in pending(client)]
    client.post(f"{WS}/candidates/bulk", json={"ids": ids, "action": "approve"})
    client.post("/api/workspaces", json={"id": "other", "name": "Other", "seed": "bfsi"})
    assert client.get("/api/workspaces/other/stats").json()["graph"]["nodes"] == 0
    assert client.get(f"/api/workspaces/other/candidates/{ids[0]}").status_code == 404
    assert client.get("/api/workspaces/missing/stats").status_code == 404


def test_rbac():
    dep = require("reviewer")
    assert dep(Principal("a", ["reviewer"])).sub == "a"
    assert dep(Principal("b", ["admin"])).sub == "b"
    with pytest.raises(HTTPException) as e:
        dep(Principal("c", ["viewer"]))
    assert e.value.status_code == 403
