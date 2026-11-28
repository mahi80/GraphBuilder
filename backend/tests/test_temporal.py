"""Bitemporal fact versions: recording through review, corrections, retractions, as-of queries on two timelines,
changes between dates, neighbourhood as of a date, backfill, bulk cost, permissions."""

import datetime as dt

import pytest
from sqlalchemy import event, select

from graphbuilder import jobs
from graphbuilder.auth import Principal, issue_session
from graphbuilder.db import AuditEvent, Candidate, EntityIndex, ExternalChunk, get_engine, session_scope
from graphbuilder.graph import get_graph_store
from graphbuilder.graph.base import edge_id, node_id
from graphbuilder.ontology import service as onto_svc
from graphbuilder.pipeline.review import approve_batch, rebuild_graph
from graphbuilder.temporal import service as svc
from graphbuilder.temporal.models import FactVersion, LedgerEntry

WS = "tw"
API = f"/api/workspaces/{WS}"


def utc_iso(d: dt.datetime) -> str:
    return svc.iso(d) or ""


def at(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text).replace(tzinfo=dt.UTC)


@pytest.fixture
def ws(client):
    assert client.post("/api/workspaces", json={"id": WS, "name": "Temporal", "seed": "bfsi"}).status_code == 201
    return client


@pytest.fixture
def clock(monkeypatch):
    state = {"now": at("2024-06-01T00:00:00")}
    monkeypatch.setattr(svc, "now", lambda: state["now"])
    return state


def ent(cls, name, props=None, status="pending", **extra) -> Candidate:
    return Candidate(workspace_id=WS, kind="entity", status=status, entity_id=node_id(WS, cls, name.lower()),
                     payload={"class_name": cls, "name": name, "properties": props or {}, "aliases": [], **extra},
                     confidence=0.9, evidence=f"{cls}: {name}", evidence_verified=True, errors=[])


def rel(a: Candidate, relation: str, b: Candidate, status="pending", **extra) -> Candidate:
    def end(c):
        return {"entity_id": c.entity_id, "class_name": c.payload["class_name"], "name": c.payload["name"]}
    return Candidate(workspace_id=WS, kind="relation", status=status,
                     entity_id=edge_id(WS, a.entity_id, relation, b.entity_id),
                     payload={"source": end(a), "relation": relation, "target": end(b), "view": "entity", **extra},
                     confidence=0.9, evidence="e", evidence_verified=True, errors=[])


def add(*cands: Candidate) -> list[str]:
    with session_scope() as s:
        s.add_all(cands)
        s.flush()
        return [c.id for c in cands]


def approve(client, *cands: Candidate) -> None:
    for cid in add(*cands):
        r = client.post(f"{API}/candidates/{cid}/approve")
        assert r.status_code == 200, r.text


def history(client, element_id):
    r = client.get(f"{API}/temporal/history/{element_id}")
    assert r.status_code == 200, r.text
    return r.json()["versions"]


def bank_and_regulator(client):
    bank = ent("FinancialInstitution", "Acme Bank", {"headquarters": "Mumbai"}, valid_from="2020-01-01")
    rbi = ent("Regulator", "Reserve Bank")
    link = rel(bank, "regulatedBy", rbi, effective_date="2021-03-01", valid_to="2030-01-01")
    approve(client, bank, rbi, link)
    return bank, rbi, link


# ── recording ────────────────────────────────────────────────────────────────
def test_approval_writes_a_version_with_stated_or_recorded_time(ws, clock):
    bank, rbi, link = bank_and_regulator(ws)
    (v,) = history(ws, bank.entity_id)
    assert v["reason"] == "asserted" and v["current"] and v["kind"] == "entity" and v["actor"] == "dev-user"
    assert v["valid_from"] == "2020-01-01T00:00:00+00:00" and v["valid_to"] is None      # stated in the payload
    assert v["recorded_at"] == "2024-06-01T00:00:00+00:00" and v["retired_at"] is None
    assert v["payload"] == {"class_name": "FinancialInstitution", "name": "Acme Bank", "aliases": [],
                            "properties": {"headquarters": "Mumbai"}}
    assert v["candidate_id"] and v["class_name"] == "FinancialInstitution" and v["name"] == "Acme Bank"
    (r,) = history(ws, rbi.entity_id)
    assert r["valid_from"] == r["recorded_at"]                                         # nothing stated: recorded time
    (e,) = history(ws, link.entity_id)
    assert e["kind"] == "relation" and e["class_name"] == "regulatedBy"
    assert e["valid_from"].startswith("2021-03-01") and e["valid_to"].startswith("2030-01-01")
    assert e["payload"]["source"] == {"id": bank.entity_id, "name": "Acme Bank", "class_name": "FinancialInstitution"}
    assert e["name"] == "Acme Bank regulatedBy Reserve Bank"
    assert ws.get(f"{API}/temporal/history/n_missing").status_code == 404
    with session_scope() as s:                                                         # helper for other modules
        assert svc.edge_periods(s, WS, [link.entity_id, "e_none"]) == {
            link.entity_id: [(at("2021-03-01T00:00:00"), at("2030-01-01T00:00:00"))]}
        assert svc.edge_periods(s, WS, [rbi.entity_id])[rbi.entity_id][0][1] is None
        approve_twice = rel(bank, "regulatedBy", rbi, properties={"basis": "license"})   # relation seen again
        s.add(approve_twice)
        s.flush()
        (v2,) = svc.record_approvals(s, WS, [approve_twice], "t")
        assert v2.reason == "corrected" and v2.payload["properties"] == {"basis": "license"}
        assert v2.payload["relation"] == "regulatedBy" and utc_iso(v2.valid_to).startswith("2030-01-01")


def test_reapproval_with_new_content_is_a_correction_and_same_content_is_not(ws, clock):
    first = ent("FinancialInstitution", "Acme Bank", {"headquarters": "Mumbai"})
    approve(ws, first)
    clock["now"] = at("2024-07-01T00:00:00")
    approve(ws, ent("FinancialInstitution", "Acme Bank", {"headquarters": "Mumbai"}))    # same again: no version
    assert len(history(ws, first.entity_id)) == 1
    more = ent("FinancialInstitution", "Acme Bank", {"headquarters": "Pune"}, valid_to="2031-01-01")
    more.payload = {**more.payload, "aliases": ["Acme"]}
    approve(ws, more)
    old, new = history(ws, first.entity_id)
    assert old["retired_at"] == new["recorded_at"] == "2024-07-01T00:00:00+00:00"
    assert old["superseded_by_id"] == new["id"] and new["supersedes_id"] == old["id"]
    assert not old["current"] and new["current"] and new["reason"] == "corrected" and not new["manual"]
    assert old["payload"]["properties"] == {"headquarters": "Mumbai"}                  # never overwritten
    assert new["payload"]["properties"] == {"headquarters": "Pune"} and new["payload"]["aliases"] == ["Acme"]
    assert new["valid_from"] == old["valid_from"] and new["valid_to"].startswith("2031-01-01")
    assert get_graph_store().get_node(WS, first.entity_id).properties["headquarters"] == "Pune"   # graph agrees


def test_explicit_correction_updates_graph_index_and_keeps_history(ws, clock):
    bank, rbi, link = bank_and_regulator(ws)
    store = get_graph_store()
    clock["now"] = at("2024-08-01T00:00:00")
    r = ws.post(f"{API}/temporal/correct", json={"element_id": bank.entity_id, "reason_note": "moved",
                                                 "payload": {"properties": {"headquarters": "Pune"}}})
    assert r.status_code == 200, r.text
    v = r.json()
    assert v["reason"] == "corrected" and v["manual"] and v["note"] == "moved" and v["supersedes_id"]
    assert store.get_node(WS, bank.entity_id).properties == {"headquarters": "Pune"}
    # rename + drop a property + new valid period: the node is re-created and keeps its relation and provenance
    r = ws.post(f"{API}/temporal/correct", json={
        "element_id": bank.entity_id, "valid_from": "2019-06-01", "valid_to": "2029-01-01",
        "payload": {"name": "Acme Bank Ltd", "aliases": ["Acme"], "properties": {"headquarters": None}}})
    assert r.status_code == 200, r.text
    node = store.get_node(WS, bank.entity_id)
    assert node.name == "Acme Bank Ltd" and node.properties == {} and node.aliases == ["Acme"]
    assert node.sources and node.sources[0].candidate_id
    assert [e.id for e in store.neighborhood(WS, [bank.entity_id]).edges] == [link.entity_id]
    with session_scope() as s:
        row = s.get(EntityIndex, bank.entity_id)
        assert row.name == "Acme Bank Ltd" and row.norm and "Acme" in row.search_text
        assert s.scalars(select(AuditEvent).where(AuditEvent.action == "temporal.correct")).all()
    versions = history(ws, bank.entity_id)
    assert [x["reason"] for x in versions] == ["asserted", "corrected", "corrected"]
    assert [x["current"] for x in versions] == [False, False, True]
    assert versions[2]["valid_from"].startswith("2019-06-01") and versions[2]["valid_to"].startswith("2029-01-01")
    for a, b in zip(versions, versions[1:], strict=False):
        assert a["superseded_by_id"] == b["id"] and b["supersedes_id"] == a["id"] and a["retired_at"] == b["recorded_at"]
    # only the valid period: open it again with an explicit null; the payload (and so the graph) is untouched
    r = ws.post(f"{API}/temporal/correct", json={"element_id": bank.entity_id, "valid_to": None})
    assert r.status_code == 200 and r.json()["valid_to"] is None and r.json()["payload"]["name"] == "Acme Bank Ltd"
    # relations: valid time and properties only
    r = ws.post(f"{API}/temporal/correct", json={"element_id": link.entity_id, "valid_to": "2026-01-01",
                                                 "payload": {"properties": {"basis": "license"}}})
    assert r.status_code == 200 and r.json()["payload"]["properties"] == {"basis": "license"}
    assert r.json()["valid_to"].startswith("2026-01-01")


def test_correction_errors(ws, clock):
    bank, _, link = bank_and_regulator(ws)

    def post(**body):
        return ws.post(f"{API}/temporal/correct", json=body)

    assert post(element_id="n_nope", payload={"name": "x"}).status_code == 404
    r = post(element_id=bank.entity_id, payload={})
    assert r.status_code == 409 and "nothing to correct" in r.json()["detail"]
    r = post(element_id=bank.entity_id, payload={"colour": "red"})
    assert r.status_code == 422 and "colour" in r.json()["detail"]
    r = post(element_id=link.entity_id, payload={"relation": "offers"})
    assert r.status_code == 422 and "retract it" in r.json()["detail"]
    assert post(element_id=bank.entity_id, payload={"class_name": "NoSuchClass"}).status_code == 422
    assert post(element_id=bank.entity_id, payload={"name": "  "}).status_code == 422
    assert post(element_id=bank.entity_id, payload={"properties": ["x"]}).status_code == 422
    assert post(element_id=bank.entity_id, payload={"aliases": "x"}).status_code == 422
    r = post(element_id=bank.entity_id, valid_from="2025-01-01", valid_to="2024-01-01")
    assert r.status_code == 422 and "valid_to must be after" in r.json()["detail"]
    r = post(element_id=bank.entity_id, valid_from="next tuesday")
    assert r.status_code == 422 and "valid_from is not a date" in r.json()["detail"]
    assert len(history(ws, bank.entity_id)) == 1                                       # nothing was written


# ── the two timelines ────────────────────────────────────────────────────────
def test_as_of_on_both_timelines(ws, clock):
    bank, rbi, link = bank_and_regulator(ws)             # learned 2024-06-01; bank valid since 2020-01-01

    def names(**params):
        r = ws.get(f"{API}/temporal/as-of", params=params)
        assert r.status_code == 200, r.text
        return {f["name"]: f for f in r.json()["facts"]}

    # valid in the past but learned later: invisible to an earlier known_at
    assert names(valid_at="2021-01-01", known_at="2024-01-01") == {}
    assert set(names(valid_at="2021-01-01", known_at="2024-06-02")) == {"Acme Bank"}   # regulator valid from 2024-06
    assert names(valid_at="2019-01-01", known_at="2024-06-02") == {}                   # not yet true in the world
    assert set(names(valid_at="2022-01-01", known_at="2024-06-02")) == {"Acme Bank", "Acme Bank regulatedBy Reserve Bank"}
    assert "Acme Bank regulatedBy Reserve Bank" not in names(valid_at="2030-06-01")    # valid_to passed

    clock["now"] = at("2024-09-01T00:00:00")
    ws.post(f"{API}/temporal/correct", json={"element_id": bank.entity_id,
                                             "payload": {"properties": {"headquarters": "Pune"}}})
    then = names(valid_at="2022-01-01", known_at="2024-07-01")["Acme Bank"]
    today = names(valid_at="2022-01-01")["Acme Bank"]
    assert then["payload"]["properties"]["headquarters"] == "Mumbai" and not then["current"]
    assert today["payload"]["properties"]["headquarters"] == "Pune" and today["current"]

    # filters and paging
    assert set(names(class_name="Regulator")) == {"Reserve Bank"}
    assert set(names(kind="relation")) == {"Acme Bank regulatedBy Reserve Bank"}
    assert set(names(q="acme ba")) == {"Acme Bank", "Acme Bank regulatedBy Reserve Bank"}
    assert names(q="100%") == {} and names(product="CAD") == {} and names(version="9") == {}
    body = ws.get(f"{API}/temporal/as-of", params={"limit": 1, "offset": 1}).json()
    assert body["total"] == 3 and len(body["facts"]) == 1 and body["valid_at"] == body["known_at"]
    assert ws.get(f"{API}/temporal/as-of", params={"valid_at": "soon"}).status_code == 422


def test_changes_between_dates(ws, clock):
    bank, rbi, link = bank_and_regulator(ws)                                           # 2024-06-01
    clock["now"] = at("2024-07-10T00:00:00")
    ws.post(f"{API}/temporal/correct", json={"element_id": bank.entity_id, "valid_from": "2020-02-01",
                                             "payload": {"properties": {"headquarters": "Pune"}}})
    clock["now"] = at("2024-08-10T00:00:00")
    assert ws.post(f"{API}/temporal/retract", json={"element_id": link.entity_id}).status_code == 200

    def get(**params):
        r = ws.get(f"{API}/temporal/changes", params=params)
        assert r.status_code == 200, r.text
        return r.json()

    june = get(since="2024-06-01", until="2024-07-01")
    assert june["counts"] == {"added": 3, "corrected": 0, "retracted": 0} and june["by"] == "recorded"
    july = get(since="2024-07-01", until="2024-08-01")
    assert july["counts"] == {"added": 0, "corrected": 1, "retracted": 0}
    (c,) = july["corrected"]
    assert c["element_id"] == bank.entity_id and c["previous"]["payload"]["properties"] == {"headquarters": "Mumbai"}
    assert c["changed"] == ["properties.headquarters", "valid_from"]
    assert get(since="2024-08-01")["counts"]["retracted"] == 0                         # until defaults to now, exclusive
    aug = get(since="2024-08-01", until="2024-09-01")
    assert aug["counts"] == {"added": 0, "corrected": 0, "retracted": 1}
    assert aug["retracted"][0]["element_id"] == link.entity_id and aug["retracted"][0]["previous"]["id"]
    whole = get(since="2024-01-01", until="2025-01-01", limit=1)
    assert whole["counts"] == {"added": 3, "corrected": 1, "retracted": 1} and whole["truncated"]
    assert len(whole["added"]) == 1

    # by valid time: what started / stopped holding in the world, as believed now
    clock["now"] = at("2024-09-01T00:00:00")
    ws.post(f"{API}/temporal/correct", json={"element_id": rbi.entity_id, "valid_to": "2024-12-31"})
    world = get(since="2020-01-01", until="2021-01-01", by="valid")
    assert world["counts"] == {"added": 0, "corrected": 1, "retracted": 0}             # bank, valid from 2020-02
    assert world["corrected"][0]["element_id"] == bank.entity_id
    ends = get(since="2024-12-01", until="2025-01-01", by="valid")
    assert ends["counts"]["retracted"] == 1 and ends["retracted"][0]["element_id"] == rbi.entity_id
    assert get(since="2024-06-01", until="2024-06-02", by="valid")["counts"]["corrected"] == 1   # regulator restated

    assert ws.get(f"{API}/temporal/changes").status_code == 422                        # since is required
    assert ws.get(f"{API}/temporal/changes", params={"since": " "}).status_code == 422
    assert ws.get(f"{API}/temporal/changes", params={"since": "2024-02-01", "until": "2024-01-01"}).status_code == 422
    assert ws.get(f"{API}/temporal/changes", params={"since": "2024-01-01", "by": "x"}).status_code == 422
    with session_scope() as s, pytest.raises(svc.TemporalError):
        svc.changes(s, WS, at("2024-01-01"), at("2024-02-01"), by="other")


def test_retract_removes_from_graph_and_is_not_rebuilt(ws, clock):
    bank, rbi, link = bank_and_regulator(ws)
    store = get_graph_store()
    assert store.get_node(WS, bank.entity_id) and store.neighborhood(WS, [bank.entity_id]).edges
    clock["now"] = at("2024-07-01T00:00:00")
    r = ws.post(f"{API}/temporal/retract", json={"element_id": bank.entity_id, "reason_note": "wrong bank"})
    assert r.status_code == 200, r.text
    assert set(r.json()["retracted"]) == {bank.entity_id, link.entity_id}              # its relation goes with it
    assert store.get_node(WS, bank.entity_id) is None and store.get_node(WS, rbi.entity_id) is not None
    assert store.neighborhood(WS, [rbi.entity_id]).edges == []
    old, marker = history(ws, bank.entity_id)
    assert old["retired_at"] == marker["recorded_at"] == marker["retired_at"] and old["superseded_by_id"] == marker["id"]
    assert marker["reason"] == "retracted" and marker["note"] == "wrong bank" and not marker["current"]
    assert "endpoint" in history(ws, link.entity_id)[1]["note"]
    facts = ws.get(f"{API}/temporal/as-of").json()["facts"]
    assert [f["name"] for f in facts] == ["Reserve Bank"]
    before = ws.get(f"{API}/temporal/as-of", params={"known_at": "2024-06-15"}).json()
    assert before["total"] == 3                                                        # it was believed back then
    with session_scope() as s:
        assert s.get(EntityIndex, bank.entity_id) is None
        cands = s.scalars(select(Candidate).where(Candidate.entity_id.in_([bank.entity_id, link.entity_id]))).all()
        assert {c.status for c in cands} == {"rejected"} and "retracted by dev-user: wrong bank" in cands[0].review_note
        _, onto = onto_svc.get_active(s, WS)
        rebuild_graph(s, store, onto, WS, clear=True)
    assert store.get_node(WS, bank.entity_id) is None and store.get_node(WS, rbi.entity_id) is not None
    assert ws.post(f"{API}/temporal/retract", json={"element_id": bank.entity_id}).status_code == 404
    # a single relation: only the edge leaves the graph
    other = ent("FinancialInstitution", "Beta Bank")
    edge = rel(other, "regulatedBy", rbi)
    approve(ws, other, edge)
    assert ws.post(f"{API}/temporal/retract", json={"element_id": edge.entity_id}).json()["retracted"] == [edge.entity_id]
    assert store.get_node(WS, other.entity_id) and store.neighborhood(WS, [other.entity_id]).edges == []
    # approved again later: a new first version, the old chain stays
    again = ent("FinancialInstitution", "Acme Bank")
    approve(ws, again)
    assert [v["reason"] for v in history(ws, bank.entity_id)] == ["asserted", "retracted", "asserted"]


def test_rebuild_keeps_manual_corrections(ws, clock):
    bank, rbi, link = bank_and_regulator(ws)
    ws.post(f"{API}/temporal/correct", json={"element_id": bank.entity_id, "payload": {"name": "Acme Bank Ltd"}})
    store = get_graph_store()
    assert ws.post(f"{API}/graph/rebuild", params={"clear": True}).status_code == 202
    jobs.drain()
    assert store.get_node(WS, bank.entity_id).name == "Acme Bank Ltd"
    assert [e.id for e in store.neighborhood(WS, [bank.entity_id]).edges] == [link.entity_id]
    with session_scope() as s:
        assert svc.record_rebuild(s, store, WS) == 1                                   # already in line: no rewrite


def test_rename_refused_for_huge_hubs(ws, clock, monkeypatch):
    bank, _, _ = bank_and_regulator(ws)
    monkeypatch.setattr(svc, "REPLACE_EDGE_LIMIT", 2)
    r = ws.post(f"{API}/temporal/correct", json={"element_id": bank.entity_id, "payload": {"name": "Other"}})
    assert r.status_code == 409 and "too many relations" in r.json()["detail"]


def test_neighborhood_as_of_a_date(ws, clock):
    bank, rbi, link = bank_and_regulator(ws)             # 2024-06-01; link valid 2021-03-01 .. 2030-01-01
    with session_scope() as s:                           # the regulator existed long before we learned of it
        v = svc.current_versions(s, WS, [rbi.entity_id])[rbi.entity_id]
        svc.correct(s, get_graph_store(), onto_svc.get_active(s, WS)[1], WS, rbi.entity_id, "t",
                    valid_from=at("1935-04-01T00:00:00"))
        assert v.retired_at is not None
    clock["now"] = at("2024-07-01T00:00:00")
    card = ent("FinancialProduct", "Gold Card")
    offers = rel(bank, "offers", card)
    approve(ws, card, offers)                            # known from 2024-07-01, valid from then

    def hood(**params):
        r = ws.get(f"{API}/temporal/neighborhood", params={"ids": f"{bank.entity_id}, n_unknown", **params})
        assert r.status_code == 200, r.text
        body = r.json()
        return {n["name"] for n in body["nodes"]}, {e["relation"] for e in body["edges"]}, body

    nodes, edges, body = hood()
    assert nodes == {"Acme Bank", "Reserve Bank", "Gold Card"} and edges == {"regulatedBy", "offers"}
    assert body["result_ids"] == [bank.entity_id] and not body["truncated"]
    assert {e["source"] for e in body["edges"]} == {bank.entity_id} and body["nodes"][0]["version_id"]
    assert hood(valid_at="2022-01-01")[:2] == ({"Acme Bank", "Reserve Bank"}, {"regulatedBy"})   # no card yet
    assert hood(valid_at="2020-06-01")[:2] == ({"Acme Bank"}, set())                   # before the relation held
    assert hood(valid_at="2031-01-01")[:2] == ({"Acme Bank", "Gold Card"}, {"offers"})  # after it ended
    assert hood(known_at="2024-06-15")[:2] == ({"Acme Bank", "Reserve Bank"}, {"regulatedBy"})   # card not known yet
    assert hood(known_at="2024-01-01")[:2] == (set(), set())
    assert hood(depth=0)[:2] == ({"Acme Bank"}, set())
    nodes, edges, body = hood(limit=2)
    assert len(nodes) == 2 and body["truncated"] and len(edges) == 1
    two = ws.get(f"{API}/temporal/neighborhood", params={"ids": card.entity_id, "depth": 2}).json()
    assert {n["name"] for n in two["nodes"]} == {"Acme Bank", "Reserve Bank", "Gold Card"}
    # the live graph is not consulted
    get_graph_store().clear(WS)
    assert hood()[0] == {"Acme Bank", "Reserve Bank", "Gold Card"}


# ── backfill ─────────────────────────────────────────────────────────────────
def test_backfill_is_idempotent(ws, clock):
    reviewed = at("2023-02-03T04:05:06")
    a = ent("FinancialInstitution", "Old Bank", {"headquarters": "Delhi"}, status="approved")
    a2 = ent("FinancialInstitution", "Old Bank", {"headquarters": "Delhi", "website": "x.example"}, status="approved")
    b = ent("Regulator", "Old Regulator", status="approved", as_of="2001")
    r1 = rel(a, "regulatedBy", b, status="approved")
    pend = ent("Regulator", "Pending One")
    for i, c in enumerate((a, a2, b, r1)):
        c.reviewer, c.reviewed_at = "alice", reviewed + dt.timedelta(days=i)
    add(a, a2, b, r1, pend)
    assert ws.get(f"{API}/temporal/as-of").json()["total"] == 0
    r = ws.post(f"{API}/temporal/backfill")
    assert r.status_code == 200 and r.json() == {"scanned": 4, "created": 4, "skipped": 0}
    old, new = history(ws, a.entity_id)                                                # two candidates, one element
    assert old["recorded_at"] == "2023-02-03T04:05:06+00:00" == old["valid_from"] and old["actor"] == "alice"
    assert new["reason"] == "corrected" and new["payload"]["properties"]["website"] == "x.example"
    assert old["note"] == "backfill" and history(ws, b.entity_id)[0]["valid_from"].startswith("2001-01-01")
    assert ws.get(f"{API}/temporal/history/{pend.entity_id}").status_code == 404
    again = ws.post(f"{API}/temporal/backfill").json()
    assert again == {"scanned": 4, "created": 0, "skipped": 4}
    with session_scope() as s:
        assert s.query(FactVersion).count() == 4
        assert [e.action for e in s.scalars(select(LedgerEntry))] == ["config_change"]  # one summary, not per fact
    # facts approved from now on are versioned as they come; a later run leaves them alone too
    approve(ws, ent("Regulator", "New Regulator"))
    job = ws.post(f"{API}/temporal/backfill", params={"background": True}).json()["job_id"]
    assert jobs.drain() == 1
    assert ws.get(f"{API}/jobs/{job}").json()["result"] == {"scanned": 5, "created": 0, "skipped": 5}


# ── bulk ─────────────────────────────────────────────────────────────────────
def test_bulk_approval_cost_does_not_grow_per_fact(ws, clock):
    with session_scope() as s:
        s.add(ExternalChunk(workspace_id=WS, source="idx", external_id="x1", product="CAD Lite", version="2027",
                            content_sha="a", chunk_id="chunk1"))
        s.add_all([ExternalChunk(workspace_id=WS, source="idx", external_id=f"y{v}", product="CAD Lite", version=v,
                                 content_sha="b", chunk_id="chunk2") for v in ("2026", "2027")])
    statements: list[str] = []

    def spy(_conn, _cur, statement, _params, _ctx, _many):
        if "temporal_" in statement:
            statements.append(statement.split()[0])

    with session_scope() as s:
        _, onto = onto_svc.get_active(s, WS)
        ents = [ent("Regulator", f"Regulator {i}") for i in range(400)]
        banks = [ent("FinancialInstitution", f"Bank {i}") for i in range(100)]
        rels = [rel(b, "regulatedBy", ents[i]) for i, b in enumerate(banks)]
        ents[0].chunk_id, ents[1].chunk_id, ents[2].chunk_id = "chunk1", "chunk2", "chunk-unknown"
        ents[3].payload = {**ents[3].payload, "product": "Other", "version": "1"}
        batch = [*ents, *banks, *rels]                                                 # 600 facts
        s.add_all(batch)
        s.flush()
        event.listen(get_engine(), "before_cursor_execute", spy)
        try:
            failed = approve_batch(s, get_graph_store(), onto, WS, batch, "process:metadata")
            s.flush()
        finally:
            event.remove(get_engine(), "before_cursor_execute", spy)
        assert failed == {}
        assert s.query(FactVersion).count() == 600 and s.query(LedgerEntry).count() == 600
        tags = {v.element_id: (v.product, v.version) for v in s.scalars(select(FactVersion).where(
            FactVersion.element_id.in_([e.entity_id for e in ents[:5]])))}
        assert tags[ents[0].entity_id] == ("CAD Lite", "2027")       # the chunk belongs to one product version
        assert tags[ents[1].entity_id] == ("CAD Lite", "")           # shared by two versions: not version-specific
        assert tags[ents[2].entity_id] == ("", "") and tags[ents[3].entity_id] == ("Other", "1")
    selects = [x for x in statements if x == "SELECT"]
    assert len(selects) <= 5, statements                              # 2 version lookups, 1 scope lookup, 1 ledger head
    assert len(statements) <= 12, statements                          # the rest are batched inserts
    assert ws.get(f"{API}/temporal/as-of", params={"product": "CAD Lite", "version": "2027"}).json()["total"] == 1
    assert ws.get(f"{API}/ledger/verify").json() == {
        "ok": True, "checked": 600, "head_seq": 600, "first_broken": None,
        "head_hash": ws.get(f"{API}/ledger", params={"limit": 1}).json()["entries"][0]["hash"]}


def test_duplicates_inside_one_batch_and_derived_facts(ws, clock):
    with session_scope() as s:
        _, onto = onto_svc.get_active(s, WS)
        a = ent("FinancialInstitution", "Twin", {"headquarters": "Delhi"})
        b = ent("FinancialInstitution", "Twin", {"headquarters": "Delhi", "registrationNumber": "R1"})
        d = ent("Regulator", "Inferred", derived=True)
        s.add_all([a, b, d])
        s.flush()
        assert approve_batch(s, get_graph_store(), onto, WS, [a, b, d], "bot") == {}
        assert svc.record_approvals(s, WS, [], "bot") == []
    assert [v["reason"] for v in history(ws, a.entity_id)] == ["asserted", "corrected"]
    assert history(ws, d.entity_id)[0]["reason"] == "derived"
    actions = [e["action"] for e in ws.get(f"{API}/ledger").json()["entries"]]
    assert sorted(actions) == ["approve", "approve", "derive"]


# ── permissions ──────────────────────────────────────────────────────────────
def test_permissions(ws, clock, monkeypatch):
    bank, _, _ = bank_and_regulator(ws)
    from graphbuilder.config import get_settings

    st = get_settings()
    monkeypatch.setattr(st, "auth_mode", "local")

    def hdr(role):
        return {"Authorization": "Bearer " + issue_session(Principal(sub=role, roles=[role]))}

    reads = [f"{API}/temporal/as-of", f"{API}/temporal/history/{bank.entity_id}",
             f"{API}/temporal/changes?since=2024-01-01", f"{API}/temporal/neighborhood?ids={bank.entity_id}",
             f"{API}/ledger"]
    for url in reads:
        assert ws.get(url).status_code == 401
        assert ws.get(url, headers=hdr("viewer")).status_code == 200, url
    body = {"element_id": bank.entity_id, "payload": {"properties": {"headquarters": "Goa"}}}
    assert ws.post(f"{API}/temporal/correct", json=body, headers=hdr("viewer")).status_code == 403
    assert ws.post(f"{API}/temporal/retract", json=body, headers=hdr("viewer")).status_code == 403
    assert ws.post(f"{API}/temporal/backfill", headers=hdr("reviewer")).status_code == 403
    assert ws.get(f"{API}/ledger/verify", headers=hdr("reviewer")).status_code == 403
    assert ws.post(f"{API}/temporal/correct", json=body, headers=hdr("reviewer")).status_code == 200
    assert ws.post(f"{API}/temporal/retract", json=body, headers=hdr("reviewer")).status_code == 200
    assert ws.post(f"{API}/temporal/backfill", headers=hdr("admin")).status_code == 200
    assert ws.get(f"{API}/ledger/verify", headers=hdr("admin")).json()["ok"]
    assert ws.get("/api/workspaces/nope/temporal/as-of", headers=hdr("admin")).status_code == 404
    last = ws.get(f"{API}/ledger", headers=hdr("viewer")).json()["entries"][0]
    assert last["action"] == "retract" and last["actor"] == "reviewer"


def test_time_parsing():
    assert svc.parse_time("2024") == at("2024-01-01T00:00:00")
    assert svc.parse_time("2024-3") == at("2024-03-01T00:00:00")
    assert svc.parse_time("2024-03-05T10:00:00Z") == at("2024-03-05T10:00:00")
    assert svc.parse_time("2024-03-05T12:00:00+02:00") == at("2024-03-05T10:00:00")
    assert svc.parse_time(dt.date(2024, 3, 5)) == at("2024-03-05T00:00:00")
    assert svc.parse_time(dt.datetime(2024, 3, 5)) == at("2024-03-05T00:00:00")
    for bad in ("", None, 5, "tomorrow", "2024-13-45"):
        with pytest.raises(ValueError):
            svc.parse_time(bad)
    assert svc.iso(None) is None
    vf, vt = svc.stated_validity({"properties": {"Effective-Date": "2022-04-21", "expiry_date": "junk"},
                                  "document_date": "2020-01-01"})
    assert vf == at("2022-04-21T00:00:00") and vt is None
    assert svc.stated_validity({"document_date": "2020-01-01", "properties": None})[0] == at("2020-01-01T00:00:00")
    assert svc.stated_validity({"valid_until": "2025-01-01"}) == (None, at("2025-01-01T00:00:00"))
