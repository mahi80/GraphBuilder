"""Retrieval only: scope detection, hybrid search per index, graph fusion, parent grouping and sibling windows,
Azure request shape (filters, own vectors, semantic ranker, parent fallback), API, and retrieval eval metrics."""

import json

import httpx
import pytest

from graphbuilder.db import session_scope
from graphbuilder.graph import get_graph_store
from graphbuilder.rag.evaluate import EvalItem, parent_score, run_retrieve_eval
from graphbuilder.rag.importer import sync_source
from graphbuilder.rag.retrieve import RetrieveError, RetrieveRequest, natural_key, resolve_scope, retrieve
from graphbuilder.rag.sources import SourcesFile

FIELDS = {"id": "chunk_id", "text": "content", "parent": "parents", "url": "url", "title": "title",
          "breadcrumb": ["book_title", "chapter_title", "title"], "product": "product", "version": "version"}
META = {
    "entities": [{"field": "application", "class": "Application"}, {"field": "command_context", "class": "Command"},
                 {"field": "product", "class": "Product"}],
    "topic": {"id": "parents", "name": "title", "type": "topic_type"},
    "relations": [{"from": "command_context", "relation": "availableIn", "to": "application"},
                  {"from": "topic", "relation": "usesCommand", "to": "command_context"},
                  {"from": "application", "relation": "partOf", "to": "product"}],
    "skip_if": {"access": ["internal"]},
}


def doc(cid, parent, title, text, cmd, version="2027", book="Part Modeling Guide", access="public"):
    return {"chunk_id": cid, "parents": parent, "title": title, "content": text, "topic_type": "task",
            "book_title": book, "chapter_title": "Features", "url": f"https://docs/mcad/{version}/{parent}",
            "application": ["Part"], "command_context": cmd, "product": "Acme MCAD", "version": version,
            "access": access}


MCAD27 = [
    doc("h_1", "t-hole", "Create a hole", "Choose Home tab, Solids group, Hole command.", "Hole"),
    doc("h_2", "t-hole", "Create a hole", "Click the cylindrical face where the hole goes.", "Hole"),
    doc("h_3", "t-hole", "Create a hole", "Set the hole diameter and depth.", "Hole"),
    doc("h_4", "t-hole", "Create a hole", "Choose a thread type if needed.", "Hole"),
    doc("h_5", "t-hole", "Create a hole", "Click Finish to place the hole feature.", "Hole"),
    doc("e_1", "t-ext", "Extrude a profile", "Extrude adds material along a direction.", "Extrude"),
    doc("x_1", "t-int", "Internal hole notes", "Internal hole debugging notes.", "Debug", access="internal"),
]
MCAD26 = [doc("h_1", "t-hole", "Create a hole", "Hole command in the 2026 release, click a face.", "Hole",
            version="2026")]
PLM = [{"chunk_id": "plm_1", "parents": "t-bom", "title": "Load a BOM", "content": "Open the BOM in Part Modeling.",
       "topic_type": "task", "book_title": "Part Modeling", "chapter_title": "BOM", "url": "https://docs/plm/bom",
       "application": ["Part Modeling"], "command_context": "Load", "product": "Acme PLM", "version": "4.2"}]


def _cfg(tmp_path, **extra):
    files = {}
    for name, docs in (("mcad27", MCAD27), ("mcad26", MCAD26), ("plm", PLM)):
        f = tmp_path / f"{name}.jsonl"
        f.write_text("\n".join(json.dumps(d) for d in docs))
        files[name] = str(f)
    return SourcesFile(fields=FIELDS, metadata=META, aliases={"Acme PLM": ["PLM"], "Acme MCAD": ["MCAD"]}, indexes=[
        {"jsonl": files["mcad27"], "name": "mcad_2027", "product": "Acme MCAD", "version": "2027", "workspace": "mcad"},
        {"jsonl": files["mcad26"], "name": "mcad_2026", "product": "Acme MCAD", "version": "2026", "workspace": "mcad"},
        {"jsonl": files["plm"], "name": "plm_4_2", "product": "Acme PLM", "version": "4.2", "workspace": "plm"},
    ], **extra)


def test_natural_version_order():
    assert sorted(["4.2", "4.0", "v14.10", "v14.2"], key=natural_key)[:2] == ["4.0", "4.2"]
    assert natural_key("v14.2") < natural_key("v14.10")
    assert sorted(["h_10", "h_2", "h_1"], key=natural_key) == ["h_1", "h_2", "h_10"]


def test_scope_detection(tmp_path):
    cfg = _cfg(tmp_path)
    s = resolve_scope(cfg, "How do I create a hole in Acme MCAD?")
    assert [t.index for t in s.targets] == ["mcad_2027"] and "latest" in s.notes[0]      # no version -> latest
    s = resolve_scope(cfg, "hole command in MCAD 2026")
    assert [t.index for t in s.targets] == ["mcad_2026"] and s.detected["version"] == ["2026"]
    s = resolve_scope(cfg, "what changed for holes between Acme MCAD 2026 and 2027")
    assert {t.index for t in s.targets} == {"mcad_2026", "mcad_2027"}                         # version comparison
    s = resolve_scope(cfg, "load a BOM in PLM and place a hole in Acme MCAD")
    assert {t.index for t in s.targets} == {"plm_4_2", "mcad_2027"}                         # cross-product
    s = resolve_scope(cfg, "how do I place a hole?")
    assert s.ambiguous and not s.targets and set(s.candidates) == {"Acme MCAD", "Acme PLM"}
    s = resolve_scope(cfg, "anything", product="acme mcad", version="2030")              # not indexed -> older
    assert [t.version for t in s.targets] == ["2027"] and "not indexed" in s.notes[0]
    with pytest.raises(RetrieveError):
        resolve_scope(cfg, "x", product="Acme CAD")
    assert [t.index for t in resolve_scope(cfg, "x", indexes=["plm_4_2"]).targets] == ["plm_4_2"]


def test_retrieve_groups_by_parent_with_window_and_graph(client, tmp_path):
    cfg = _cfg(tmp_path)
    for name, ws in (("mcad_2027", "mcad"), ("mcad_2026", "mcad")):
        client.post("/api/workspaces", json={"id": ws, "name": ws})
        sync_source(ws, cfg, cfg.get(name), "t")
    req = RetrieveRequest(question="diameter and depth", product="Acme MCAD", k=5, window=1, whole_topic_max=2)
    with session_scope() as s:
        r = retrieve(cfg, req, session=s, store=get_graph_store(), llm=None)
    assert [t.index for t in r.scope.targets] == ["mcad_2027"]
    top = r.results[0]
    assert top.parent_id == "t-hole" and top.index == "mcad_2027" and top.version == "2027"
    assert "h_3" in top.hit_chunk_ids                                     # the diameter chunk matched
    assert top.chunk_ids == sorted(top.chunk_ids, key=natural_key)        # chunk order inside the parent
    assert top.chunk_ids == ["h_2", "h_3", "h_4"] and top.hit_chunk_ids == ["h_3"]   # hit +- 1 neighbour
    assert top.breadcrumb == "Part Modeling Guide > Features > Create a hole"
    assert top.url == "https://docs/mcad/2027/t-hole" and "diameter" in top.text
    assert top.reasons == ["graph", "index"]                              # also supports graph facts
    assert any("Hole" in f for f in top.facts)                            # metadata graph fact on the hit chunk
    assert all(x.index == "mcad_2027" for x in r.results)                   # strict scope: no 2026 chunks
    assert not any("x_1" in x.chunk_ids for x in r.results)               # access: internal never returned
    assert len({x.parent_id for x in r.results}) == len(r.results)        # one result per parent
    assert r.stats["compare"]["both"]["candidates"] > 0                  # graph confirms index hits (agreement)

    whole = RetrieveRequest(question="Acme MCAD hole diameter", whole_topic_max=10)
    with session_scope() as s:
        r2 = retrieve(cfg, whole, session=s, store=get_graph_store(), llm=None)
    assert r2.results[0].chunk_ids == ["h_1", "h_2", "h_3", "h_4", "h_5"]  # short topic -> whole topic

    nog = RetrieveRequest(question="Acme MCAD hole diameter", use_graph=False)
    r3 = retrieve(cfg, nog)                                               # no DB / graph: index only
    assert r3.results and all(x.reasons == ["index"] for x in r3.results) and not r3.results[0].facts


def test_retrieve_api_scope_and_ambiguity(client, tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr("graphbuilder.api_rag._cfg", lambda: cfg)
    r = client.post("/api/rag/retrieve", json={"question": "Open the BOM", "product": "PLM"})
    assert r.status_code == 200
    body = r.json()
    assert body["scope"]["targets"][0]["index"] == "plm_4_2" and body["results"][0]["chunk_ids"] == ["plm_1"]
    assert "workspace plm not built yet" in " ".join(body["stats"]["notes"])
    amb = client.post("/api/rag/retrieve", json={"question": "how do I place a hole"}).json()
    assert amb["scope"]["ambiguous"] and amb["results"] == []
    assert client.post("/api/rag/retrieve", json={"question": "x", "product": "Acme CAD"}).status_code == 400
    sc = client.get("/api/rag/scope", params={"question": "hole in MCAD 2026"}).json()
    assert sc["targets"][0]["index"] == "mcad_2026"


def _azure_handler(seen, parent_filterable=True):
    docs = [doc("a_1", "p1", "Create a hole", "Hole command step one.", "Hole"),
            doc("a_2", "p1", "Create a hole", "Hole diameter step two.", "Hole"),
            doc("a_3", "p1", "Create a hole", "Finish step three.", "Hole"),
            doc("i_1", "p9", "Internal", "Internal hole notes.", "Debug", access="internal")]

    def handler(request: httpx.Request):
        body = json.loads(request.content)
        seen.append(body)
        flt = body.get("filter", "")
        if "parents eq" in flt:
            if not parent_filterable:
                return httpx.Response(400, json={"error": {"message": "parents is not filterable"}})
            return httpx.Response(200, json={"value": [docs[2], docs[0], docs[1]]})
        if "search.in(chunk_id" in flt:
            ids = flt.split("search.in(chunk_id, '")[1].split("'")[0].split("|")
            return httpx.Response(200, json={"value": [d for d in docs if d["chunk_id"] in ids]})
        return httpx.Response(200, json={"value": [{**docs[1], "@search.rerankerScore": 3.1},
                                                   {**docs[3], "@search.rerankerScore": 2.9}]})
    return handler


def _azure_cfg(**over):
    return SourcesFile(endpoint="https://svc.search.windows.net", fields=FIELDS, metadata=META,
                       query_filter="access ne 'internal'", indexes=[{
                           "index": "techdocs_acme_mcad_2027", "product": "Acme MCAD", "version": "2027",
                           "workspace": "mcad", "vector_field": "embedding", "semantic_config": "sem", **over}])


def test_azure_request_shape(monkeypatch):
    monkeypatch.setenv("GB_AZURE_SEARCH_KEY", "k")
    seen: list[dict] = []
    client = httpx.Client(transport=httpx.MockTransport(_azure_handler(seen)))

    class Emb:
        def embed(self, texts):
            return [[0.1, 0.2, 0.3]]

    r = retrieve(_azure_cfg(), RetrieveRequest(question="hole diameter", use_graph=False, window=0,
                                                 whole_topic_max=0), llm=Emb(), client=client)
    q = seen[0]
    assert q["vectorQueries"] == [{"k": 50, "fields": "embedding", "kind": "vector", "vector": [0.1, 0.2, 0.3]}]
    assert q["vectorFilterMode"] == "preFilter" and q["queryType"] == "semantic" and q["top"] == 50
    assert "embedding" not in q["select"].split(",") and "access" in q["select"].split(",")
    assert "(access ne 'internal')" in q["filter"] and "(product eq 'Acme MCAD')" in q["filter"]
    assert "(version eq '2027')" in q["filter"]
    assert len(r.results) == 1 and r.results[0].chunk_ids == ["a_2"]      # window 0; internal doc dropped
    assert seen[1]["filter"].endswith("(parents eq 'p1')")                 # sibling fetch, scope filters kept


def test_azure_parent_not_filterable_falls_back_to_import_map(client, monkeypatch):
    from graphbuilder.db import ExternalChunk, Workspace

    monkeypatch.setenv("GB_AZURE_SEARCH_KEY", "k")
    with session_scope() as s:
        s.add(Workspace(id="mcad", name="mcad", created_by="t"))
        for cid in ("a_1", "a_2", "a_3"):
            s.add(ExternalChunk(workspace_id="mcad", source="techdocs_acme_mcad_2027", external_id=cid, parent_id="p1",
                                content_sha=cid, product="Acme MCAD", version="2027"))
    seen: list[dict] = []
    client_ = httpx.Client(transport=httpx.MockTransport(_azure_handler(seen, parent_filterable=False)))
    with session_scope() as s:
        r = retrieve(_azure_cfg(), RetrieveRequest(question="hole diameter", use_graph=False, whole_topic_max=5),
                     session=s, client=client_)
    assert r.results[0].chunk_ids == ["a_1", "a_2", "a_3"]
    assert any("search.in(chunk_id" in b.get("filter", "") for b in seen)


def test_retrieve_eval_parent_metrics(client, tmp_path):
    assert parent_score(["a", "b", "a"], {"b"}, 2) == {"parent_recall": 1.0, "parent_mrr": 0.5}
    cfg = _cfg(tmp_path)
    client.post("/api/workspaces", json={"id": "mcad", "name": "mcad"})
    sync_source("mcad", cfg, cfg.get("mcad_2027"), "t")
    items = [EvalItem(question="hole diameter", product="Acme MCAD", version="2027", relevant=["mcad_2027:h_3"]),
             EvalItem(question="extrude material", product="Acme MCAD", relevant=["e_1"])]
    with session_scope() as s:
        res = run_retrieve_eval(s, get_graph_store(), None, cfg, items, k=3)
    m = res["results"]
    assert res["questions"] == 2 and m["recall"] == 1.0 and m["mrr"] == 1.0
    assert m["parent_recall"] == 1.0 and m["parent_mrr"] == 1.0


def test_cohere_rerank_judges_index_and_graph_chunks(client, tmp_path, monkeypatch):
    import graphbuilder.rag.rerank as rr

    cfg = _cfg(tmp_path)
    client.post("/api/workspaces", json={"id": "mcad", "name": "mcad"})
    sync_source("mcad", cfg, cfg.get("mcad_2027"), "t")
    seen = {}

    def fake_rerank(query, documents, **kw):              # Cohere /rerank: prefers the extrude chunk
        seen["query"], seen["docs"] = query, documents
        return sorted(((i, 0.9 if "Extrude adds" in d else 0.1) for i, d in enumerate(documents)), key=lambda t: -t[1])

    monkeypatch.setattr(rr, "enabled", lambda: True)
    monkeypatch.setattr(rr, "rerank", fake_rerank)
    req = RetrieveRequest(question="hole diameter or extrude", product="Acme MCAD", rerank="cohere")
    with session_scope() as s:
        r = retrieve(cfg, req, session=s, store=get_graph_store(), llm=None)
    assert seen["query"] == "hole diameter or extrude"
    assert any(d.startswith("Part Modeling Guide > Features >") for d in seen["docs"])   # breadcrumb + text
    assert r.results[0].parent_id == "t-ext" and r.results[0].rerank_score == 0.9      # judge reordered
    assert r.results[0].score == 0.9 and r.results[0].fused_score > 0
    assert r.stats["rerank"] == "cohere" and r.stats["reranked"] > 0
    cmp = r.stats["compare"]
    assert set(cmp) == {"index_only", "graph_only", "both"}
    assert sum(v["candidates"] for v in cmp.values()) >= 2 and sum(v["in_results"] for v in cmp.values()) >= 2
    assert any(v["avg_rerank"] is not None for v in cmp.values())

    def boom(*a, **kw):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(rr, "rerank", boom)
    with session_scope() as s:
        r2 = retrieve(cfg, req, session=s, store=get_graph_store(), llm=None)
    assert r2.results and r2.results[0].rerank_score is None                          # fused order kept
    assert any("fused order kept" in n for n in r2.stats["notes"])

    monkeypatch.setattr(rr, "enabled", lambda: False)
    r3 = retrieve(cfg, req)
    assert any("GB_RERANK_URL" in n for n in r3.stats["notes"])


def test_azure_semantic_rerank_over_merged_ids(monkeypatch):
    monkeypatch.setenv("GB_AZURE_SEARCH_KEY", "k")
    seen: list[dict] = []
    docs = [doc("a_1", "p1", "Create a hole", "Hole command step one.", "Hole"),
            doc("b_1", "p2", "Hole table", "Hole table lists every hole.", "Hole Table")]

    def handler(request: httpx.Request):
        body = json.loads(request.content)
        seen.append(body)
        if body.get("semanticQuery"):                     # the judge: scores both on one 0-4 scale
            return httpx.Response(200, json={"value": [{**docs[1], "@search.rerankerScore": 3.4},
                                                       {**docs[0], "@search.rerankerScore": 1.2}]})
        if "parents eq" in body.get("filter", ""):
            pid = body["filter"].split("parents eq '")[1].split("'")[0]
            return httpx.Response(200, json={"value": [d for d in docs if d["parents"] == pid]})
        return httpx.Response(200, json={"value": [{**docs[0], "@search.rerankerScore": 3.0},
                                                   {**docs[1], "@search.rerankerScore": 2.0}]})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    r = retrieve(_azure_cfg(), RetrieveRequest(question="hole table", use_graph=False, rerank="semantic"),
                 client=client)
    judge = next(b for b in seen if b.get("semanticQuery"))
    assert judge["search"] == "*" and judge["queryType"] == "semantic" and judge["semanticConfiguration"] == "sem"
    assert "search.in(chunk_id, 'a_1|b_1', '|')" in judge["filter"] and "(access ne 'internal')" in judge["filter"]
    assert [x.parent_id for x in r.results] == ["p2", "p1"] and r.results[0].rerank_score == 3.4


def test_foundry_rerank_endpoint_and_auto_judge(client, tmp_path, monkeypatch):
    import graphbuilder.rag.rerank as rr

    assert rr.rerank_endpoint("https://cohere-rr.eastus2.models.ai.azure.com") == \
        "https://cohere-rr.eastus2.models.ai.azure.com/v2/rerank"                  # Foundry Target URL
    assert rr.rerank_endpoint("https://api.cohere.com/v2/") == "https://api.cohere.com/v2/rerank"
    assert rr.rerank_endpoint("http://vllm:8000/v1") == "http://vllm:8000/v1/rerank"
    assert rr.rerank_endpoint("https://x/v2/rerank") == "https://x/v2/rerank"

    cfg = _cfg(tmp_path)
    req = RetrieveRequest(question="hole diameter", product="Acme MCAD")       # rerank not given -> auto
    assert retrieve(cfg, req).stats["rerank"] == "off"                          # nothing configured
    monkeypatch.setattr(rr, "enabled", lambda: True)
    monkeypatch.setattr(rr, "rerank", lambda q, docs, **kw: [(i, 1.0 - i / 100) for i in range(len(docs))])
    r = retrieve(cfg, req)
    assert r.stats["rerank"] == "cohere" and r.results[0].rerank_score is not None   # Cohere is the judge


def test_api_contract_for_existing_pipeline(client, tmp_path, monkeypatch):
    """The caller's own names (query, top_k) and extra filters; filters can never widen the scope."""
    from graphbuilder.rag.retrieve import check_odata, odata_filters

    assert odata_filters({"lang": "en"}) == ["lang eq 'en'"]
    assert odata_filters({"access": ["public", "customer"]}) == ["search.in(access, 'public|customer', '|')"]
    assert odata_filters({"application/any": ["Part"]}) == ["application/any(x: search.in(x, 'Part', '|'))"]
    assert odata_filters({"released": True}) == ["released eq true"]
    assert odata_filters({"title": "O'Brien"}) == ["title eq 'O''Brien'"]
    with pytest.raises(RetrieveError):
        odata_filters({"lang) or (true": "x"})
    with pytest.raises(RetrieveError):
        check_odata("lang eq 'en') or (version eq '2026'")         # would escape the AND with the scope

    cfg = _cfg(tmp_path)
    monkeypatch.setattr("graphbuilder.api_rag._cfg", lambda: cfg)
    body = {"query": "hole", "product": "Acme MCAD", "version": "2027", "top_k": 2, "use_graph": False,
            "filters": {"title": "Extrude a profile"}}
    r = client.post("/api/rag/retrieve", json=body).json()
    assert [x["parent_id"] for x in r["results"]] == []              # 'hole' never appears in the extrude topic
    body["query"], body["filters"] = "extrude material", {"title": ["Extrude a profile", "Nope"]}
    r = client.post("/api/rag/retrieve", json=body).json()
    assert [x["parent_id"] for x in r["results"]] == ["t-ext"]
    bad = client.post("/api/rag/retrieve", json={**body, "filter": "a eq 'x') or (b eq 'y'"})
    assert bad.status_code == 422


def test_azure_extra_filters_are_anded_with_scope(monkeypatch):
    monkeypatch.setenv("GB_AZURE_SEARCH_KEY", "k")
    seen: list[dict] = []
    client = httpx.Client(transport=httpx.MockTransport(_azure_handler(seen)))
    retrieve(_azure_cfg(), RetrieveRequest(question="hole", use_graph=False, filters={"lang": "en"},
                                           filter="topic_type ne 'reference'"), client=client)
    f = seen[0]["filter"]
    assert "(version eq '2027')" in f and "(lang eq 'en')" in f and "((topic_type ne 'reference'))" in f
    assert f.count(" and ") >= 4 and seen[1]["filter"].count("(lang eq 'en')") == 1   # siblings keep the filters
