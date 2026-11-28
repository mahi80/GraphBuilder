"""Reasoning: axioms -> derived facts (fixpoint, caps, truth maintenance, asserted precedence, explanations)."""

import pytest

from graphbuilder import jobs
from graphbuilder.db import AuditEvent, session_scope
from graphbuilder.graph import get_graph_store
from graphbuilder.graph.base import GraphEdge, GraphNode, Source, edge_id, node_id
from graphbuilder.ontology.model import ClassDef, Ontology, RelationDef
from graphbuilder.reasoning import service as svc
from graphbuilder.reasoning.conflicts import is_derived
from graphbuilder.reasoning.models import ReasoningDerived, get_reasoning_settings
from graphbuilder.reasoning.rules import Rule, compile_rules, forward_chain

WS = "rs"
BASE = f"/api/workspaces/{WS}"


def onto(**rel_kw) -> Ontology:
    """Parts, people and organizations with one axiom of every kind."""
    return Ontology(
        classes=[ClassDef(name="Thing"), ClassDef(name="Part", parent="Thing"),
                 ClassDef(name="Agent", parent="Thing"),
                 ClassDef(name="Person", parent="Agent", disjoint_with=["Org"]),
                 ClassDef(name="Org", parent="Agent"), ClassDef(name="Membership", parent="Thing")],
        relations=[
            RelationDef(name="partOf", domain="Part", range="Part", transitive=True, inverse_of="hasPart",
                        asymmetric=True, irreflexive=True),
            RelationDef(name="hasPart", domain="Part", range="Part"),
            RelationDef(name="knows", domain="Person", range="Person", symmetric=True),
            RelationDef(name="memberOf", domain="Agent", range="Org", chain=[["hasMembership", "inOrg"]]),
            RelationDef(name="headOf", domain="Agent", range="Org", sub_relation_of="memberOf"),
            RelationDef(name="hasMembership", domain="Agent", range="Membership"),
            RelationDef(name="inOrg", domain="Membership", range="Org"),
            RelationDef(name="bornIn", domain="Person", range="Thing", functional=True, **rel_kw),
            RelationDef(name="hasBadge", domain="Person", range="Thing", inverse_functional=True),
        ])


def setup(client, o: Ontology | None = None, ws: str = WS) -> None:
    assert client.post("/api/workspaces", json={"id": ws, "name": ws}).status_code == 201
    r = client.put(f"/api/workspaces/{ws}/ontology", json={"ontology": (o or onto()).model_dump(), "note": "t"})
    assert r.status_code == 200, r.text


def node(cls: str, name: str, ws: str = WS) -> str:
    nid = node_id(ws, cls, name.lower())
    get_graph_store().upsert_node(ws, GraphNode(id=nid, class_name=cls, name=name))
    return nid


def edge(a: str, rel: str, b: str, ws: str = WS, cand: str = "c1", conf: float = 0.9) -> str:
    eid = edge_id(ws, a, rel, b)
    get_graph_store().upsert_edge(ws, GraphEdge(id=eid, source=a, target=b, relation=rel, confidence=conf, sources=[
        Source(candidate_id=cand, document_id="d1", chunk_id="k1", evidence=f"{rel} evidence", confidence=conf)]))
    return eid


def edges(ws: str = WS) -> dict[str, GraphEdge]:
    return {e.id: e for e in get_graph_store().export(ws).edges}


def run(client, ws: str = WS, **body) -> dict:
    r = client.post(f"/api/workspaces/{ws}/reasoning/run", json={"enable": True, **body})
    assert r.status_code == 202, r.text
    jobs.drain()
    job = client.get(f"/api/workspaces/{ws}/jobs/{r.json()['job_id']}").json()
    assert job["status"] == "done", job
    return job["result"]


def derived(client, **params) -> list[dict]:
    r = client.get(f"{BASE}/reasoning/derived", params=params)
    assert r.status_code == 200, r.text
    return r.json()["items"]


def facts(client, **params) -> set[str]:
    return {f"{d['source_name']} {d['relation']} {d['target_name']}" for d in derived(client, **params)}


# ── every axiom ──────────────────────────────────────────────────────────────
def test_each_axiom_derives_and_explains(client):
    setup(client)
    wheel, car, fleet = node("Part", "Wheel"), node("Part", "Car"), node("Part", "Fleet")
    ann, bob, acme, m1 = node("Person", "Ann"), node("Person", "Bob"), node("Org", "Acme"), node("Membership", "M1")
    edge(wheel, "partOf", car)
    edge(car, "partOf", fleet, conf=0.6)
    edge(ann, "knows", bob)
    edge(ann, "headOf", acme)
    edge(bob, "hasMembership", m1)
    edge(m1, "inOrg", acme)

    res = run(client)
    assert res["capped"] is None and res["write_errors"] == 0 and res["added"] == res["derived_total"] == 7
    assert facts(client) == {
        "Wheel partOf Fleet",                                     # transitive
        "Car hasPart Wheel", "Fleet hasPart Car", "Fleet hasPart Wheel",   # inverse (also of a derived fact)
        "Bob knows Ann",                                          # symmetric
        "Ann memberOf Acme",                                      # sub-relation
        "Bob memberOf Acme",                                      # property chain
    }
    assert res["by_rule"]["inverse:partOf:hasPart"] == 3 and res["sample"][0]["explanation"]["because"]

    # the edge in the graph: marked as derived, lowest supporting confidence, never the asserted provenance
    e = edges()[edge_id(WS, wheel, "partOf", fleet)]
    assert is_derived(e) and e.confidence == 0.6 and e.sources[0].approved_by == "reasoner:transitive:partOf"
    assert e.sources[0].candidate_id.startswith("derived:") and "Wheel partOf Car" in e.sources[0].evidence
    assert not is_derived(edges()[edge_id(WS, wheel, "partOf", car)])

    # explanations: the rule in plain language plus the supporting facts by name
    [d] = derived(client, rule="transitive:partOf")
    assert d["explanation"]["rule_text"] == "if A partOf B and B partOf C then A partOf C"
    assert d["explanation"]["because"] == ["Wheel partOf Car", "Car partOf Fleet"]
    assert d["explanation"]["text"].startswith("Wheel partOf Fleet because Wheel partOf Car and Car partOf Fleet")
    assert [x["edge_id"] for x in d["support"]] == [edge_id(WS, wheel, "partOf", car), edge_id(WS, car, "partOf", fleet)]
    assert d["status"] == "active" and d["derived_at"]
    [c] = derived(client, rule="chain:memberOf:hasMembership.inOrg")
    assert c["explanation"]["because"] == ["Bob hasMembership M1", "M1 inOrg Acme"]
    # a fact derived from a derived fact says so in its support
    [h] = [x for x in derived(client, rule="inverse:partOf:hasPart") if x["target_name"] == "Wheel"
           and x["source_name"] == "Fleet"]
    assert h["support"][0]["derived"] is True
    assert derived(client, limit=2) and client.get(f"{BASE}/reasoning/derived", params={"limit": 2}).json()["truncated"]

    with session_scope() as s:
        ev = s.query(AuditEvent).filter_by(workspace_id=WS, action="reasoning.run").one()
        assert ev.details["added"] == 7
    st = client.get(f"{BASE}/reasoning/status").json()
    assert st["derived"] == {"active": 7, "retracted": 0} and st["last_run"]["added"] == 7 and st["enabled"] is False


def test_rules_in_plain_language(client):
    setup(client)
    body = client.get(f"{BASE}/reasoning/rules").json()
    text = {r["id"]: r["text"] for r in body["rules"]}
    assert text == {
        "transitive:partOf": "if A partOf B and B partOf C then A partOf C",
        "inverse:partOf:hasPart": "if A partOf B then B hasPart A",
        "inverse:hasPart:partOf": "if A hasPart B then B partOf A",
        "symmetric:knows": "if A knows B then B knows A",
        "chain:memberOf:hasMembership.inOrg": "if A hasMembership B and B inOrg C then A memberOf C",
        "sub:headOf:memberOf": "if A headOf B then A memberOf B",
    }
    assert body["enabled"] is False and body["ontology_version"] == 1 and body["findings"] == []
    assert body["rules"][0]["kind"] == "transitive" and body["rules"][0]["body"] == ["partOf", "partOf"]


def test_fixpoint_and_rerun_is_stable(client):
    setup(client)
    ids = [node("Part", f"P{i}") for i in range(6)]
    for a, b in zip(ids, ids[1:], strict=False):
        edge(a, "partOf", b)
    res = run(client)
    # closure of a 6-chain: 15 pairs, 5 asserted -> 10 derived, plus the inverse of all 15
    assert res["derived_total"] == 25 and res["rounds"] >= 3 and res["capped"] is None
    assert len(derived(client, rule="transitive:partOf", limit=1000)) == 10
    before = set(edges())
    again = run(client)
    assert again["added"] == 0 and again["retracted"] == 0 and again["unchanged"] == 25 and set(edges()) == before


def test_caps_are_reported_and_do_not_retract_blindly(client, monkeypatch):
    setup(client)
    ids = [node("Part", f"P{i}") for i in range(6)]
    for a, b in zip(ids, ids[1:], strict=False):
        edge(a, "partOf", b)
    monkeypatch.setenv("GB_REASONING_MAX_DERIVED", "4")
    res = run(client)
    assert res["capped"] == "max_derived" and res["derived_total"] == 4 and "GB_REASONING_MAX_DERIVED" in res["warning"]
    assert client.get(f"{BASE}/reasoning/status").json()["last_run"]["capped"] == "max_derived"
    monkeypatch.delenv("GB_REASONING_MAX_DERIVED")
    full = run(client)
    assert full["capped"] is None and full["derived_total"] == 25 and full["added"] == 21

    # a capped re-run keeps facts it simply did not reach, but still retracts what is provably stale
    get_graph_store().delete_edge(WS, edge_id(WS, ids[4], "partOf", ids[5]))
    monkeypatch.setenv("GB_REASONING_MAX_ROUNDS", "1")
    capped = run(client)
    assert capped["capped"] == "max_rounds" and "GB_REASONING_MAX_ROUNDS" in capped["warning"]
    left = facts(client, limit=1000)
    assert not any(f.endswith("partOf P5") or f.startswith("P5 hasPart") for f in left)   # rested on the deleted edge
    assert "P0 partOf P4" in left                                 # not reached in one round, but still supported
    monkeypatch.setenv("GB_REASONING_MAX_ROUNDS", "not-a-number")
    assert get_reasoning_settings().max_rounds == 50


def test_rerun_retracts_stale_and_keeps_asserted(client):
    setup(client)
    a, b, c = node("Part", "A"), node("Part", "B"), node("Part", "C")
    edge(a, "partOf", b)
    bc = edge(b, "partOf", c)
    run(client)
    ac = edge_id(WS, a, "partOf", c)
    assert ac in edges()
    get_graph_store().delete_edge(WS, bc)                          # the supporting fact is withdrawn
    res = run(client)
    assert res["retracted"] == 3 and res["retract_sample"][0]["reason"] == "its supporting facts no longer hold"
    assert ac not in edges() and edge_id(WS, a, "partOf", b) in edges()
    assert facts(client) == {"B hasPart A"}
    old = derived(client, status="retracted")
    assert {d["retract_reason"] for d in old} == {"its supporting facts no longer hold"} and len(old) == 3
    # the support comes back: the same row is active again
    edge(b, "partOf", c)
    assert run(client)["added"] == 3 and len(derived(client, status="")) == 4


def test_asserted_facts_take_precedence(client):
    setup(client)
    a, b, c = node("Part", "A"), node("Part", "B"), node("Part", "C")
    edge(a, "partOf", b)
    edge(b, "partOf", c)
    ac = edge(a, "partOf", c, cand="human")                        # already asserted: must not be re-derived
    res = run(client)
    assert ac not in {d["edge_id"] for d in derived(client)} and res["derived_total"] == 3   # the three inverses
    assert [s.candidate_id for s in edges()[ac].sources] == ["human"]

    # a derived fact that is later asserted stops being a derived fact, and its edge is left alone
    ba = edge_id(WS, b, "hasPart", a)
    assert is_derived(edges()[ba])
    edge(b, "hasPart", a, cand="human2")
    res = run(client)
    assert res["retracted"] == 1 and res["retract_sample"][0]["reason"] == "now an asserted fact"
    assert ba in edges() and not is_derived(edges()[ba])
    assert ba not in {d["edge_id"] for d in derived(client)}
    # retracting everything never deletes an asserted edge
    out = client.delete(f"{BASE}/reasoning/derived").json()
    assert out == {"retracted": 2, "edges_deleted": 2}
    assert set(edges()) == {ac, ba, edge_id(WS, a, "partOf", b), edge_id(WS, b, "partOf", c)}
    assert derived(client) == []


def test_derived_fact_contradicting_an_asserted_one_is_blocked_then_retracted(client):
    o = onto()
    o.relations += [RelationDef(name="capitalOf", domain="Thing", range="Thing", inverse_of="hasCapital"),
                    RelationDef(name="hasCapital", domain="Thing", range="Thing", functional=True),
                    RelationDef(name="seatOf", domain="Thing", range="Thing", sub_relation_of="hasBadgeLike"),
                    RelationDef(name="hasBadgeLike", domain="Thing", range="Thing", inverse_functional=True),
                    RelationDef(name="employs", domain="Org", range="Person", sub_relation_of="knowsOf"),
                    RelationDef(name="knowsOf", domain="Person", range="Person")]
    setup(client, Ontology(classes=o.classes, relations=o.relations))
    paris, lyon, france = node("Thing", "Paris"), node("Thing", "Lyon"), node("Thing", "France")
    edge(lyon, "capitalOf", france)
    res = run(client)
    assert "France hasCapital Lyon" in facts(client)
    edge(france, "hasCapital", paris)                              # the asserted fact arrives later
    res = run(client)
    assert res["blocked"] == 1 and "functional" in res["blocked_sample"][0]["reason"]
    assert res["retract_sample"][0]["reason"].startswith("contradicts an asserted fact")
    assert "France hasCapital Lyon" not in facts(client)
    assert edge_id(WS, france, "hasCapital", lyon) not in edges()

    # asymmetric: partOf is the inverse of hasPart, but B partOf A is asserted
    a, b = node("Part", "A"), node("Part", "B")
    edge(b, "partOf", a)
    edge(b, "hasPart", a)
    # inverse-functional and disjoint domain
    x, y = node("Thing", "X"), node("Thing", "Y")
    edge(x, "hasBadgeLike", paris)
    edge(y, "seatOf", paris)
    acme, ann = node("Org", "Acme"), node("Person", "Ann")
    edge(acme, "employs", ann)
    res = run(client)
    reasons = " | ".join(b["reason"] for b in res["blocked_sample"])
    assert "asymmetric" in reasons and "inverse-functional" in reasons and "disjoint with the domain Person" in reasons
    assert edge_id(WS, a, "partOf", b) not in edges() and edge_id(WS, y, "hasBadgeLike", paris) not in edges()


def test_dry_run_writes_nothing(client):
    setup(client)
    a, b, c = node("Part", "A"), node("Part", "B"), node("Part", "C")
    edge(a, "partOf", b)
    edge(b, "partOf", c)
    before = set(edges())
    r = client.post(f"{BASE}/reasoning/run", json={"dry_run": True})      # allowed although reasoning is off
    assert r.status_code == 202 and r.json()["dry_run"] is True
    jobs.drain()
    res = client.get(f"{BASE}/jobs/{r.json()['job_id']}").json()["result"]
    assert res["dry_run"] is True and res["added"] == 4 and len(res["sample"]) == 4
    assert {x["explanation"]["rule"] for x in res["sample"]} == {"transitive:partOf", "inverse:partOf:hasPart"}
    assert set(edges()) == before and derived(client) == []
    with session_scope() as s:
        assert s.query(ReasoningDerived).count() == 0
        assert s.query(AuditEvent).filter_by(action="reasoning.run").count() == 0
    assert client.get(f"{BASE}/reasoning/status").json()["last_run"] is None


def test_off_by_default_and_setting(client, monkeypatch):
    setup(client)
    r = client.post(f"{BASE}/reasoning/run", json={})
    assert r.status_code == 409 and "GB_REASONING=off" in r.json()["detail"]
    assert client.post(f"{BASE}/reasoning/run").status_code == 409
    with session_scope() as s:
        assert svc.run_if_enabled(s, WS, "t") is None
    monkeypatch.setenv("GB_REASONING", "on")
    assert client.post(f"{BASE}/reasoning/run", json={}).status_code == 202
    with session_scope() as s:
        assert svc.run_if_enabled(s, WS, "t")
    assert jobs.drain() == 2 and client.get(f"{BASE}/reasoning/rules").json()["enabled"] is True
    assert client.post("/api/workspaces/nope/reasoning/run", json={}).status_code == 404


def test_stray_and_missing_edges_are_repaired(client):
    setup(client)
    a, b, c = node("Part", "A"), node("Part", "B"), node("Part", "C")
    edge(a, "partOf", b)
    edge(b, "partOf", c)
    run(client)
    ac = edge_id(WS, a, "partOf", c)
    get_graph_store().delete_edge(WS, ac)                          # e.g. the graph was rebuilt
    stray = edge_id(WS, c, "partOf", a)                            # a derived edge with no record and no support
    get_graph_store().upsert_edge(WS, GraphEdge(id=stray, source=c, target=a, relation="partOf", sources=[
        Source(candidate_id="derived:old", approved_by="reasoner:transitive:partOf")]))
    res = run(client)
    assert res["added"] == 1 and res["retracted"] == 1 and ac in edges() and stray not in edges()
    # DELETE also removes derived edges that have no record
    get_graph_store().upsert_edge(WS, GraphEdge(id=stray, source=c, target=a, relation="partOf", sources=[
        Source(candidate_id="derived:old", approved_by="reasoner:transitive:partOf")]))
    assert client.delete(f"{BASE}/reasoning/derived").json() == {"retracted": 4, "edges_deleted": 5}
    assert all(not is_derived(e) for e in edges().values())
    with session_scope() as s:
        assert not svc.retract_edge(s, get_graph_store(), WS, ac, "x")   # no longer active


def test_write_error_when_endpoint_vanishes(client, monkeypatch):
    setup(client)
    a, b, c = node("Part", "A"), node("Part", "B"), node("Part", "C")
    edge(a, "partOf", b)
    edge(b, "partOf", c)
    store = get_graph_store()
    real = store.upsert_edge

    def flaky(ws, e):
        if e.relation == "hasPart":
            raise KeyError("edge endpoints must exist")
        return real(ws, e)

    monkeypatch.setattr(store, "upsert_edge", flaky)
    res = run(client)
    assert res["write_errors"] == 3 and res["added"] == 1 and facts(client) == {"A partOf C"}


# ── engine ───────────────────────────────────────────────────────────────────
def test_engine_units():
    o = onto()
    rules = compile_rules(o)
    assert Rule("x", "inverse", ("r",), "q", swap=True).text == "if A r B then B q A"
    assert Rule("x", "chain", ("r", "s", "t"), "q").as_dict()["text"] == "if A r B and B s C and C t D then A q D"
    # a cycle closes without self-loops; duplicates in the input are harmless
    res = forward_chain([("a", "partOf", "b"), ("b", "partOf", "a"), ("a", "partOf", "b")],
                        [r for r in rules if r.kind == "transitive"])
    assert res.derived == {} and res.self_loops_skipped == 2 and res.capped is None
    # a blocked fact is not used for further derivation
    res = forward_chain([("a", "partOf", "b"), ("b", "partOf", "c"), ("c", "partOf", "d")],
                        [r for r in rules if r.kind == "transitive"],
                        blocker=lambda f: "no" if f == ("a", "partOf", "c") else None)
    assert set(res.derived) == {("b", "partOf", "d"), ("a", "partOf", "d")} and res.blocked[("a", "partOf", "c")].reason == "no"
    # three-step chain, joined from every position
    three = [Rule("c3", "chain", ("r", "s", "t"), "q")]
    for order in ([0, 1, 2], [2, 1, 0], [1, 0, 2]):
        base = [("a", "r", "b"), ("b", "s", "c"), ("c", "t", "d")]
        res = forward_chain([base[i] for i in order], three)
        assert set(res.derived) == {("a", "q", "d")} and res.derived[("a", "q", "d")].support == tuple(base)
    assert forward_chain([("a", "r", "b")], three, max_rounds=0).capped == "max_rounds"
    # an axiom that names a relation the ontology lacks compiles to nothing
    loose = Ontology.model_construct(classes=[], relations=[
        RelationDef(name="r", domain="A", range="A", inverse_of="gone", sub_relation_of="gone", chain=[["r", "gone"]]),
        RelationDef(name="self", domain="A", range="A", inverse_of="self")])
    assert [r.id for r in compile_rules(loose)] == ["symmetric:self"]


def test_ontology_self_consistency_errors():
    A, B = ClassDef(name="A"), ClassDef(name="B", parent="A")

    def bad(classes, relations, match):
        with pytest.raises(ValueError, match=match):
            Ontology(classes=classes, relations=relations)

    r = dict(domain="A", range="A")
    bad([A], [RelationDef(name="r", symmetric=True, asymmetric=True, **r)], "both symmetric and asymmetric")
    bad([A], [RelationDef(name="r", sub_relation_of="nope", **r)], "sub-relation of unknown relation 'nope'")
    bad([A], [RelationDef(name="r", inverse_of="nope", **r)], "unknown inverse 'nope'")
    bad([A], [RelationDef(name="r", chain=[["r", "nope"]], **r)], "chain over unknown relation 'nope'")
    bad([A], [RelationDef(name="r", chain=[["r"]], **r)], "a chain needs 2 to 4 relations")
    bad([A], [RelationDef(name="r", sub_relation_of="s", **r), RelationDef(name="s", sub_relation_of="t", **r),
              RelationDef(name="t", sub_relation_of="r", **r)], "sub-relation cycle")
    bad([A], [RelationDef(name="r", sub_relation_of="r", **r)], "sub-relation cycle")
    bad([ClassDef(name="A", disjoint_with=["Zed"])], [], "disjoint with unknown class 'Zed'")
    bad([A, ClassDef(name="B", parent="A", disjoint_with=["A"])], [], "cannot be disjoint with its ancestor 'A'")
    bad([ClassDef(name="A", disjoint_with=["B"]), B], [], "cannot be disjoint with its subclass 'B'")
    bad([ClassDef(name="A", disjoint_with=["A"])], [], "cannot be disjoint with itself")

    # warnings load, and are reported
    C = ClassDef(name="C")
    o = Ontology(classes=[A, B, C], relations=[
        RelationDef(name="owns", domain="A", range="C", inverse_of="ownedBy"),
        RelationDef(name="ownedBy", domain="A", range="C"),                       # not mirrored
        RelationDef(name="near", domain="A", range="C", symmetric=True),          # unrelated ends
        RelationDef(name="within", domain="C", range="A", transitive=True),
        RelationDef(name="likes", domain="C", range="C", sub_relation_of="owns"),  # does not fit the parent
        RelationDef(name="fine", domain="B", range="A", transitive=True, inverse_of="fineInv"),
        RelationDef(name="fineInv", domain="A", range="B")])
    codes = sorted((f.code, f.term) for f in o.consistency())
    assert codes == [("inverse_mismatch", "owns"), ("sub_relation_mismatch", "likes"),
                     ("symmetric_domain_range", "near"), ("transitive_domain_range", "within")]
    assert all(f.severity == "warning" for f in o.consistency())
    # old ontology JSON (no axiom fields) still loads, and the new fields default to off
    old = Ontology.model_validate({"classes": [{"name": "A"}], "relations": [{"name": "r", "domain": "A", "range": "A"}]})
    assert old.rel("r").transitive is False and old.rel("r").chain == [] and old.cls("A").disjoint_with == []


def test_api_rejects_inconsistent_ontology(client):
    setup(client)
    o = onto().model_dump()
    o["relations"][2]["asymmetric"] = True                         # knows: symmetric + asymmetric
    r = client.put(f"{BASE}/ontology", json={"ontology": o, "note": "bad"})
    assert r.status_code == 422 and "both symmetric and asymmetric" in r.text
