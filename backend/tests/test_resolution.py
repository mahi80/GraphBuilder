"""Entity resolution: three stages of candidate pairs, merges that rewire the graph, and undo."""

import sys
import types

import pytest
from sqlalchemy import select

from graphbuilder import auth, jobs
from graphbuilder.db import AuditEvent, Candidate, Chunk, Document, ElementMention, EntityIndex, Workspace, session_scope
from graphbuilder.graph import get_graph_store
from graphbuilder.graph.base import GraphEdge, GraphNode, Source, edge_id, node_id
from graphbuilder.llm import FakeLLM, set_llm
from graphbuilder.ontology.model import ClassDef, Ontology, RelationDef
from graphbuilder.ontology.service import save_version
from graphbuilder.pipeline.normalize import normalize_name
from graphbuilder.resolution import service as svc
from graphbuilder.resolution.models import ResolutionMerge, ResolutionPair

ONTO = Ontology(
    classes=[ClassDef(name="Organization"), ClassDef(name="Bank", parent="Organization"), ClassDef(name="Regulation"),
             ClassDef(name="Person")],
    relations=[RelationDef(name="regulatedBy", domain="Organization", range="Organization"),
               RelationDef(name="compliesWith", domain="Organization", range="Regulation"),
               RelationDef(name="worksFor", domain="Person", range="Organization")],
)
WS = "res"
BASE = f"/api/workspaces/{WS}/resolution"


def setup_ws(ws=WS):
    with session_scope() as s:
        s.add(Workspace(id=ws, name=ws, created_by="t"))
        s.flush()
        save_version(s, ws, ONTO, "t", "test")
        s.add(Document(id=f"doc-{ws}", workspace_id=ws, filename="d.txt", sha256="0" * 64))


def add(ws, cls, name, *, aliases=(), props=None, mentions=0, embedding=None, text=None, sources=()):
    """An approved entity: graph node + entity index row + `mentions` chunks that mention it."""
    store = get_graph_store()
    nid = node_id(ws, cls, name)          # raw name, so near-duplicates get different ids (as from a DB import)
    node = store.upsert_node(ws, GraphNode(id=nid, class_name=cls, name=name, aliases=list(aliases),
                                           properties=props or {}, sources=list(sources)))
    with session_scope() as s:
        s.add(EntityIndex(id=nid, workspace_id=ws, class_name=cls, name=name, norm=normalize_name(name),
                          aliases=list(aliases), search_text=svc._search_text(node), embedding=embedding))
        for i in range(mentions):
            cid = f"c{abs(hash((nid, i))) % 10**12:012d}"
            s.add(Chunk(id=cid, document_id=f"doc-{ws}", workspace_id=ws, seq=i, start=0,
                        text=text or f"Intro text. {name} appears in sentence {i} of the document."))
            s.add(ElementMention(element_id=nid, chunk_id=cid, workspace_id=ws, verified=bool(i % 2)))
    return nid


def link(ws, src, rel, tgt, *, cand="", conf=0.8, mention=False):
    store = get_graph_store()
    eid = edge_id(ws, src, rel, tgt)
    store.upsert_edge(ws, GraphEdge(id=eid, source=src, target=tgt, relation=rel, confidence=conf,
                                    sources=[Source(candidate_id=cand or eid[:8], evidence=f"{rel} evidence {cand}")]))
    if mention:
        with session_scope() as s:
            cid = f"m{abs(hash(eid)) % 10**12:012d}"
            s.add(Chunk(id=cid, document_id=f"doc-{ws}", workspace_id=ws, seq=0, start=0, text="edge text"))
            s.add(ElementMention(element_id=eid, chunk_id=cid, workspace_id=ws, verified=True))
    return eid


def graph_state(ws=WS):
    sub = get_graph_store().export(ws, 100_000)
    return (sorted(n.model_dump_json() for n in sub.nodes), sorted(e.model_dump_json() for e in sub.edges))


def db_state(ws=WS):
    with session_scope() as s:
        idx = sorted((r.id, r.name, tuple(r.aliases or []), r.search_text) for r in
                     s.scalars(select(EntityIndex).where(EntityIndex.workspace_id == ws)))
        men = sorted((m.element_id, m.chunk_id, m.verified) for m in
                     s.scalars(select(ElementMention).where(ElementMention.workspace_id == ws)))
        cands = sorted((c.id, c.entity_id, str(c.payload)) for c in
                       s.scalars(select(Candidate).where(Candidate.workspace_id == ws)))
    return idx, men, cands


def run_scan(client, **body):
    r = client.post(f"{BASE}/scan", json=body)
    assert r.status_code == 200, r.text
    assert jobs.drain() == 1
    job = client.get(f"/api/workspaces/{WS}/jobs/{r.json()['job_id']}").json()
    assert job["status"] == "done", job
    return job["result"]


def pairs(client, **params):
    r = client.get(f"{BASE}/pairs", params={"status": "all", **params})
    assert r.status_code == 200, r.text
    return r.json()["pairs"]


def embedder(table, calls=None):
    """Embeds a text with the vector of the first known name it starts with."""
    def embed(texts):
        if calls is not None:
            calls.append(list(texts))
        out = []
        for t in texts:
            hit = max((k for k in table if t.startswith(k)), key=len, default=None)
            out.append(table[hit] if hit else [0.0, 0.0, 1.0])
        return out
    return embed


# ── stage 1 ──────────────────────────────────────────────────────────────────

def test_name_keys_cover_the_cheap_variants():
    def same(a, b):
        return bool(set(svc.name_keys(a)) & set(svc.name_keys(b)))

    assert same("CFR 21 Part 11", "21 CFR Part 11")                 # word order
    assert same("21 CFR Part 11", "21 cfr, part-11")                # case and punctuation
    assert same("Annex II", "Annex 2") and same("Chapter IX", "Chapter 09")   # roman numerals, leading zeros
    assert same("Acme Holdings", "ACME") and same("Risk Department", "Risk Dept.")   # corporate / unit suffixes
    assert same("Team Center", "Teamcenter")                        # spacing
    assert not same("21 CFR Part 11", "21 CFR Part 12")
    assert not same("Annex I", "Annex II")
    assert svc.name_keys("") == {} and svc.name_keys("?") == {}
    assert svc.canonical_tokens("IV Fluids") == ["iv", "fluids"]    # a leading roman-looking word is left alone
    assert svc._roman("xiv") == 14 and svc._roman("abc") is None and svc._roman("") is None


def test_stage1_merges_name_variants_inside_one_workspace_and_class_family(client):
    setup_ws()
    setup_ws("other")
    a = add(WS, "Regulation", "CFR 21 Part 11", mentions=1)
    b = add(WS, "Regulation", "21 CFR Part 11", mentions=3)
    add(WS, "Regulation", "21 CFR Part 12")
    add("other", "Regulation", "21 CFR Part 11")                    # another workspace: never paired
    org = add(WS, "Organization", "Reserve Bank of India", aliases=["RBI"], mentions=2)
    bank = add(WS, "Bank", "RBI")                                   # Bank is_a Organization: alias match counts
    add(WS, "Person", "R B I")                                      # unrelated class: not paired
    sbi1 = add(WS, "Bank", "State Bank", aliases=["SB"])
    sbi2 = add(WS, "Bank", "Savings Bureau", aliases=["SB"])        # two entities sharing only an alias: no pair
    res = run_scan(client, stages=[1])
    assert res["found"]["name"] == 2 and res["auto_merged"] == 2 and res["proposed"] == 0
    store = get_graph_store()
    kept = store.get_node(WS, b)
    assert kept is not None and "CFR 21 Part 11" in kept.aliases and store.get_node(WS, a) is None   # more mentions wins
    assert store.get_node(WS, org).aliases == ["RBI"] and store.get_node(WS, bank) is None
    assert store.get_node(WS, sbi1) and store.get_node(WS, sbi2)
    assert len(store.export("other").nodes) == 1 and len(store.export(WS).nodes) == 6
    got = pairs(client, status="merged")
    assert {p["reason"] for p in got} == {"same words in a different order", "the name of one is an alias of the other"}
    assert all(p["score"] == 1.0 and p["stage"] == "name" and p["stage_number"] == 1 for p in got)
    assert any("no embedding model" in n for n in run_scan(client)["notes"])     # stages 2-3 skipped, stage 1 still ran
    summary = client.get(f"{BASE}/summary").json()
    assert summary["pairs"]["merged"] == 2 and summary["merges"] == {"active": 2, "undone": 0}
    assert summary["last_scan"]["status"] == "done" and summary["settings"]["auto"] == 0.97


def test_scan_without_auto_merge_only_proposes_and_reports_evidence(client):
    setup_ws()
    a = add(WS, "Organization", "Acme Holdings", mentions=2, aliases=["Acme H."])
    b = add(WS, "Organization", "ACME", mentions=4, props={"aka": "Apex Industries; ACME Inc"})
    add(WS, "Organization", "Apex Industries")                         # alias taken from the node property "aka"
    res = run_scan(client, stages=[1], auto_merge=False, class_name="Organization", limit=100)
    assert res["auto_merged"] == 0 and res["proposed"] == 2
    got = pairs(client, status="proposed", stage="1", class_name="Organization")
    assert len(got) == 2
    p = next(x for x in got if {x["a"]["id"], x["b"]["id"]} == {a, b})
    sides = {x["id"]: x for x in (p["a"], p["b"])}
    assert sides[a]["mentions"] == 2 and sides[b]["mentions"] == 4 and sides[a]["exists"]
    assert len(sides[b]["evidence"]) == 3 and "ACME appears" in sides[b]["evidence"][0]
    assert p["model_approved"] is False and p["decided_at"] is None
    assert run_scan(client, stages=[1], auto_merge=False)["proposed"] == 2      # the same pairs are not duplicated
    assert pairs(client, stage="embedding") == [] and pairs(client, class_name="Person") == []
    assert client.get(f"{BASE}/pairs", params={"status": "nope"}).status_code == 422
    assert client.get(f"{BASE}/pairs", params={"stage": "9"}).status_code == 422
    assert client.post(f"{BASE}/scan", json={"stages": [4]}).status_code == 422
    assert client.post(f"{BASE}/scan", json={"class_name": "Nope"}).status_code == 404
    assert client.post(f"{BASE}/scan").status_code == 200 and jobs.drain() == 1   # no body: all stages


def test_stage1_chains_very_common_names_instead_of_pairing_all(monkeypatch):
    monkeypatch.setattr(svc, "BIG_GROUP", 3)
    ents = [svc.Entity(id=f"n{i}", class_name="Person", name="John  Smith" + " " * i) for i in range(5)]
    found = svc.stage1(ONTO, ents)
    assert len(found) == 4 and {f.a.id for f in found} == {"n0"}


# ── stage 2 ──────────────────────────────────────────────────────────────────

VEC = {
    "Deutsche Bank AG Frankfurt": [1.0, 0.0, 0.0],
    "Deutsche Bank Frankfurt Branch": [0.999, 0.03, 0.0],           # ~0.9995: auto
    "Deutsche Bundesbank": [0.9, 0.436, 0.0],                       # ~0.90: doubtful
    "Basel III Annex 4": [0.0, 1.0, 0.0],
    "Basel III Annex 5": [0.0, 0.9999, 0.01],                       # near identical, but the numbers differ
    "Nordea": [0.0, 0.0, 1.0],
}


def seed_stage2():
    ids = {}
    for name in VEC:
        cls = "Regulation" if name.startswith("Basel") else "Bank"
        ids[name] = add(WS, cls, name, mentions=1, props={"country": "DE"})
    return ids


def test_stage2_embeddings_auto_merge_doubtful_and_number_guard(client):
    setup_ws()
    ids = seed_stage2()
    calls = []
    set_llm(FakeLLM(embedder=embedder(VEC, calls)))
    res = run_scan(client, stages=[1, 2])
    assert res["found"] == {"name": 0, "embedding": 4} and res["auto_merged"] == 1 and res["embedded"] == 6
    store = get_graph_store()
    gone = [n for n in ("Deutsche Bank AG Frankfurt", "Deutsche Bank Frankfurt Branch") if store.get_node(WS, ids[n]) is None]
    assert gone == ["Deutsche Bank AG Frankfurt"]                   # same mentions: the longer name survives
    open_ = pairs(client, status="proposed")
    names = {frozenset((p["a"]["name"], p["b"]["name"])) for p in open_}
    assert frozenset(("Basel III Annex 4", "Basel III Annex 5")) in names
    annex = next(p for p in open_ if p["a"]["name"].startswith("Basel"))
    assert annex["score"] > 0.97 and "numbers in the names differ" in annex["reason"] and annex["stage"] == "embedding"
    # the doubtful Bundesbank pair moved from the merged entity to the survivor
    assert frozenset(("Deutsche Bundesbank", "Deutsche Bank Frankfurt Branch")) in names and len(open_) == 2
    assert all(0.85 <= p["score"] for p in open_)
    # embeddings were stored in the entity index and are reused by the next scan
    n_calls = len(calls)
    run_scan(client, stages=[2])
    assert len(calls) == n_calls
    with session_scope() as s:
        assert all(r.embedding for r in s.scalars(select(EntityIndex).where(EntityIndex.workspace_id == WS)))


def test_stage2_blocking_keeps_comparisons_far_below_n_squared(client, monkeypatch):
    setup_ws()
    n, dim = 120, 160
    table = {}

    def hot(i):
        return [1.0 if k == i else 0.0 for k in range(dim)]

    words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet", "kilo", "lima"]
    for i in range(n):                                              # few shared tokens: small blocks
        name = f"{words[i % 12]}{chr(97 + i // 12)}q {words[(i * 7) % 12]}{chr(97 + i // 12)}z"
        table[name] = hot(i)
        add(WS, "Organization", name)
    for i in range(30):                                             # one very common word -> an oversized block
        name = f"{words[i % 12]}{chr(97 + i // 12)}w Global"
        table[name] = hot(n + i)
        add(WS, "Organization", name)
    table["International Business Machines"] = hot(155)
    table["IBM"] = hot(155)                                         # acronym block brings these two together
    add(WS, "Organization", "International Business Machines", mentions=1)
    add(WS, "Organization", "IBM")
    monkeypatch.setenv("GB_RESOLUTION_MAX_BLOCK", "20")
    set_llm(FakeLLM(embedder=embedder(table)))
    res = run_scan(client, stages=[2])
    total = n + 32
    assert res["entities"] == total and res["comparisons"] < total * (total - 1) / 2 / 5
    assert res["oversized_blocks"] >= 1 and res["auto_merged"] == 1
    assert pairs(client, status="merged")[0]["a"]["name"] in ("IBM", "International Business Machines")


def test_stage2_degrades_when_embeddings_fail(client):
    setup_ws()
    add(WS, "Bank", "Alpha Bank")
    add(WS, "Bank", "Alpha Banque")

    def boom(texts):
        raise RuntimeError("embedding service down")

    set_llm(FakeLLM(embedder=boom))
    res = run_scan(client, stages=[2, 3])
    assert any("embeddings failed" in n for n in res["notes"]) and res["auto_merged"] == 0
    assert any("stage 3 needs stage 2" in n for n in run_scan(client, stages=[3])["notes"])
    with session_scope() as s:
        out = svc.scan(s, get_graph_store(), WS, "t", stages=[2], llm=None)
    assert any("no LLM configured" in n for n in out["notes"])
    stats = {}
    assert svc.stage3(None, WS, None, svc.get_resolution_settings(), [(None, None)], stats) == []
    assert "no LLM configured" in stats["notes"][0]


# ── stage 3 ──────────────────────────────────────────────────────────────────

def verdicts(table, seen=None):
    def handler(system, user):
        if seen is not None:
            seen.append(user)
        for names, v in table.items():
            if all(f"name: {n}\n" in user for n in names):
                return v
        return {"same": False, "confidence": 0.1, "reason": "no idea"}
    return handler


def test_stage3_model_decides_doubtful_pairs_and_different_is_final(client):
    setup_ws()
    vec = {"Deutsche Bundesbank": [1.0, 0.0, 0.0], "Bundesbank Germany": [0.9, 0.436, 0.0],
           "Bundesbank Pension Fund": [0.9, -0.436, 0.0], "Bundesbank Museum": [0.9, 0.0, 0.436]}
    ids = {n: add(WS, "Organization", n, mentions=2, props={"country": "DE"}) for n in vec}
    seen = []
    table = {
        ("Deutsche Bundesbank", "Bundesbank Germany"): {"same": True, "confidence": 0.93, "reason": "same bank"},
        ("Deutsche Bundesbank", "Bundesbank Pension Fund"): {"same": False, "confidence": 0.9, "reason": "a fund"},
        ("Deutsche Bundesbank", "Bundesbank Museum"): {"same": True, "confidence": 0.4, "reason": "maybe"},
    }
    set_llm(FakeLLM({"ResolutionVerdict": verdicts(table, seen)}, embedder=embedder(vec)))
    res = run_scan(client)
    assert res["model_calls"] == len(seen) and res["model_same"] == 1 and res["auto_merged"] == 0
    assert "name: Deutsche Bundesbank" in seen[0] and "class: Organization" in seen[0] and "country: DE" in seen[0]
    assert seen[0].count("appears in sentence") == 4                # up to 3 snippets each, 2 available
    by = {frozenset((p["a"]["name"], p["b"]["name"])): p for p in pairs(client)}
    same = by[frozenset(("Deutsche Bundesbank", "Bundesbank Germany"))]
    assert same["status"] == "proposed" and same["model_approved"] and same["stage"] == "model"   # waits for a person
    assert same["model_confidence"] == 0.93 and "same bank" in same["reason"]
    diff = by[frozenset(("Deutsche Bundesbank", "Bundesbank Pension Fund"))]
    assert diff["status"] == "different" and diff["decided_by"] == "system:model" and diff["model_verdict"] == "different"
    unsure = by[frozenset(("Deutsche Bundesbank", "Bundesbank Museum"))]
    assert unsure["status"] == "proposed" and unsure["model_verdict"] == "unsure" and unsure["stage"] == "embedding"
    assert client.get(f"{BASE}/summary").json()["model_approved_waiting"] == 1
    # a second scan asks the model nothing new and never proposes the "different" pair again
    n_seen = len(seen)
    res2 = run_scan(client)
    assert len(seen) == n_seen and res2["already_decided"] >= 1
    again = {frozenset((p["a"]["name"], p["b"]["name"])): p["status"] for p in pairs(client)}
    assert again[frozenset(("Deutsche Bundesbank", "Bundesbank Pension Fund"))] == "different"
    # a reviewer accepts the model-approved pair, naming the survivor
    r = client.post(f"{BASE}/pairs/{same['id']}/merge", json={"survivor_id": ids["Deutsche Bundesbank"]})
    assert r.status_code == 200 and r.json()["survivor_name"] == "Deutsche Bundesbank" and r.json()["stage"] == "model"
    assert client.post(f"{BASE}/pairs/{same['id']}/merge").status_code == 409
    assert client.post(f"{BASE}/pairs/{same['id']}/reject").status_code == 409
    # ... and rejects the unsure one: it becomes "different" for good
    r = client.post(f"{BASE}/pairs/{unsure['id']}/reject", json={"reason": "a museum is not the bank"})
    assert r.json()["status"] == "different" and r.json()["reason"].startswith("a museum is not the bank")
    run_scan(client)
    assert {p["status"] for p in pairs(client)} == {"merged", "different"}
    assert client.post(f"{BASE}/pairs/nope/merge").status_code == 404


def test_stage3_automerge_setting_limits_and_model_failure(client, monkeypatch):
    setup_ws()
    vec = {"Alpha Bank": [1.0, 0.0, 0.0], "Alpha Banque": [0.9, 0.436, 0.0], "Alpha Banco": [0.9, -0.436, 0.0]}
    for n in vec:
        add(WS, "Bank", n)
    set_llm(FakeLLM(embedder=embedder(vec)))                        # no handler: the model call fails
    res = run_scan(client)
    assert any("model call failed" in n for n in res["notes"]) and res["proposed"] == 2
    monkeypatch.setenv("GB_RESOLUTION_MODEL_AUTOMERGE", "true")
    monkeypatch.setenv("GB_RESOLUTION_MODEL_MAX_PAIRS", "1")
    monkeypatch.setenv("GB_RESOLUTION_AUTO", "not-a-number")        # bad values fall back to the defaults
    monkeypatch.setenv("GB_RESOLUTION_SCAN_LIMIT", "x")
    assert svc.get_resolution_settings().auto == 0.97 and svc.get_resolution_settings().scan_limit == 20_000
    set_llm(FakeLLM({"ResolutionVerdict": lambda s, u: {"same": True, "confidence": 0.99, "reason": "translation"}},
                    embedder=embedder(vec)))
    res = run_scan(client)
    assert res["model_calls"] == 1 and res["auto_merged"] == 1 and any("most similar of 2" in n for n in res["notes"])
    merges = client.get(f"{BASE}/merges").json()["merges"]
    assert len(merges) == 1 and merges[0]["stage"] == "model" and merges[0]["actor"] == "dev-user"


# ── merge ────────────────────────────────────────────────────────────────────

def seed_merge():
    """A (survivor, 3 mentions) and B (merged) with edges in both directions, a shared neighbour and a mutual edge."""
    setup_ws()
    a = add(WS, "Bank", "HDFC Bank Limited", mentions=3, props={"hq": "Mumbai", "tier": "1"},
            sources=[Source(candidate_id="ca", evidence="a")])
    b = add(WS, "Bank", "HDFC Bk", mentions=2, aliases=["HDFC"], props={"hq": "Bombay", "founded": "1994"},
            sources=[Source(candidate_id="cb", evidence="b")])
    rbi = add(WS, "Organization", "Reserve Bank", mentions=1)
    reg = add(WS, "Regulation", "Master Direction")
    per = add(WS, "Person", "Aditya Puri")
    e = {
        "a_rbi": link(WS, a, "regulatedBy", rbi, cand="c1", conf=0.7),
        "b_rbi": link(WS, b, "regulatedBy", rbi, cand="c2", conf=0.9, mention=True),     # duplicate after the merge
        "b_reg": link(WS, b, "compliesWith", reg, cand="c3", mention=True),              # outgoing
        "per_b": link(WS, per, "worksFor", b, cand="c4"),                                # incoming
        "a_b": link(WS, a, "regulatedBy", b, cand="c5"),                                 # between the two: dropped
        "b_b": link(WS, b, "regulatedBy", b, cand="c6"),                                 # self-loop: kept as one
    }
    with session_scope() as s:
        s.add(Candidate(id="cand-ent", workspace_id=WS, kind="entity", status="approved", entity_id=b,
                        payload={"class_name": "Bank", "name": "HDFC Bk", "properties": {}}))
        s.add(Candidate(id="cand-rel", workspace_id=WS, kind="relation", status="approved", entity_id=e["b_reg"],
                        payload={"source": {"entity_id": b, "class_name": "Bank", "name": "HDFC Bk"},
                                 "relation": "compliesWith", "target": {"entity_id": reg, "class_name": "Regulation"}}))
        s.add(Candidate(id="cand-pend", workspace_id=WS, kind="relation", status="pending",
                        entity_id=edge_id(WS, per, "worksFor", b),
                        payload={"source": {"entity_id": per, "class_name": "Person"}, "relation": "worksFor",
                                 "target": {"entity_id": b, "class_name": "Bank"}}))
        s.add(Candidate(id="cand-mutual", workspace_id=WS, kind="relation", status="pending",
                        entity_id=e["a_b"], payload={"source": {"entity_id": a}, "relation": "regulatedBy",
                                                     "target": {"entity_id": b}}))
        # a mention of the duplicate edge in a chunk where the survivor's edge is mentioned too (collision)
        cid = s.scalars(select(ElementMention.chunk_id).where(ElementMention.element_id == e["b_rbi"])).one()
        s.add(ElementMention(element_id=e["a_rbi"], chunk_id=cid, workspace_id=WS, verified=False))
    return a, b, rbi, reg, per, e


def test_merge_rewires_edges_dedupes_and_moves_index_mentions_candidates(client):
    a, b, rbi, reg, per, e = seed_merge()
    r = client.post(f"{BASE}/merge", json={"a_id": b, "b_id": a})
    assert r.status_code == 200, r.text
    m = r.json()
    assert m["survivor_id"] == a and m["merged_id"] == b and m["status"] == "active"      # more mentions survives
    assert m["edges_moved"] == 4 and m["edges_dropped"] == 1 and m["mentions_moved"] == 4
    assert m["aliases_added"] == ["HDFC Bk", "HDFC"]
    assert m["conflicts"] == {"hq": {"survivor": "Mumbai", "merged": "Bombay"}}
    store = get_graph_store()
    node = store.get_node(WS, a)
    assert store.get_node(WS, b) is None
    assert node.name == "HDFC Bank Limited" and node.aliases == ["HDFC Bk", "HDFC"]
    assert node.properties == {"hq": "Mumbai", "tier": "1", "founded": "1994"}            # union, survivor wins
    assert {x.candidate_id for x in node.sources} == {"ca", "cb"}
    edges = {x.id: x for x in store.edges_of(WS, a)}
    dup = edges[e["a_rbi"]]                                         # de-duplicated: one edge, union of provenance
    assert {x.candidate_id for x in dup.sources} == {"c1", "c2"} and dup.confidence == 0.9
    out = edges[edge_id(WS, a, "compliesWith", reg)]
    assert (out.source, out.target) == (a, reg) and [x.candidate_id for x in out.sources] == ["c3"]
    inc = edges[edge_id(WS, per, "worksFor", a)]
    assert (inc.source, inc.target) == (per, a) and [x.candidate_id for x in inc.sources] == ["c4"]
    loop = edges[edge_id(WS, a, "regulatedBy", a)]
    assert loop.source == loop.target == a and [x.candidate_id for x in loop.sources] == ["c6"]
    assert len(edges) == 4 and len(store.export(WS).edges) == 4     # nothing points at the merged node any more
    with session_scope() as s:
        assert s.get(EntityIndex, b) is None
        row = s.get(EntityIndex, a)
        assert row.aliases == ["HDFC Bk", "HDFC"] and "HDFC Bk" in row.search_text and "founded 1994" in row.search_text
        assert svc.mention_counts(s, WS, [a, b]) == {a: 5}
        assert svc.mention_counts(s, WS, [edge_id(WS, a, "compliesWith", reg), e["b_reg"]]) == {
            edge_id(WS, a, "compliesWith", reg): 1}
        collided = s.scalars(select(ElementMention).where(ElementMention.element_id == e["a_rbi"])).all()
        assert len(collided) == 1 and collided[0].verified is True   # the verified flag of the duplicate is kept
        assert s.get(Candidate, "cand-ent").entity_id == a
        rel = s.get(Candidate, "cand-rel")
        assert rel.entity_id == edge_id(WS, a, "compliesWith", reg) and rel.payload["source"]["entity_id"] == a
        pend = s.get(Candidate, "cand-pend")
        assert pend.entity_id == edge_id(WS, per, "worksFor", a) and pend.payload["target"]["entity_id"] == a
        assert s.get(Candidate, "cand-mutual").payload["target"]["entity_id"] == b   # would be a self-loop: untouched
        ev = s.scalars(select(AuditEvent).where(AuditEvent.action == "resolution.merge")).one()
        assert ev.target_id == a and ev.details["merged_id"] == b and ev.details["conflicts"] == ["hq"]
    detail = client.get(f"{BASE}/merges/{m['id']}").json()
    assert detail["snapshot"]["merged_node"]["name"] == "HDFC Bk" and len(detail["snapshot"]["edges"]) == 5
    assert client.get(f"{BASE}/merges/nope").status_code == 404
    assert client.get(f"{BASE}/merges", params={"status": "active", "entity_id": b}).json()["merges"][0]["id"] == m["id"]
    assert client.get(f"{BASE}/merges", params={"status": "undone"}).json()["merges"] == []
    assert client.get(f"{BASE}/merges", params={"status": "x"}).status_code == 422
    assert pairs(client, status="merged")[0]["stage"] == "manual"


def test_undo_restores_the_exact_previous_state(client):
    a, b, *_ = seed_merge()
    g0, d0 = graph_state(), db_state()
    m = client.post(f"{BASE}/merge", json={"a_id": a, "b_id": b, "survivor_id": b}).json()
    assert m["survivor_id"] == b and graph_state() != g0 and db_state() != d0            # the caller chose the survivor
    r = client.post(f"{BASE}/merges/{m['id']}/undo")
    assert r.status_code == 200, r.text
    assert r.json() == {"merge_id": m["id"], "status": "undone", "survivor_id": b, "restored_id": a, "reapplied": [],
                        "notes": []}
    assert graph_state() == g0 and db_state() == d0                 # byte-for-byte equal nodes, edges, index, mentions
    assert client.post(f"{BASE}/merges/{m['id']}/undo").status_code == 409
    assert client.post(f"{BASE}/merges/nope/undo").status_code == 404
    p = pairs(client)[0]
    assert p["status"] == "different" and p["reason"].startswith("merge undone by dev-user")
    assert run_scan(client, stages=[1])["auto_merged"] == 0         # an undone merge is not proposed again
    # a person may still merge the pair by hand later
    again = client.post(f"{BASE}/merge", json={"a_id": a, "b_id": b})
    assert again.status_code == 200 and pairs(client)[0]["status"] == "merged"
    assert client.post(f"{BASE}/merges/{again.json()['id']}/undo").status_code == 200
    assert graph_state() == g0 and db_state() == d0


def test_undo_keeps_what_was_added_to_the_survivor_after_the_merge(client):
    a, b, rbi, reg, per, e = seed_merge()
    g0 = graph_state()
    m = client.post(f"{BASE}/merge", json={"a_id": a, "b_id": b}).json()
    store = get_graph_store()
    # later approvals: a new property and alias on the survivor, more evidence on a moved edge and on the shared one
    store.upsert_node(WS, GraphNode(id=a, class_name="Bank", name="HDFC Bank", properties={"ceo": "S. Jagdishan"},
                                    sources=[Source(candidate_id="late", evidence="late")]))
    moved = edge_id(WS, a, "compliesWith", reg)
    store.upsert_edge(WS, GraphEdge(id=moved, source=a, target=reg, relation="compliesWith",
                                    sources=[Source(candidate_id="late-edge", evidence="x")]))
    store.upsert_edge(WS, GraphEdge(id=e["a_rbi"], source=a, target=rbi, relation="regulatedBy",
                                    sources=[Source(candidate_id="late-rbi", evidence="y")]))
    store.delete_node(WS, per)                                      # and one neighbour disappeared
    with session_scope() as s:
        s.get(EntityIndex, a).search_text = "edited"
    out = client.post(f"{BASE}/merges/{m['id']}/undo").json()
    assert len(out["notes"]) == 4 and any("was not restored" in n for n in out["notes"])
    node = store.get_node(WS, a)
    assert node.properties == {"hq": "Mumbai", "tier": "1", "ceo": "S. Jagdishan"} and node.aliases == ["HDFC Bank"]
    assert {x.candidate_id for x in node.sources} == {"ca", "late"}
    edges = {x.id: x for x in store.edges_of(WS, a)}
    assert [x.candidate_id for x in edges[moved].sources] == ["late-edge"]               # only the late evidence stays
    assert {x.candidate_id for x in edges[e["a_rbi"]].sources} == {"c1", "late-rbi"}
    back = store.get_node(WS, b)
    assert back.model_dump_json() in g0[0] and len(store.edges_of(WS, b)) == 4           # b_rbi, b_reg, a_b, b_b
    with session_scope() as s:
        assert s.get(EntityIndex, a).aliases == ["HDFC Bank"] and s.get(EntityIndex, b).name == "HDFC Bk"


def test_merge_refuses_bad_requests(client):
    setup_ws()
    setup_ws("other")
    a, p = add(WS, "Bank", "Axis Bank"), add(WS, "Person", "Axis")
    far = add("other", "Bank", "Axis Bank Ltd")
    assert client.post(f"{BASE}/merge", json={"a_id": a, "b_id": a}).status_code == 400
    assert client.post(f"{BASE}/merge", json={"a_id": a, "b_id": p, "survivor_id": "zzz"}).status_code == 400
    r = client.post(f"{BASE}/merge", json={"a_id": a, "b_id": far})              # other workspace: not found here
    assert r.status_code == 404 and "not in the graph of this workspace" in r.json()["detail"]
    r = client.post(f"{BASE}/merge", json={"a_id": a, "b_id": p})
    assert r.status_code == 409 and "same class" in r.json()["detail"]
    assert client.get(f"{BASE}/merges").json() == {"merges": []}
    assert client.get("/api/workspaces/missing/resolution/summary").status_code == 404
    with session_scope() as s:
        s.add(ResolutionPair(id="closed", workspace_id=WS, a_id=a, b_id=p, status="rejected"))
        s.add(ResolutionPair(id="foreign", workspace_id="other", a_id=far, b_id=a))
    assert client.post(f"{BASE}/pairs/closed/merge").status_code == 409
    assert client.post(f"{BASE}/pairs/foreign/merge").status_code == 404


# ── chained merges ───────────────────────────────────────────────────────────

def seed_chain():
    setup_ws()
    a = add(WS, "Bank", "Kotak Mahindra Bank", mentions=3, props={"hq": "Mumbai"})
    b = add(WS, "Bank", "Kotak Bank", mentions=2, props={"code": "KKBK"})
    c = add(WS, "Bank", "Kotak", mentions=1, props={"code": "KMB", "listed": "yes"})
    d = add(WS, "Bank", "Kotak Mahindra Bank Limited Group", mentions=0)
    rbi = add(WS, "Organization", "RBI", mentions=1)
    reg = add(WS, "Regulation", "KYC Direction")
    link(WS, a, "regulatedBy", rbi, cand="a1")
    link(WS, b, "regulatedBy", rbi, cand="b1", mention=True)
    link(WS, c, "regulatedBy", rbi, cand="c1", conf=0.95)
    link(WS, b, "compliesWith", reg, cand="b2")
    link(WS, c, "compliesWith", reg, cand="c2", mention=True)
    link(WS, c, "regulatedBy", b, cand="c3")
    return a, b, c, d, rbi, reg


def do_merge(client, x, y, survivor=None):
    r = client.post(f"{BASE}/merge", json={"a_id": x, "b_id": y, "survivor_id": survivor})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_merges_into_one_survivor_can_be_undone_in_any_order(client):
    a, b, c, d, rbi, reg = seed_chain()
    g0, d0 = graph_state(), db_state()
    m1 = do_merge(client, a, b)                                     # B -> A
    g1, d1 = graph_state(), db_state()
    m2 = do_merge(client, a, c)                                     # C -> A
    # undo the FIRST merge while the second is still in place: B comes back, C stays merged
    out = client.post(f"{BASE}/merges/{m1}/undo").json()
    assert out["reapplied"] == [m2] and out["restored_id"] == b
    store = get_graph_store()
    assert store.get_node(WS, b).model_dump_json() in g0[0] and store.get_node(WS, c) is None
    node = store.get_node(WS, a)
    assert node.aliases == ["Kotak"] and node.properties == {"hq": "Mumbai", "code": "KMB", "listed": "yes"}
    b_edges = {(e.source, e.relation, e.target) for e in store.edges_of(WS, b)}
    assert b_edges == {(b, "regulatedBy", rbi), (b, "compliesWith", reg), (a, "regulatedBy", b)}   # C's edge now from A
    # then undo the second: everything is exactly as at the start
    assert client.post(f"{BASE}/merges/{m2}/undo").json()["reapplied"] == []
    assert graph_state() == g0 and db_state() == d0
    # same again, undone newest first
    m1 = do_merge(client, a, b)
    assert graph_state() == g1 and db_state()[:2] == d1[:2]
    m2 = do_merge(client, a, c)
    for m in (m2, m1):
        assert client.post(f"{BASE}/merges/{m}/undo").status_code == 200
    assert graph_state() == g0 and db_state() == d0
    assert client.get(f"{BASE}/summary").json()["merges"] == {"active": 0, "undone": 4}


def test_undo_is_refused_when_the_survivor_was_merged_away_later(client):
    a, b, c, d, rbi, reg = seed_chain()
    g0, d0 = graph_state(), db_state()
    m1 = do_merge(client, a, b)                                     # B -> A
    m2 = do_merge(client, a, d, survivor=d)                         # A -> D
    m3 = do_merge(client, rbi, add(WS, "Organization", "Reserve Bank of India"), survivor=rbi)   # touches a neighbour
    r = client.post(f"{BASE}/merges/{m1}/undo")
    assert r.status_code == 409
    msg = r.json()["detail"]
    assert "'Kotak Mahindra Bank' was itself merged into 'Kotak Mahindra Bank Limited Group' later" in msg
    assert f"undo that merge first (merge {m2})" in msg
    assert client.post(f"{BASE}/merges/{m2}/undo").status_code == 200
    out = client.post(f"{BASE}/merges/{m1}/undo").json()            # now allowed; the neighbour merge is re-applied
    assert out["status"] == "undone" and out["reapplied"] == [m3]
    assert client.post(f"{BASE}/merges/{m3}/undo").status_code == 200
    store = get_graph_store()
    extra = node_id(WS, "Organization", "Reserve Bank of India")
    store.delete_node(WS, extra)
    with session_scope() as s:
        s.delete(s.get(EntityIndex, extra))
    assert graph_state() == g0 and db_state() == d0


def test_undo_refuses_when_too_many_later_merges_depend_on_it(client, monkeypatch):
    a, b, c, d, rbi, reg = seed_chain()
    m1 = do_merge(client, a, b)
    m2 = do_merge(client, a, c)
    monkeypatch.setattr(svc, "MAX_UNWIND", 0)
    r = client.post(f"{BASE}/merges/{m1}/undo")
    assert r.status_code == 409 and f"(merge {m2})" in r.json()["detail"] and "1 later merges build on this one" in r.json()["detail"]


def test_open_pairs_follow_a_merge_and_come_back_on_undo(client):
    a, b, c, d, rbi, reg = seed_chain()
    with session_scope() as s:
        for x, y, pid in ((b, c, "p-bc"), (b, d, "p-bd"), (a, d, "p-ad")):
            lo, hi = svc.pair_key(x, y)
            s.add(ResolutionPair(id=pid, workspace_id=WS, a_id=lo, b_id=hi, a_name=lo, b_name=hi, stage="embedding",
                                 score=0.9, reason="embedding similarity 0.900"))
    m1 = do_merge(client, a, b)
    with session_scope() as s:
        bc, bd = s.get(ResolutionPair, "p-bc"), s.get(ResolutionPair, "p-bd")
        assert {bc.a_id, bc.b_id} == {a, c} and bc.status == "proposed"                  # now about the survivor
        assert "Kotak Mahindra Bank" in (bc.a_name, bc.b_name)
        assert bd.status == "rejected" and bd.reason.startswith("superseded")            # (A, D) already exists
    assert client.post(f"{BASE}/merges/{m1}/undo").status_code == 200
    with session_scope() as s:
        bc, bd = s.get(ResolutionPair, "p-bc"), s.get(ResolutionPair, "p-bd")
        assert {bc.a_id, bc.b_id} == {b, c} and bd.status == "proposed" and bd.reason == "embedding similarity 0.900"
    # a superseded pair that a scan finds again is reopened
    with session_scope() as s:
        row = s.get(ResolutionPair, "p-bd")
        row.status = "rejected"
        ents = {e.id: e for e in svc.load_entities(s, get_graph_store(), ONTO, WS, class_name=None, limit=100)[0]}
        existing = {(row.a_id, row.b_id): row}
        got = svc._record(s, WS, svc.Found(ents[b], ents[d], "name", 1.0, "again"), existing)
        assert got is row and row.status == "proposed" and row.stage == "name"
        ad = s.get(ResolutionPair, "p-ad")
        svc._record(s, WS, svc.Found(ents[a], ents[d], "name", 1.0, "stronger"), {(ad.a_id, ad.b_id): ad})
        assert ad.stage == "name" and ad.reason == "stronger"


# ── failures ─────────────────────────────────────────────────────────────────

def test_graph_failure_during_merge_changes_nothing(client, monkeypatch):
    a, b, *_ = seed_merge()
    g0, d0 = graph_state(), db_state()
    store = get_graph_store()
    real, n = store.upsert_edge, {"calls": 0}

    def flaky(ws, edge):
        n["calls"] += 1
        if n["calls"] == 3:
            raise RuntimeError("gremlin connection lost")
        return real(ws, edge)

    monkeypatch.setattr(store, "upsert_edge", flaky)
    r = client.post(f"{BASE}/merge", json={"a_id": a, "b_id": b})
    assert r.status_code == 502 and "nothing was changed" in r.json()["detail"] and "connection lost" in r.json()["detail"]
    monkeypatch.undo()
    assert graph_state() == g0 and db_state() == d0
    with session_scope() as s:
        assert s.scalars(select(ResolutionMerge)).all() == [] and s.scalars(select(ResolutionPair)).all() == []
    # a failure before the first write needs no repair
    monkeypatch.setattr(store, "upsert_node", lambda ws, node: (_ for _ in ()).throw(RuntimeError("read only")))
    assert client.post(f"{BASE}/merge", json={"a_id": a, "b_id": b}).status_code == 502
    monkeypatch.undo()
    assert graph_state() == g0 and db_state() == d0


def test_database_failure_during_merge_puts_the_graph_back(client, monkeypatch):
    a, b, *_ = seed_merge()
    g0, d0 = graph_state(), db_state()
    monkeypatch.setattr(svc, "_db_merge", lambda s, ws, snap: (_ for _ in ()).throw(RuntimeError("disk full")))
    r = client.post(f"{BASE}/merge", json={"a_id": a, "b_id": b})
    assert r.status_code == 500 and "nothing was changed" in r.json()["detail"]
    monkeypatch.undo()
    assert graph_state() == g0 and db_state() == d0


def test_graph_failure_during_undo_changes_nothing(client, monkeypatch):
    a, b, *_ = seed_merge()
    m = client.post(f"{BASE}/merge", json={"a_id": a, "b_id": b}).json()
    g1, d1 = graph_state(), db_state()
    store = get_graph_store()
    real, n = store.upsert_edge, {"calls": 0}

    def flaky(ws, edge):
        n["calls"] += 1
        if n["calls"] == 4:
            raise RuntimeError("timeout")
        return real(ws, edge)

    monkeypatch.setattr(store, "upsert_edge", flaky)
    r = client.post(f"{BASE}/merges/{m['id']}/undo")
    assert r.status_code == 502 and "nothing was changed" in r.json()["detail"]
    monkeypatch.undo()
    assert graph_state() == g1 and db_state() == d1
    assert client.get(f"{BASE}/merges").json()["merges"][0]["status"] == "active"
    # when even the repair fails, the message says so
    monkeypatch.setattr(store, "upsert_edge", lambda ws, e: (_ for _ in ()).throw(RuntimeError("down")))
    monkeypatch.setattr(store, "delete_node", lambda ws, i: (_ for _ in ()).throw(RuntimeError("down")))
    r = client.post(f"{BASE}/merges/{m['id']}/undo")
    assert r.status_code == 502 and "may be inconsistent" in r.json()["detail"]


def test_undo_when_the_survivor_left_the_graph_and_scan_reports_failed_merges(client, monkeypatch):
    a, b, *_ = seed_merge()
    m = client.post(f"{BASE}/merge", json={"a_id": a, "b_id": b}).json()
    get_graph_store().delete_node(WS, a)
    r = client.post(f"{BASE}/merges/{m['id']}/undo")
    assert r.status_code == 409 and "no longer in the graph" in r.json()["detail"]
    x, y = add(WS, "Person", "Jane Roe"), add(WS, "Person", "Roe, Jane")
    monkeypatch.setattr(svc, "_graph_merge", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    res = run_scan(client, stages=[1])
    assert res["auto_merged"] == 0 and any("could not merge" in n and "Jane Roe" in n for n in res["notes"])
    assert get_graph_store().get_node(WS, x) and get_graph_store().get_node(WS, y)
    assert [p["status"] for p in pairs(client, status="proposed")] == ["proposed"]


def test_too_many_edges_is_refused(client, monkeypatch):
    a, b, *_ = seed_merge()
    monkeypatch.setattr(svc, "EDGE_LIMIT", 3)
    r = client.post(f"{BASE}/merge", json={"a_id": a, "b_id": b})
    assert r.status_code == 409 and "too many relations" in r.json()["detail"]


# ── chains inside one scan, ledger, permissions ──────────────────────────────

def test_scan_follows_chains_of_merges(client):
    setup_ws()
    add(WS, "Person", "Smith John", mentions=2)
    add(WS, "Person", "John Smith", mentions=1)
    add(WS, "Person", "john-smith")
    res = run_scan(client, stages=[1])
    assert res["found"]["name"] == 3 and res["auto_merged"] == 2
    left = get_graph_store().export(WS).nodes
    assert [n.name for n in left] == ["Smith John"] and set(left[0].aliases) == {"John Smith", "john-smith"}


def test_ledger_is_written_when_the_temporal_module_is_present(client, monkeypatch):
    a, b, *_ = seed_merge()
    seen = []
    fake = types.ModuleType("graphbuilder.temporal.service")
    fake.ledger_append = lambda s, ws, actor, action, typ, sid, before=None, after=None, note="": seen.append(
        (ws, actor, action, typ, sid, before, after, note))
    monkeypatch.setitem(sys.modules, "graphbuilder.temporal.service", fake)
    m = client.post(f"{BASE}/merge", json={"a_id": a, "b_id": b}).json()
    client.post(f"{BASE}/merges/{m['id']}/undo")
    assert [(x[2], x[3], x[4]) for x in seen] == [("merge", "entity", a), ("unmerge", "entity", a)]
    assert seen[0][5]["merged"]["name"] == "HDFC Bk" and seen[0][6]["survivor"]["aliases"] == ["HDFC Bk", "HDFC"]
    assert seen[1][6]["merged"]["id"] == b and "HDFC Bk" in seen[1][7]
    # a ledger that fails, has no ledger_append, or is not installed never blocks a merge
    fake.ledger_append = lambda *a, **k: (_ for _ in ()).throw(ValueError("ledger closed"))
    m = client.post(f"{BASE}/merge", json={"a_id": a, "b_id": b}).json()
    assert m["status"] == "active"
    del fake.ledger_append
    assert client.post(f"{BASE}/merges/{m['id']}/undo").status_code == 200
    monkeypatch.setitem(sys.modules, "graphbuilder.temporal.service", None)
    assert client.post(f"{BASE}/merge", json={"a_id": a, "b_id": b}).status_code == 200


def test_permissions(client, monkeypatch):
    a, b, *_ = seed_merge()
    with session_scope() as s:
        lo, hi = svc.pair_key(a, b)
        s.add(ResolutionPair(id="p1", workspace_id=WS, a_id=lo, b_id=hi, a_name="x", b_name="y"))
    from graphbuilder.config import get_settings

    st = get_settings()
    monkeypatch.setattr(st, "auth_mode", "local")

    def as_(role):
        return {"Authorization": "Bearer " + auth.issue_session(auth.Principal(sub=f"{role}1", roles=[role]))}

    assert client.get(f"{BASE}/pairs").status_code == 401
    v, r, e = as_("viewer"), as_("reviewer"), as_("editor")
    for path in ("pairs", "merges", "summary"):
        assert client.get(f"{BASE}/{path}", headers=v).status_code == 200
    assert client.post(f"{BASE}/scan", json={}, headers=v).status_code == 403
    assert client.post(f"{BASE}/scan", json={}, headers=r).status_code == 403            # scanning needs an editor
    assert client.post(f"{BASE}/pairs/p1/merge", headers=v).status_code == 403
    assert client.post(f"{BASE}/pairs/p1/reject", headers=v).status_code == 403
    assert client.post(f"{BASE}/merge", json={"a_id": a, "b_id": b}, headers=v).status_code == 403
    assert client.post(f"{BASE}/merges/x/undo", headers=v).status_code == 403
    job = client.post(f"{BASE}/scan", json={"stages": [1], "auto_merge": False}, headers=e)
    assert job.status_code == 200 and jobs.drain() == 1
    m = client.post(f"{BASE}/pairs/p1/merge", headers=r)
    assert m.status_code == 200 and m.json()["actor"] == "reviewer1"
    assert client.post(f"{BASE}/merges/{m.json()['id']}/undo", headers=r).status_code == 200
    with session_scope() as s:
        assert s.get(ResolutionPair, "p1").decided_by == "reviewer1"
        actions = set(s.scalars(select(AuditEvent.action).where(AuditEvent.workspace_id == WS)))
        assert {"resolution.scan_queued", "resolution.scan", "resolution.merge", "resolution.undo"} <= actions


# ── graph store helpers added for this module ────────────────────────────────

def test_graph_store_edges_of_and_replace(client):
    setup_ws()
    store = get_graph_store()
    a, b = add(WS, "Bank", "A Bank", aliases=["AB"], props={"x": 1}), add(WS, "Bank", "B Bank")
    e1, e2, e3 = link(WS, a, "regulatedBy", b), link(WS, b, "regulatedBy", a), link(WS, a, "regulatedBy", a)
    assert [e.id for e in store.edges_of(WS, a)] == sorted([e1, e2, e3]) and len(store.edges_of(WS, b)) == 2
    assert store.edges_of(WS, "missing") == []
    slim = GraphNode(id=a, class_name="Bank", name="A Bank")
    assert store.replace_node(WS, slim) == slim and store.get_node(WS, a) == slim        # upsert could not remove these
    assert len(store.edges_of(WS, a)) == 3
    edge = GraphEdge(id=e1, source=a, target=b, relation="regulatedBy", confidence=0.1)
    assert store.replace_edge(WS, edge) == edge                    # upsert could not lower confidence or drop sources
    assert next(e for e in store.edges_of(WS, a) if e.id == e1) == edge
    # an edge whose other end vanished while the node is rewritten is skipped
    real = store.upsert_edge

    def picky(ws, e):
        if e.id == e2:
            raise KeyError("edge endpoints must exist")
        return real(ws, e)

    store.upsert_edge = picky
    try:
        store.replace_node(WS, slim)
    finally:
        del store.upsert_edge
    assert sorted(e.id for e in store.edges_of(WS, a)) == sorted([e1, e3])


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("GB_RESOLUTION_AUTO", "GB_RESOLUTION_REVIEW", "GB_RESOLUTION_MODEL_AUTOMERGE", "GB_RESOLUTION_MAX_BLOCK",
              "GB_RESOLUTION_MODEL_MAX_PAIRS", "GB_RESOLUTION_SCAN_LIMIT", "GB_RESOLUTION_MODEL_CONFIDENCE"):
        monkeypatch.delenv(k, raising=False)
    yield
