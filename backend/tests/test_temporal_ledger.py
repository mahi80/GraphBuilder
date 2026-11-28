"""Decision ledger: append-only, hash-chained per workspace; verify finds the first broken row."""

import datetime as dt

import pytest
from sqlalchemy import delete, select, text, update

from graphbuilder.db import Candidate, session_scope
from graphbuilder.temporal import service as svc
from graphbuilder.temporal.models import LedgerEntry, LedgerImmutableError

WS = "lw"
API = f"/api/workspaces/{WS}"


@pytest.fixture
def ws(client):
    assert client.post("/api/workspaces", json={"id": WS, "name": "Ledger", "seed": "bfsi"}).status_code == 201
    return client


def fill(n=5):
    with session_scope() as s:
        for i in range(n):
            svc.ledger_append(s, WS, "alice" if i % 2 == 0 else "bob", "merge" if i % 2 == 0 else "ontology_change",
                              "entity", f"n_{i}", before={"n": i, "when": dt.date(2024, 1, 1)},
                              after={"n": i + 1, "ü": [1.5, None]}, note=f"step {i}")


def test_chain_links_and_verifies(ws):
    fill(5)
    with session_scope() as s:
        rows = s.scalars(select(LedgerEntry).order_by(LedgerEntry.seq)).all()
        assert [r.seq for r in rows] == [1, 2, 3, 4, 5] and rows[0].prev_hash == ""
        for a, b in zip(rows, rows[1:], strict=False):
            assert b.prev_hash == a.hash and len(b.hash) == 64
        assert rows[0].before == {"n": 0, "when": "2024-01-01"}                # stored JSON-safe, hash recomputable
        svc.ledger_append(s, "other-ws", "x", "config_change", "setting", "k")   # each workspace has its own chain
        assert s.scalars(select(LedgerEntry).where(LedgerEntry.workspace_id == "other-ws")).one().seq == 1
        with pytest.raises(ValueError, match="unknown ledger action"):
            svc.ledger_append(s, WS, "x", "delete_everything", "entity", "n_1")
        assert svc.ledger_append_many(s, WS, []) == []
    v = ws.get(f"{API}/ledger/verify").json()
    assert v["ok"] and v["checked"] == 5 and v["head_seq"] == 5 and v["first_broken"] is None
    assert v["head_hash"] == rows[-1].hash


def test_listing_and_filters(ws):
    fill(5)
    body = ws.get(f"{API}/ledger").json()
    assert body["total"] == 5 and [e["seq"] for e in body["entries"]] == [5, 4, 3, 2, 1]   # newest first
    e = body["entries"][-1]
    assert set(e) == {"seq", "workspace_id", "at", "actor", "action", "subject_type", "subject_id", "before", "after",
                      "note", "prev_hash", "hash"}
    assert e["actor"] == "alice" and e["action"] == "merge" and e["after"] == {"n": 1, "ü": [1.5, None]}
    assert [x["seq"] for x in ws.get(f"{API}/ledger", params={"actor": "bob"}).json()["entries"]] == [4, 2]
    assert ws.get(f"{API}/ledger", params={"action": "merge"}).json()["total"] == 3
    assert [x["seq"] for x in ws.get(f"{API}/ledger", params={"subject_id": "n_3"}).json()["entries"]] == [4]
    assert ws.get(f"{API}/ledger", params={"since": "2999-01-01"}).json()["total"] == 0
    assert ws.get(f"{API}/ledger", params={"since": "2000-01-01"}).json()["total"] == 5
    page = ws.get(f"{API}/ledger", params={"limit": 2}).json()
    assert [x["seq"] for x in page["entries"]] == [5, 4] and page["next_before_seq"] == 4
    page = ws.get(f"{API}/ledger", params={"limit": 2, "before_seq": 3}).json()
    assert [x["seq"] for x in page["entries"]] == [2, 1] and page["next_before_seq"] is None
    assert ws.get(f"{API}/ledger", params={"action": "explode"}).status_code == 422
    assert ws.get(f"{API}/ledger", params={"since": "yesterday"}).status_code == 422


def test_review_decisions_reach_the_ledger(ws):
    from graphbuilder.graph.base import node_id

    with session_scope() as s:
        cands = [Candidate(workspace_id=WS, kind="entity", entity_id=node_id(WS, "Regulator", n),
                           payload={"class_name": "Regulator", "name": n, "properties": {}, "aliases": []},
                           confidence=0.9, evidence=n, evidence_verified=True, errors=[]) for n in ("one", "two")]
        s.add_all(cands)
        s.flush()
        ids = [c.id for c in cands]
        eids = [c.entity_id for c in cands]
    assert ws.post(f"{API}/candidates/{ids[0]}/approve", json={"note": "ok"}).status_code == 200
    assert ws.post(f"{API}/candidates/{ids[1]}/reject", json={"note": "no"}).status_code == 200
    ws.post(f"{API}/temporal/correct", json={"element_id": eids[0], "valid_from": "2001-01-01", "reason_note": "date"})
    ws.post(f"{API}/temporal/retract", json={"element_id": eids[0], "reason_note": "gone"})
    entries = ws.get(f"{API}/ledger").json()["entries"][::-1]
    assert [(e["action"], e["subject_id"], e["note"]) for e in entries] == [
        ("approve", eids[0], "ok"), ("reject", eids[1], "no"), ("correct", eids[0], "date"),
        ("retract", eids[0], "gone")]
    assert entries[0]["after"]["candidate_id"] == ids[0] and entries[0]["after"]["reason"] == "asserted"
    assert entries[2]["before"]["valid_from"] != entries[2]["after"]["valid_from"]
    assert ws.get(f"{API}/ledger/verify").json()["ok"]


@pytest.mark.parametrize("sql,seq,problem", [
    ("UPDATE temporal_ledger SET note = 'nothing happened' WHERE seq = 3", 3, "content does not match"),
    ("UPDATE temporal_ledger SET actor = 'mallory' WHERE seq = 1", 1, "content does not match"),
    ("UPDATE temporal_ledger SET after = '{\"n\": 99}' WHERE seq = 4", 4, "content does not match"),
    ("DELETE FROM temporal_ledger WHERE seq = 2", 3, "row 2 is missing"),
    ("UPDATE temporal_ledger SET prev_hash = 'abc' WHERE seq = 5", 5, "prev_hash does not match"),
])
def test_verify_detects_tampering(ws, sql, seq, problem):
    fill(5)
    assert ws.get(f"{API}/ledger/verify").json()["ok"]
    with session_scope() as s:
        s.execute(text(sql + f" AND workspace_id = '{WS}'"))                  # someone with database access
    v = ws.get(f"{API}/ledger/verify").json()
    assert not v["ok"] and v["first_broken"]["seq"] == seq and problem in v["first_broken"]["problem"]
    assert v["checked"] == (seq - 1 if "missing" not in problem else 1)


def test_rewriting_a_row_with_a_fresh_hash_breaks_the_next_link(ws):
    fill(3)
    with session_scope() as s:
        row = s.scalars(select(LedgerEntry).where(LedgerEntry.seq == 2)).one()
        forged = svc.row_hash(row.prev_hash, svc._canonical(2, WS, row.at, "mallory", row.action, row.subject_type,
                                                            row.subject_id, row.before, row.after, row.note))
        s.execute(text("UPDATE temporal_ledger SET actor = 'mallory', hash = :h WHERE seq = 2"), {"h": forged})
    v = ws.get(f"{API}/ledger/verify").json()
    assert not v["ok"] and v["first_broken"]["seq"] == 3 and "prev_hash" in v["first_broken"]["problem"]


def test_rows_cannot_be_changed_or_deleted_through_the_orm(ws):
    fill(2)
    with pytest.raises(LedgerImmutableError, match="cannot be changed"), session_scope() as s:
        s.scalars(select(LedgerEntry).where(LedgerEntry.seq == 1)).one().note = "edited"
    with pytest.raises(LedgerImmutableError, match="cannot be deleted"), session_scope() as s:
        s.delete(s.scalars(select(LedgerEntry).where(LedgerEntry.seq == 1)).one())
    with pytest.raises(LedgerImmutableError), session_scope() as s:
        s.execute(update(LedgerEntry).values(note="x"))
    with pytest.raises(LedgerImmutableError), session_scope() as s:
        s.execute(delete(LedgerEntry).where(LedgerEntry.seq == 1))
    with session_scope() as s:                                               # untouched rows flush without complaint
        row = s.scalars(select(LedgerEntry).where(LedgerEntry.seq == 1)).one()
        row.note = row.note
        s.flush()
    assert ws.get(f"{API}/ledger/verify").json() == {**ws.get(f"{API}/ledger/verify").json(), "ok": True, "checked": 2}
    for method in ("put", "patch", "delete"):                                # and there are no routes for it
        assert getattr(ws, method)(f"{API}/ledger").status_code == 405
