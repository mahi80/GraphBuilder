"""Existing RAG indexes -> graph: import (Azure AI Search, OpenSearch, JSONL), dedup, scope, context API, hybrid
retrieval, and the Cosmos DB Gremlin adapter (against a fake that speaks Cosmos' JSON shape)."""

import json
import re

import httpx
import pytest

from graphbuilder import jobs
from graphbuilder.db import ElementMention, ExternalChunk, session_scope
from graphbuilder.graph.base import GraphEdge, GraphNode, Hop, QueryPlan, Source, edge_id
from graphbuilder.rag import sources as srcmod
from graphbuilder.rag.importer import estimate, sync_source
from graphbuilder.rag.sources import SourcesFile
from graphbuilder.retrieval import bm25, rrf

from .conftest import DOC1

P1, P2, P3 = DOC1.split("\n\n")


def rows(ver, texts):
    return [{"chunk_id": f"{ver}-{i}", "content": t, "parent_id": f"topic-{i}", "url": f"https://docs/{ver}/{i}",
             "title": f"Topic {i}", "breadcrumb": ["Bank docs", "Regulation", f"Topic {i}"]} for i, t in enumerate(texts)]


# ── Azure AI Search ─────────────────────────────────────────────────────────

def azure_transport(data, seen):
    def handler(req):
        body = json.loads(req.content)
        seen.append(body)
        idx = req.url.path.split("/")[2]
        docs = sorted(data[idx], key=lambda d: d["chunk_id"])
        if "gt '" in body.get("filter", ""):
            last = body["filter"].split("gt '")[1].split("'")[0]
            docs = [d for d in docs if d["chunk_id"] > last]
        if "skip" in body:
            docs = docs[body["skip"]:]
        out = {"value": docs[: body["top"]]}
        if body.get("count"):
            out["@odata.count"] = len(data[idx])
        return httpx.Response(200, json=out)
    return httpx.MockTransport(handler)


def test_siemens_engineering_source_example_matches_config_schema():
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "config" / "rag-sources.siemens-engineering.example.yaml"
    cfg = srcmod.load_sources(path)
    assert len(cfg.indexes) == 1
    assert cfg.indexes[0].product == "NX"
    assert cfg.indexes[0].version == "2612"
    assert cfg.indexes[0].workspace == "siemens-nx"
    assert cfg.metadata is not None and cfg.metadata.topic is not None
    assert {r.relation for r in cfg.metadata.relations} >= {
        "belongsToProductLine", "documentedForRelease", "inChapter"
    }


def test_azure_import_pages_dedups_and_tracks_deletes(client, monkeypatch):
    client.post("/api/workspaces", json={"id": "tc", "name": "tc", "seed": "bfsi"})
    monkeypatch.setenv("GB_AZURE_SEARCH_KEY", "k")
    big = [f"Topic {i}: enable preference TC_{i} to load graphics." for i in range(2300)]
    data = {"tc-2406": rows("2406", big), "tc-2412": rows("2412", big[:2297] + ["changed a", "changed b", "changed c"])}
    seen = []
    http = httpx.Client(transport=azure_transport(data, seen))
    cfg = SourcesFile(endpoint="https://x.search.windows.net", order_by="chunk_id", indexes=[
        {"index": "tc-2406", "product": "PDM", "version": "2406", "workspace": "tc"},
        {"index": "tc-2412", "product": "PDM", "version": "2412", "workspace": "tc"}])
    a = sync_source("tc", cfg, cfg.indexes[0], "t", client=http)
    b = sync_source("tc", cfg, cfg.indexes[1], "t", client=http)
    assert a["new_chunks"] == 2300 and b["new_chunks"] == 3 and b["deduplicated"] == 2297
    assert any("gt '2406-" in x.get("filter", "") for x in seen)           # key-range paging past one page
    data["tc-2412"] = data["tc-2412"][:-5]
    again = sync_source("tc", cfg, cfg.indexes[1], "t", client=http)
    assert (again["unchanged"], again["gone"], again["new_chunks"]) == (2295, 5, 0)
    with session_scope() as s:
        e = estimate(s, "tc")
        row = s.query(ExternalChunk).filter_by(source="tc-2412", external_id="2412-7").one()
        assert (row.product, row.version, row.breadcrumb) == ("PDM", "2412", "Bank docs > Regulation > Topic 7")
    assert e["unique_chunks"] == 2300 and e["dedup_saving"] > 0.45   # gone rows excluded and e["est_hours"] > 0


def test_sync_reports_live_progress_with_total(client, monkeypatch):
    client.post("/api/workspaces", json={"id": "tc", "name": "tc", "seed": "bfsi"})
    monkeypatch.setenv("GB_AZURE_SEARCH_KEY", "k")
    data = {"tc-2412": rows("2412", [f"Topic {i}: preference TC_{i}." for i in range(1700)])}
    seen = []
    cfg = SourcesFile(endpoint="https://x.search.windows.net", order_by="chunk_id",
                      indexes=[{"index": "tc-2412", "product": "PDM", "version": "2412", "workspace": "tc"}])
    ticks = []
    sync_source("tc", cfg, cfg.indexes[0], "t", client=httpx.Client(transport=azure_transport(data, seen)),
                progress=ticks.append)
    assert sum(1 for b in seen if b.get("count")) == 1                 # total asked once, on the first page only
    assert all(t["total"] == 1700 for t in ticks) and len(ticks) >= 3
    assert [t["seen"] for t in ticks] == sorted(t["seen"] for t in ticks) and ticks[-1]["seen"] == 1700
    assert "rate_per_s" in ticks[-1] and ticks[-1]["eta_s"] == 0


def test_job_shows_live_counters(client, monkeypatch, tmp_path):
    from graphbuilder.db import Job
    from graphbuilder.jobs import _live

    with session_scope() as s:
        j = Job(workspace_id="w", kind="rag_sync", params={}, status="running")
        s.add(j)
        s.flush()
        jid = j.id
    _live(jid, {"seen": 500, "total": 2000, "new_chunks": 480})
    with session_scope() as s:
        j = s.get(Job, jid)
        assert j.progress == 0.25 and j.result["live"] and j.result["seen"] == 500


def test_azure_without_order_by_stops_at_skip_limit(monkeypatch):
    monkeypatch.setenv("GB_AZURE_SEARCH_KEY", "k")
    monkeypatch.setattr(srcmod, "SKIP_LIMIT", 2000)
    data = {"big": rows("v", [f"t{i}" for i in range(2500)])}
    cfg = SourcesFile(endpoint="https://x", indexes=[{"index": "big"}])
    with pytest.raises(ValueError, match="order_by"):
        list(srcmod.iter_records(cfg, cfg.indexes[0], client=httpx.Client(transport=azure_transport(data, []))))


def test_opensearch_search_after_paging():
    docs = [{"_id": f"d{i:04d}", "_source": {"chunk_id": f"c{i:04d}", "content": f"text {i}", "url": f"u{i}"}}
            for i in range(1500)]
    calls = []

    def handler(req):
        body = json.loads(req.content)
        calls.append(body)
        after = (body.get("search_after") or [""])[0]
        page = [d for d in docs if d["_source"]["chunk_id"] > after][: body["size"]]
        return httpx.Response(200, json={"hits": {"hits": [{**d, "sort": [d["_source"]["chunk_id"]]} for d in page]}})

    cfg = SourcesFile(order_by="chunk_id", opensearch={"endpoint": "https://os.example", "auth": "none"},
                      indexes=[{"opensearch_index": "cad-chunks", "product": "CAD", "version": "2406"}])
    recs = list(srcmod.iter_records(cfg, cfg.indexes[0], client=httpx.Client(transport=httpx.MockTransport(handler))))
    assert len(recs) == 1500 and recs[-1].external_id == "c1499" and recs[0].product == "CAD"
    assert calls[1]["search_after"] == ["c0999"] and calls[0]["sort"] == [{"chunk_id": "asc"}]


# ── end to end: import -> extract -> approve -> chatbot context ─────────────

def _build(client, tmp_path):
    client.post("/api/workspaces", json={"id": "bank", "name": "bank", "seed": "bfsi"})
    f1, f2 = tmp_path / "b2406.jsonl", tmp_path / "b2412.jsonl"
    f1.write_text("\n".join(json.dumps(r) for r in rows("2406", [P1, P2, P3])))
    f2.write_text("\n".join(json.dumps(r) for r in rows("2412", [P1, P2])))
    cfg = SourcesFile(indexes=[{"jsonl": str(f1), "name": "bank-2406", "product": "Bank", "version": "2406"},
                               {"jsonl": str(f2), "name": "bank-2412", "product": "Bank", "version": "2412"}])
    for src in cfg.indexes:
        sync_source("bank", cfg, src, "t")
    r = client.post("/api/workspaces/bank/rag/extract", json={"latest_only": False}).json()
    assert r["chunks"] == 3                                   # P1, P2 shared by both versions -> extracted once
    jobs.drain()
    assert client.post("/api/workspaces/bank/rag/extract", json={}).json()["chunks"] == 0   # resumable: nothing left
    items = client.get("/api/workspaces/bank/candidates", params={"limit": 500}).json()["items"]
    client.post("/api/workspaces/bank/candidates/bulk",
                json={"ids": [c["id"] for c in items if not c["errors"]], "action": "approve"})
    return cfg


def test_context_from_chunks_question_and_scope(client, tmp_path):
    _build(client, tmp_path)
    with session_scope() as s:   # every mention recorded, not just the first chunk per entity
        assert s.query(ElementMention).count() >= 6
    r = client.post("/api/workspaces/bank/graph/context",
                    json={"chunk_ids": ["bank-2406:2406-0"], "index_search": False}).json()
    texts = [f["text"] for f in r["facts"]]
    assert any("regulatedBy" in t for t in texts)
    reg = next(f for f in r["facts"] if f["relation"] == "regulatedBy")
    assert reg["applies_to"] == ["Bank 2406", "Bank 2412"]                 # deduped chunk -> both versions
    assert {c["chunk_id"] for c in reg["chunks"]} >= {"2406-0", "2412-0"}
    # graph -> chunk expansion: the Regalia chunk supports a neighbouring fact and is returned for fetching
    assert any(c["chunk_id"].endswith("-1") and "graph" in c["reasons"] for c in r["chunks"])
    assert all(c["chunk_id"] != "2406-0" for c in r["chunks"])            # never echo the chatbot's own chunk
    assert r["prompt"].startswith("Verified facts") and "[F1]" in r["prompt"]

    q = client.post("/api/workspaces/bank/graph/context",
                    json={"question": "Who regulates HDFC Bank?", "index_search": False}).json()
    assert q["entities"] and any(f["relation"] == "regulatedBy" for f in q["facts"])

    # Master Direction is only documented in 2406: strict 2412 scope drops it, 2406 keeps it
    md = {"question": "Master Direction on Credit Cards", "index_search": False, "strict_scope": True}
    v12 = client.post("/api/workspaces/bank/graph/context", json={**md, "version": "2412"}).json()
    v06 = client.post("/api/workspaces/bank/graph/context", json={**md, "version": "2406"}).json()
    assert not any(f["relation"] == "issuedBy" for f in v12["facts"])
    assert any(f["relation"] == "issuedBy" for f in v06["facts"])


def test_graph_retrieve_endpoint_never_queries_document_indexes(client, tmp_path):
    _build(client, tmp_path)
    # Even if a caller accidentally sends index_search=true, this integration endpoint is graph-only.
    r = client.post("/api/workspaces/bank/graph/retrieve", json={
        "question": "Who regulates HDFC Bank?",
        "index_search": True,
        "strict_scope": True,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stats"]["retrieval_mode"] == "graph_only"
    assert body["stats"]["index_search"] is False
    assert body["stats"]["index_hits"] == 0
    assert body["facts"]
    fact = next(f for f in body["facts"] if f["relation"] == "regulatedBy")
    assert fact["chunks"] and fact["chunks"][0]["chunk_id"]


def test_context_fuses_index_vector_hits_with_graph(client, tmp_path):
    from graphbuilder.db import get_engine
    from graphbuilder.graph import get_graph_store
    from graphbuilder.llm import get_llm
    from graphbuilder.rag.context import ContextRequest, graph_context

    _build(client, tmp_path)
    get_engine()

    def searcher(s, ws, llm, req):      # stands in for the index's own hybrid (BM25 + vector) search
        return [("bank-2412", "2412-1", 3.2), ("bank-2406", "2406-2", 1.1)]

    with session_scope() as s:
        r = graph_context(s, get_graph_store(), get_llm(), "bank",
                          ContextRequest(question="premium card offers", max_chunks=10), searcher=searcher)
    by_id = {c.chunk_id: c for c in r.chunks}
    for cid in ("2412-1", "2406-2"):                       # found by vector search AND graph -> fused to the top
        assert set(by_id[cid].reasons) == {"index", "graph"}
    assert {c.chunk_id for c in r.chunks[:2]} == {"2412-1", "2406-2"}
    assert any(f.relation == "offers" for f in r.facts)       # vector hit seeded the graph walk
    assert r.stats["index_hits"] == 2


def test_multi_workspace_context(client, tmp_path):
    _build(client, tmp_path)
    client.post("/api/workspaces", json={"id": "empty", "name": "empty", "seed": "bfsi"})
    r = client.post("/api/rag/context", json={"workspaces": ["bank", "empty"], "question": "HDFC Bank regulator",
                                              "index_search": False}).json()
    assert r["facts"] and set(r["stats"]) == {"bank", "empty"}
    assert client.post("/api/rag/context", json={"workspaces": ["nope"], "question": "x"}).status_code == 404


def test_bm25_and_rrf():
    sc = bm25(["viewer3d", "graphics"], {"a": ["viewer3d", "graphics", "load"], "b": ["graphics"], "c": ["other"]})
    assert sc["a"] > sc["b"] and "c" not in sc
    fused = rrf([["a", "b"], ["b", "c"]])
    assert max(fused, key=fused.get) == "b"


# ── Cosmos DB for Apache Gremlin adapter ────────────────────────────────────

class FakeCosmos:
    """Executes exactly the parameterized script shapes the adapter emits, returning Cosmos' JSON shape."""

    def __init__(self):
        self.v, self.e, self.scripts, self.pk_reads = {}, {}, [], 0

    def __call__(self, graph, script, b):
        from graphbuilder.graph.cosmos_gremlin import bucket

        self.scripts.append((graph, script, b))
        for idv, pkv in re.findall(r"g\.V\((\w+)\)\.has\('pk', (\w+)\)", script):   # single-partition lookups
            assert b[pkv] == bucket(b[idv]), "partition key must be the bucket of the vertex id"
            v = self.v.get(b[idv])
            assert v is None or v["properties"]["pk"][0]["value"] == b[pkv]
            self.pk_reads += 1
        script = re.sub(r"\.has\('pk', \w+\)", "", script)
        assert not re.search(r"'(n_|e_)[0-9a-f]", script), "values must be bindings, never inlined"
        sets = re.findall(r"\.property\('([^']+)', (\w+)\)", script)
        if script.startswith("g.addV("):
            props = {k: [{"id": "p", "value": b[var]}] for k, var in sets if k not in ("id",)}
            self.v[b["vid"]] = {"id": b["vid"], "label": b["lbl"], "type": "vertex", "properties": props}
            return []
        if ".addE(" in script:
            if b["s"] not in self.v or b["t"] not in self.v:
                return []
            props = {k: b[var] for k, var in sets if k != "id"}
            self.e[b["eid"]] = {"id": b["eid"], "label": b["rel"], "type": "edge", "outV": b["s"], "inV": b["t"],
                                "properties": props}
            return []
        if script.startswith("g.E(eid)"):
            e = self.e.get(b["eid"])
            if script.endswith(".drop()"):
                self.e.pop(b["eid"], None)
                return []
            if e and sets:
                e["properties"].update({k: b[var] for k, var in sets})
            return [e] if e else []
        if script.startswith("g.V(vid)"):
            v = self.v.get(b["vid"])
            if v is None:
                return []
            if ".properties(" in script and script.endswith(".drop()"):
                for k in re.findall(r"'([^']+)'", script.split(".properties(")[1]):
                    v["properties"].pop(k, None)
            elif script.endswith(".drop()"):
                self.v.pop(b["vid"])
                self.e = {k: x for k, x in self.e.items() if b["vid"] not in (x["outV"], x["inV"])}
            else:
                for k, var in sets:
                    v["properties"][k] = [{"id": "p", "value": b[var]}]
            return []
        m = re.match(r"g\.V\(([^)]*)\)\.has\('_ws', ws\)(?:\.(outE|inE|bothE)\(([^)]*)\))?$", script)
        if m:
            ids = [b[x.strip()] for x in m.group(1).split(",") if x.strip()]
            if not m.group(2):
                return [self.v[i] for i in ids if i in self.v]
            rels = {b[x.strip()] for x in m.group(3).split(",") if x.strip()}
            out = []
            for e in self.e.values():
                if rels and e["label"] not in rels:
                    continue
                if (m.group(2) in ("outE", "bothE") and e["outV"] in ids) or \
                        (m.group(2) in ("inE", "bothE") and e["inV"] in ids):
                    out.append(e)
            return out
        if script.startswith("g.V().has('_ws', ws).group()"):
            c = {}
            for v in self.v.values():
                c[v["label"]] = c.get(v["label"], 0) + 1
            return [c]
        if script.startswith("g.E().has('_ws', ws).group()"):
            c = {}
            for e in self.e.values():
                c[e["label"]] = c.get(e["label"], 0) + 1
            return [c]
        if script.startswith("g.V().has('_ws', ws).limit(500).count()"):
            return [min(len(self.v), 500)]
        if script.startswith("g.V().has('_ws', ws).limit(500).drop()"):
            for k in list(self.v)[:500]:
                self.v.pop(k)
            self.e = {k: x for k, x in self.e.items() if x["outV"] in self.v and x["inV"] in self.v}
            return []
        if script.startswith("g.V().has('_ws', ws)"):
            vs = list(self.v.values())
            if "hasLabel(" in script:
                labels = {b[x.strip()] for x in script.split("hasLabel(")[1].split(")")[0].split(",")}
                vs = [v for v in vs if v["label"] in labels]
            return vs[: int(re.search(r"limit\((\d+)\)", script).group(1))]
        raise AssertionError(f"unexpected script: {script}")


def test_cosmos_gremlin_store_contract():
    from graphbuilder.graph.cosmos_gremlin import CosmosGremlinGraphStore, bucket

    fake = FakeCosmos()
    st = CosmosGremlinGraphStore("acct.gremlin.cosmos.azure.com", "key", "db", graphs={"tc": "pdm"},
                                 submit=fake)
    src = Source(candidate_id="c1", chunk_id="k1", evidence="e1", confidence=0.9)
    a = GraphNode(id="n_aaaa00000000000000000001", class_name="Task", name="Load Viewer3D graphics",
                  properties={"step_count": 4}, sources=[src])
    b = GraphNode(id="n_bbbb00000000000000000002", class_name="Product", name="PDM")
    st.upsert_node("tc", a)
    st.upsert_node("tc", b)
    st.upsert_node("tc", a.model_copy(update={"name": "Loading Viewer3D graphics", "sources": [
        Source(candidate_id="c2", evidence="e2")]}))
    got = st.get_node("tc", a.id)
    assert got.name == "Load Viewer3D graphics" and got.aliases == ["Loading Viewer3D graphics"]
    assert got.properties == {"step_count": 4} and [x.candidate_id for x in got.sources] == ["c1", "c2"]
    assert fake.v[a.id]["properties"]["pk"][0]["value"] == bucket(a.id)          # partition key set on addV
    assert all(g == "pdm" for g, _, _ in fake.scripts)                   # workspace -> graph container
    e = GraphEdge(id=edge_id("tc", a.id, "performedIn", b.id), source=a.id, target=b.id, relation="performedIn",
                  confidence=0.8, sources=[src])
    st.upsert_edge("tc", e)
    st.upsert_edge("tc", e.model_copy(update={"confidence": 0.95, "sources": [Source(candidate_id="c9")]}))
    sub = st.neighborhood("tc", [a.id])
    assert {n.id for n in sub.nodes} == {a.id, b.id} and sub.edges[0].confidence == 0.95
    assert len(sub.edges[0].sources) == 2
    plan = st.execute_plan("tc", QueryPlan(start_classes=["Task"], hops=[Hop(relation="performedIn")]))
    assert plan.result_ids == [b.id]
    with pytest.raises(KeyError):
        st.upsert_edge("tc", GraphEdge(id="e_x", source=a.id, target="n_missing", relation="r"))
    assert st.stats("tc") == {"nodes": 2, "edges": 1, "by_class": {"Task": 1, "Product": 1},
                              "by_relation": {"performedIn": 1}}
    res = st.bulk_upsert("tc", [GraphNode(id=f"n_{i:04x}000000000000000000", class_name="Task", name=f"t{i}")
                                for i in range(20)], [])
    assert res["nodes"] == 20 and st.stats("tc")["nodes"] == 22
    assert st.delete_edge("tc", e.id) and st.delete_node("tc", a.id) and not st.delete_node("tc", a.id)
    st.clear("tc")
    assert st.stats("tc")["nodes"] == 0
    assert fake.pk_reads > 0                                                    # single-vertex ops hit one partition


def test_cosmos_upsert_many_and_pk_lookups_switch():
    from graphbuilder.graph.cosmos_gremlin import CosmosGremlinGraphStore

    fake = FakeCosmos()
    st = CosmosGremlinGraphStore("h", "k", "db", submit=fake, concurrency=4)
    nodes = [GraphNode(id=f"n_{i:04x}000000000000000000", class_name="Task", name=f"t{i}") for i in range(10)]
    edges = [GraphEdge(id=f"e_{i:04x}", source=nodes[i].id, target=nodes[i + 1].id, relation="next")
             for i in range(9)]
    edges.append(GraphEdge(id="e_bad", source=nodes[0].id, target="n_ffff000000000000missing", relation="next"))
    written, errors = st.upsert_many("ws", nodes, edges)
    assert set(written) == {n.id for n in nodes} and errors == {"e_bad": "edge endpoints must exist"}
    assert st.stats("ws") == {"nodes": 10, "edges": 9, "by_class": {"Task": 10}, "by_relation": {"next": 9}}

    off = FakeCosmos()
    st2 = CosmosGremlinGraphStore("h", "k", "db", submit=off, pk_lookups=False)
    st2.upsert_node("ws", nodes[0])
    st2.upsert_node("ws", nodes[0].model_copy(update={"aliases": ["x"]}))
    assert off.pk_reads == 0 and not any("has('pk'" in s for _, s, _ in off.scripts)
    with pytest.raises(ValueError):
        CosmosGremlinGraphStore("h", "k", "db", partition_key="pk; drop", submit=off)


def test_cosmos_retries_throttling():
    from graphbuilder.graph.cosmos_gremlin import CosmosGremlinGraphStore

    class Throttled(Exception):
        status_attributes = {"x-ms-status-code": 429, "x-ms-retry-after-ms": "5"}

    calls = {"n": 0}

    def submit(graph, script, b):
        calls["n"] += 1
        if calls["n"] < 3:
            raise Throttled("Request rate is large")
        return []

    st = CosmosGremlinGraphStore("h", "k", "db", submit=submit)
    assert st.get_nodes("ws", ["n_1"]) == [] and calls["n"] == 3


# ── fusion weights, reranker, evaluation ────────────────────────────────────

def _ctx(req_kw, searcher, monkeypatch=None):
    from graphbuilder.graph import get_graph_store
    from graphbuilder.llm import get_llm
    from graphbuilder.rag.context import ContextRequest, graph_context

    with session_scope() as s:
        return graph_context(s, get_graph_store(), get_llm(), "bank", ContextRequest(**req_kw), searcher=searcher)


def only_index(s, ws, llm, req):
    return [("bank-2406", "2406-2", 2.0)]          # Master Direction chunk: an index-only hit for this question


def regalia_hit(s, ws, llm, req):
    return [("bank-2412", "2412-1", 2.0)]          # supports only one graph fact -> low in the graph's own order


def test_fusion_weights_change_the_order(client, tmp_path):
    _build(client, tmp_path)
    q = {"question": "Who regulates HDFC Bank?", "max_chunks": 10}
    idx_heavy = _ctx({**q, "index_weight": 5.0, "graph_weight": 0.1}, regalia_hit)
    graph_heavy = _ctx({**q, "index_weight": 0.1, "graph_weight": 5.0}, regalia_hit)
    assert idx_heavy.chunks[0].chunk_id == "2412-1"
    assert graph_heavy.chunks[0].chunk_id != "2412-1"
    no_graph = _ctx({**q, "use_graph_chunks": False}, regalia_hit)
    assert [c.chunk_id for c in no_graph.chunks] == ["2412-1"]


def test_reranker_reorders_and_falls_back(client, tmp_path, monkeypatch):
    from graphbuilder.config import get_settings
    from graphbuilder.rag import rerank as rr

    _build(client, tmp_path)
    st = get_settings()
    monkeypatch.setattr(st, "rerank_url", "http://reranker/v1")
    monkeypatch.setattr(st, "rerank_model", "bge-reranker-v2-m3")
    seen = {}

    def handler(req):
        body = json.loads(req.content)
        seen.update(body)
        # prefer the document that mentions Regalia
        scores = [0.9 if "Regalia" in d else 0.1 for d in body["documents"]]
        return httpx.Response(200, json={"results": [{"index": i, "relevance_score": sc} for i, sc in enumerate(scores)]})

    real = rr.rerank
    monkeypatch.setattr(rr, "rerank", lambda q, docs, **kw: real(q, docs, client=httpx.Client(
        transport=httpx.MockTransport(handler)), **kw))
    r = _ctx({"question": "premium card", "max_chunks": 10}, only_index)
    assert seen["model"] == "bge-reranker-v2-m3" and seen["query"] == "premium card"
    assert "reranked" in r.chunks[0].reasons and r.chunks[0].chunk_id.endswith("-1")   # the Regalia chunk
    monkeypatch.setattr(rr, "rerank", lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("down")))
    r2 = _ctx({"question": "premium card", "max_chunks": 10}, only_index)
    assert r2.chunks and all("reranked" not in c.reasons for c in r2.chunks)


def test_eval_scores_modes_and_picks_best(client, tmp_path):
    from graphbuilder.graph import get_graph_store
    from graphbuilder.llm import get_llm
    from graphbuilder.rag.evaluate import EvalItem, run_eval, score

    assert score([("a:1", "1"), ("a:2", "2")], {"a:2"}, 2) == {"recall": 1.0, "mrr": 0.5, "ndcg": pytest.approx(0.6309, 1e-3)}
    _build(client, tmp_path)
    items = [EvalItem(question="Who regulates HDFC Bank?", relevant=["bank-2406:2406-0"]),
             EvalItem(question="Which card does HDFC Bank offer?", relevant=["2406-1", "2412-1"])]
    with session_scope() as s:
        res = run_eval(s, get_graph_store(), get_llm(), "bank", items, k=5, searcher=only_index, sweep=[0.5, 2.0])
    r = res["results"]
    assert set(r) >= {"index", "graph", "fused", "fused g=0.5", "fused g=2.0"}
    assert r["index"]["recall"] == 0.0                      # the index stand-in only ever returns the wrong chunk
    assert r["graph"]["recall"] > 0 and r["fused"]["recall"] >= r["index"]["recall"]
    assert res["best"].startswith("fused")
    cli_res = client.post("/api/workspaces/bank/rag/eval", json={"items": [i.model_dump() for i in items], "k": 5})
    assert cli_res.status_code == 200 and "results" in cli_res.json()
