"""Reasoning: conflict detection (every kind), decisions, the optional temporal module, permissions."""

import sys
import types

from graphbuilder import jobs
from graphbuilder.auth import Principal, get_principal
from graphbuilder.db import AuditEvent, Candidate, session_scope
from graphbuilder.graph import get_graph_store
from graphbuilder.graph.base import GraphEdge, Source, edge_id
from graphbuilder.ontology.model import Ontology, RelationDef
from graphbuilder.reasoning import service as svc
from graphbuilder.reasoning.conflicts import norm_period, overlaps
from graphbuilder.reasoning.models import ReasoningConflict

from .test_reasoning import BASE, WS, derived, edge, edges, node, onto, run, setup


def no_temporal(monkeypatch):
    monkeypatch.setattr(svc, "temporal_service", lambda: None)


def fake_temporal(monkeypatch, periods=None, ledger=None, **extra):
    mod = types.ModuleType("graphbuilder.temporal.service")
    if periods is not None:
        mod.edge_periods = lambda s, ws, ids: {k: v for k, v in periods.items() if k in ids}
    if ledger is not None:
        def ledger_append(s, ws, actor, action, subject_type, subject_id, before=None, after=None, note=""):
            ledger.append((ws, actor, action, subject_type, subject_id, after, note))

        mod.ledger_append = ledger_append
    for k, v in extra.items():
        setattr(mod, k, v)
    monkeypatch.setitem(sys.modules, "graphbuilder.temporal.service", mod)
    return mod


def scan(client, ws: str = WS) -> dict:
    r = client.post(f"/api/workspaces/{ws}/reasoning/conflicts/scan")
    assert r.status_code == 202, r.text
    jobs.drain()
    job = client.get(f"/api/workspaces/{ws}/jobs/{r.json()['job_id']}").json()
    assert job["status"] == "done", job
    return job["result"]


def conflicts(client, **params) -> list[dict]:
    r = client.get(f"{BASE}/reasoning/conflicts", params=params)
    assert r.status_code == 200, r.text
    return r.json()["items"]


def resolve(client, cid: str, choice: str, **body):
    return client.post(f"{BASE}/reasoning/conflicts/{cid}/resolve", json={"choice": choice, **body})


def test_functional_conflict_and_decisions(client, monkeypatch):
    no_temporal(monkeypatch)
    setup(client)
    ann, pune, agra, b1 = node("Person", "Ann"), node("Thing", "Pune"), node("Thing", "Agra"), node("Thing", "Badge 1")
    bob = node("Person", "Bob")
    e1, e2 = sorted([edge(ann, "bornIn", pune, cand="cand-pune"), edge(ann, "bornIn", agra, cand="cand-agra")])
    edge(ann, "hasBadge", b1)
    edge(bob, "hasBadge", b1)                                      # inverse-functional: one holder per badge
    res = scan(client)
    assert res["by_kind"] == {"functional": 2} and res["new"] == 2 and res["temporal"] is False
    [c] = [c for c in conflicts(client, kind="functional") if c["facts"][0]["relation"] == "bornIn"]
    assert c["status"] == "open" and c["choices"] == ["keep_a", "keep_b", "keep_both", "ignore"]
    a, b = c["facts"]
    assert (a["label"], b["label"]) == ("A", "B") and [a["edge_id"], b["edge_id"]] == [e1, e2]
    assert a["source_name"] == "Ann" and {a["target_name"], b["target_name"]} == {"Pune", "Agra"}
    assert a["evidence"][0] == {"candidate_id": a["candidate_ids"][0], "document_id": "d1", "chunk_id": "k1",
                                "evidence": "bornIn evidence"}
    assert "allows one target per source at a time" in c["summary"]
    [other] = [c2 for c2 in conflicts(client) if c2["id"] != c["id"]]
    assert "one source per target" in other["summary"]

    # keep A: nothing is deleted; the answer says which candidates the reviewer has to reject
    assert resolve(client, c["id"], "nonsense").status_code == 422
    assert resolve(client, "missing", "ignore").status_code == 404
    r = resolve(client, c["id"], "keep_a", note="birth certificate says so")
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "resolved" and out["resolution"] == "keep_a" and out["resolved_by"] == "dev-user"
    assert out["action"]["reject_candidates"] == b["candidate_ids"] and out["action"]["asserted_edges"] == [e2]
    assert out["action"]["retracted_edges"] == [] and "asserted facts are not deleted" in out["action"]["todo"][0]
    assert out["action"]["recorded_in"] == "audit" and {e1, e2} <= set(edges())
    with session_scope() as s:
        ev = s.query(AuditEvent).filter_by(action="reasoning.conflict_resolved").one()
        assert ev.target_id == c["id"] and ev.details["choice"] == "keep_a" and ev.actor == "dev-user"
    assert resolve(client, c["id"], "keep_b").status_code == 409          # already decided

    # keep both with periods; the decision survives the next scan, which finds nothing new
    r = resolve(client, other["id"], "keep_both", periods={"A": {"valid_from": "2020-01-01", "valid_to": "2021-01-01"},
                                                            "B": {"valid_from": "2021-01-02", "valid_to": None}})
    assert r.json()["action"]["periods"]["B"]["valid_from"] == "2021-01-02"
    assert "Apply the given validity periods" in r.json()["action"]["todo"][0]
    again = scan(client)
    assert again["found"] == 2 and again["new"] == 0
    assert {c["status"] for c in conflicts(client)} == {"resolved"} and conflicts(client, status="open") == []
    assert client.get(f"{BASE}/reasoning/conflicts", params={"kind": "nope"}).status_code == 422
    assert client.get(f"{BASE}/reasoning/status").json()["conflicts"] == {"resolved": 2}


def test_cleared_and_reopened(client, monkeypatch):
    no_temporal(monkeypatch)
    setup(client)
    ann, pune, agra = node("Person", "Ann"), node("Thing", "Pune"), node("Thing", "Agra")
    edge(ann, "bornIn", pune)
    e2 = edge(ann, "bornIn", agra)
    scan(client)
    get_graph_store().delete_edge(WS, e2)
    assert scan(client)["cleared"] == 1 and conflicts(client)[0]["status"] == "cleared"
    edge(ann, "bornIn", agra)
    assert scan(client)["new"] == 1 and conflicts(client)[0]["status"] == "open"
    r = resolve(client, conflicts(client)[0]["id"], "keep_both")
    assert "Give each fact a validity period" in r.json()["action"]["todo"][0]
    r2 = resolve(client, conflicts(client)[0]["id"], "ignore")
    assert r2.status_code == 409


def test_asymmetric_irreflexive_and_domain_range(client, monkeypatch):
    no_temporal(monkeypatch)
    setup(client)
    a, b, ann = node("Part", "A"), node("Part", "B"), node("Person", "Ann")
    edge(a, "partOf", b)
    edge(b, "partOf", a)
    loop = edge(a, "partOf", a)
    bad = edge(ann, "hasPart", b)                                  # a Person where a Part is required
    get_graph_store().upsert_edge(WS, GraphEdge(id="e_x", source=a, target=b, relation="notInOntology"))
    res = scan(client)
    assert res["by_kind"] == {"asymmetric": 1, "irreflexive": 1, "disjoint_classes": 1}
    [asym] = conflicts(client, kind="asymmetric")
    assert "'partOf' is asymmetric" in asym["summary"] and len(asym["facts"]) == 2
    [irr] = conflicts(client, kind="irreflexive")
    assert irr["choices"] == ["remove", "ignore"] and irr["facts"][0]["edge_id"] == loop
    [dr] = conflicts(client, kind="disjoint_classes")
    assert dr["facts"][0]["violates"] == "domain" and "the domain of 'hasPart' is Part, but 'Ann' is a Person" in dr["summary"]
    out = resolve(client, dr["id"], "remove").json()
    assert out["action"]["asserted_edges"] == [bad] and bad in edges()        # asserted: reported, not deleted
    assert resolve(client, irr["id"], "ignore").json()["status"] == "ignored"
    assert resolve(client, asym["id"], "keep_b").json()["action"]["asserted_edges"] == [asym["facts"][0]["edge_id"]]


def test_entity_typed_with_disjoint_classes(client, monkeypatch):
    no_temporal(monkeypatch)
    setup(client)
    acme = node("Org", "Acme")
    other = node("Part", "Bolt")
    with session_scope() as s:
        def cand(cls, eid, status="approved"):
            return Candidate(workspace_id=WS, kind="entity", status=status, entity_id=eid, document_id="d9",
                             chunk_id="k9", payload={"class_name": cls, "name": "Acme"}, evidence=f"Acme the {cls}")
        s.add_all([cand("Org", acme), cand("Person", acme), cand("Agent", acme), cand("Person", acme, "pending"),
                   cand("Person", "n_gone"), cand("Part", other)])
    res = scan(client)
    assert res["by_kind"] == {"disjoint_classes": 1}
    [c] = conflicts(client)
    assert c["summary"] == "'Acme' is typed as both Org and Person, but Org and Person are disjoint"
    a, b = c["facts"]
    assert (a["class_name"], a["current"], b["class_name"], b["current"]) == ("Org", True, "Person", False)
    assert len(b["candidate_ids"]) == 1 and b["evidence"][0]["document_id"] == "d9" and c["choices"][:2] == ["keep_a", "keep_b"]
    out = resolve(client, c["id"], "keep_a").json()
    assert out["action"]["reject_candidates"] == b["candidate_ids"] and "type 'Acme' as Person" in out["action"]["todo"][0]


def test_derived_vs_asserted_is_resolved_by_retracting_the_derived_fact(client, monkeypatch):
    no_temporal(monkeypatch)
    o = onto()
    o.relations += [RelationDef(name="capitalOf", domain="Thing", range="Thing", inverse_of="hasCapital"),
                    RelationDef(name="hasCapital", domain="Thing", range="Thing", functional=True)]
    setup(client, Ontology(classes=o.classes, relations=o.relations))
    paris, lyon, france = node("Thing", "Paris"), node("Thing", "Lyon"), node("Thing", "France")
    edge(lyon, "capitalOf", france)
    run(client)
    d = edge_id(WS, france, "hasCapital", lyon)
    asserted = edge(france, "hasCapital", paris)                   # contradicts the derived fact
    a, b = node("Part", "A"), node("Part", "B")
    edge(a, "partOf", b)
    run_edge = edge_id(WS, b, "partOf", a)                         # a derived-looking edge that breaks asymmetry
    get_graph_store().upsert_edge(WS, GraphEdge(id=run_edge, source=b, target=a, relation="partOf", sources=[
        Source(candidate_id="derived:x", approved_by="reasoner:inverse:hasPart:partOf")]))
    res = scan(client)
    assert res["by_kind"] == {"derived_vs_asserted": 2}
    [c] = [c for c in conflicts(client, kind="derived_vs_asserted") if c["facts"][0]["relation"] == "hasCapital"]
    fa, fb = c["facts"]
    assert (fa["edge_id"], fa["derived"], fb["edge_id"], fb["derived"]) == (asserted, False, d, True)
    assert fb["derived_by"] == "inverse:capitalOf:hasCapital" and c["choices"] == ["keep_a", "ignore"]
    assert c["summary"].startswith("Derived fact 'France hasCapital Lyon' contradicts asserted fact")
    out = resolve(client, c["id"], "keep_a").json()
    assert out["action"]["retracted_edges"] == [d] and out["action"]["reject_candidates"] == []
    assert d not in edges() and asserted in edges()
    assert d not in {x["edge_id"] for x in derived(client)}
    [gone] = [x for x in derived(client, status="retracted") if x["edge_id"] == d]
    assert gone["retract_reason"].startswith(f"conflict {c['id']} resolved")
    # the other one has no record in reasoning_derived: nothing to retract, nothing asserted to report
    [c2] = conflicts(client, status="open")
    assert resolve(client, c2["id"], "keep_a").json()["action"]["retracted_edges"] == []


def test_ontology_findings_are_conflicts(client, monkeypatch):
    no_temporal(monkeypatch)
    o = onto()
    o.relations += [RelationDef(name="owns", domain="Person", range="Part", inverse_of="ownedBy"),
                    RelationDef(name="ownedBy", domain="Person", range="Part")]
    setup(client, Ontology(classes=o.classes, relations=o.relations))
    assert scan(client)["by_kind"] == {"ontology": 1}
    [c] = conflicts(client, kind="ontology")
    assert c["choices"] == ["ignore"] and "do not have mirrored domain and range" in c["summary"]
    assert c["facts"][0] | {"label": "A"} == {"label": "A", "type": "ontology", "term": "owns", "term_kind": "relation",
                                              "field": "inverse_of", "code": "inverse_mismatch", "severity": "warning",
                                              "derived": False}
    assert client.get(f"{BASE}/reasoning/rules").json()["findings"][0]["code"] == "inverse_mismatch"
    assert resolve(client, c["id"], "ignore").json()["status"] == "ignored"
    assert scan(client)["new"] == 0 and conflicts(client)[0]["status"] == "ignored"   # stays ignored


def test_with_temporal_module_periods_decide(client, monkeypatch):
    setup(client)
    ann, pune, agra, goa = node("Person", "Ann"), node("Thing", "Pune"), node("Thing", "Agra"), node("Thing", "Goa")
    e1, e2, e3 = edge(ann, "bornIn", pune), edge(ann, "bornIn", agra), edge(ann, "bornIn", goa)
    ledger: list = []
    periods = {e1: [("2000-01-01", "2005-12-31")], e2: [{"valid_from": "2006-01-01", "valid_to": None}],
               e3: [("2004-01-01", "2004-06-30"), ("2004-03-01", "2004-09-01"), ("2010-01-01", "2009-01-01")],
               "e_not_in_graph": [("2000-01-01", "1999-01-01")]}
    fake_temporal(monkeypatch, periods, ledger)
    res = scan(client)
    assert res["temporal"] is True and res["by_kind"] == {"functional": 1, "temporal_overlap": 1}
    [f] = conflicts(client, kind="functional")                     # Pune and Goa overlap; Agra starts after Pune ends
    assert {x["edge_id"] for x in f["facts"]} == {e1, e3} and "their valid periods overlap" in f["summary"]
    assert {"valid_from": "2000-01-01", "valid_to": "2005-12-31"} in [p for x in f["facts"] for p in x["periods"]]
    [t] = conflicts(client, kind="temporal_overlap")
    assert t["facts"][0]["edge_id"] == e3 and "ends before it starts" in t["summary"] and t["choices"] == ["keep_both", "ignore"]
    out = resolve(client, f["id"], "keep_b", note="n").json()
    assert out["action"]["recorded_in"] == "ledger"
    [(ws, actor, action, stype, sid, after, note)] = ledger
    assert (ws, actor, action, stype, sid, note) == (WS, "dev-user", "correct", "conflict", f["id"], "n")
    assert after["decision"] == "reasoning.conflict_resolved" and after["choice"] == "keep_b"
    with session_scope() as s:
        assert s.query(AuditEvent).filter_by(action="reasoning.conflict_resolved").count() == 0
    assert client.get(f"{BASE}/reasoning/status").json()["temporal"] is True
    # periods that only overlap each other (none backwards)
    periods[e3] = periods[e3][:2]
    scan(client)
    assert "validity periods overlap each other" in conflicts(client, kind="temporal_overlap")[0]["summary"]


def test_temporal_module_failures_fall_back(client, monkeypatch):
    setup(client)
    ann, pune, agra = node("Person", "Ann"), node("Thing", "Pune"), node("Thing", "Agra")
    edge(ann, "bornIn", pune)
    edge(ann, "bornIn", agra)

    def boom(*a, **k):
        raise RuntimeError("temporal is down")

    fake_temporal(monkeypatch, edge_periods=boom, ledger_append=boom)
    res = scan(client)                                             # no periods known: any two targets conflict
    assert res["temporal"] is True and res["by_kind"] == {"functional": 1}
    out = resolve(client, conflicts(client)[0]["id"], "ignore").json()
    assert out["action"]["recorded_in"] == "audit" and out["status"] == "ignored"
    # a temporal module without these hooks behaves like no periods / audit
    fake_temporal(monkeypatch)
    with session_scope() as s:
        assert svc.edge_periods(s, WS, ["e1"]) == {}
        assert svc.record_decision(s, WS, "t", "reasoning.conflict_resolved", "c1", {"choice": "ignore"}) == "audit"


def test_real_temporal_module_gets_the_decision(client):
    """With the temporal module built in: periods come from its fact versions, decisions go to its ledger."""
    import pytest

    temporal = pytest.importorskip("graphbuilder.temporal.service")
    o = onto()
    o.relations += [RelationDef(name="capitalOf", domain="Thing", range="Thing", inverse_of="hasCapital"),
                    RelationDef(name="hasCapital", domain="Thing", range="Thing", functional=True)]
    setup(client, Ontology(classes=o.classes, relations=o.relations))
    paris, lyon, france = node("Thing", "Paris"), node("Thing", "Lyon"), node("Thing", "France")
    edge(lyon, "capitalOf", france)
    run(client)
    edge(france, "hasCapital", paris)
    assert scan(client)["temporal"] is True
    [c] = conflicts(client, kind="derived_vs_asserted")
    out = resolve(client, c["id"], "keep_a", note="Paris it is").json()
    assert out["action"]["recorded_in"] == "ledger" and out["action"]["retracted_edges"]
    with session_scope() as s:
        [entry] = temporal.ledger_list(s, WS, subject_id=c["id"])["entries"]
        assert entry["action"] == "retract" and entry["after"]["decision"] == "reasoning.conflict_resolved"
        assert entry["note"] == "Paris it is"


def test_period_helpers():
    import datetime as dt

    assert norm_period((dt.date(2020, 1, 1), None)) == ("2020-01-01", None)
    assert norm_period({"valid_from": "", "valid_to": dt.datetime(2020, 1, 1, tzinfo=dt.UTC)})[1].startswith("2020-01-01T")
    assert norm_period(["2020"]) == ("2020", None)
    assert overlaps((None, None), ("2020", "2021")) and overlaps(("2020", None), (None, "2020"))
    assert not overlaps(("2022", None), (None, "2021")) and not overlaps((None, "2019"), ("2020", None))


def test_real_temporal_lookup_is_optional():
    assert svc.temporal_service() is None or hasattr(svc.temporal_service(), "__name__")


def test_permissions(client, monkeypatch):
    no_temporal(monkeypatch)
    setup(client)
    ann, pune, agra = node("Person", "Ann"), node("Thing", "Pune"), node("Thing", "Agra")
    edge(ann, "bornIn", pune)
    edge(ann, "bornIn", agra)
    scan(client)
    cid = conflicts(client)[0]["id"]
    with session_scope() as s:
        tid = svc.count_unknown_term(s, WS, "Gadget", "class")["id"]
    app = client.app

    def as_role(role):
        app.dependency_overrides[get_principal] = lambda: Principal(sub=role, roles=[role])

    try:
        as_role("viewer")
        for path in ("status", "rules", "derived", "conflicts", "unknown-terms"):
            assert client.get(f"{BASE}/reasoning/{path}").status_code == 200, path
        assert client.get("/api/reasoning/packs").status_code == 200
        assert client.post(f"{BASE}/reasoning/run", json={"dry_run": True}).status_code == 403
        assert client.post(f"{BASE}/reasoning/conflicts/scan").status_code == 403
        assert client.post(f"{BASE}/reasoning/conflicts/{cid}/resolve", json={"choice": "ignore"}).status_code == 403
        assert client.post(f"{BASE}/reasoning/unknown-terms/{tid}/promote", json={}).status_code == 403
        assert client.post(f"{BASE}/reasoning/unknown-terms/{tid}/ignore").status_code == 403
        assert client.delete(f"{BASE}/reasoning/derived").status_code == 403
        as_role("reviewer")
        assert client.post(f"{BASE}/reasoning/run", json={"dry_run": True}).status_code == 403
        assert client.post(f"{BASE}/reasoning/conflicts/scan").status_code == 403
        assert client.delete(f"{BASE}/reasoning/derived").status_code == 403
        r = client.post(f"{BASE}/reasoning/conflicts/{cid}/resolve", json={"choice": "ignore"})
        assert r.status_code == 200 and r.json()["resolved_by"] == "reviewer"
        assert client.post(f"{BASE}/reasoning/unknown-terms/{tid}/ignore").status_code == 200
        as_role("editor")
        assert client.post(f"{BASE}/reasoning/run", json={"dry_run": True}).status_code == 202
        assert client.post(f"{BASE}/reasoning/conflicts/scan").status_code == 202
        assert client.delete(f"{BASE}/reasoning/derived").status_code == 403
        as_role("admin")
        assert client.delete(f"{BASE}/reasoning/derived").status_code == 200
    finally:
        app.dependency_overrides.pop(get_principal, None)
    with session_scope() as s:
        assert s.query(ReasoningConflict).filter_by(workspace_id=WS, status="ignored").count() == 1
