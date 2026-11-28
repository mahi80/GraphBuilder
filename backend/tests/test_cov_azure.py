"""Coverage for the Azure / Cosmos / OpenSearch adapters: entity index, preflight, sources, Cosmos Gremlin store,
graph-store factory and the shared HTTP retry policy. No network: httpx.MockTransport and injected submit()."""

import json
import time
import types

import httpx
import pytest

from graphbuilder import db, http_retry
from graphbuilder.config import get_settings
from graphbuilder.db import ElementMention, EntityIndex, ExternalChunk, session_scope
from graphbuilder.graph import cosmos_gremlin as cg
from graphbuilder.graph.base import Filter, GraphEdge, GraphNode, Hop, QueryPlan
from graphbuilder.ontology.model import Ontology
from graphbuilder.rag import entity_index as ei
from graphbuilder.rag import preflight as pf
from graphbuilder.rag import sources as srcmod
from graphbuilder.rag.sources import SourcesFile

from .test_rag import FakeCosmos


@pytest.fixture
def no_sleep(monkeypatch):
    slept = []
    monkeypatch.setitem(http_retry.request.__kwdefaults__, "sleep", slept.append)
    monkeypatch.setattr(time, "sleep", slept.append)
    return slept


def mock(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


# ── http_retry ──────────────────────────────────────────────────────────────

def test_retry_after_parsing():
    R = httpx.Response
    assert http_retry.retry_after(None) is None
    assert http_retry.retry_after(R(429, headers={"retry-after-ms": "1500"})) == 1.5
    assert http_retry.retry_after(R(429, headers={"retry-after-ms": "x", "retry-after": "3"})) == 3.0
    assert http_retry.retry_after(R(429, headers={"retry-after": "Wed, 21 Oct 2015"})) is None
    assert http_retry.retry_after(R(429)) is None


def test_request_retries_transport_errors_and_statuses():
    slept, calls = [], []
    seq = [httpx.ConnectError("boom"), httpx.Response(503, headers={"retry-after": "2"}), httpx.Response(200)]

    def send():
        calls.append(1)
        x = seq.pop(0)
        if isinstance(x, Exception):
            raise x
        return x

    r = http_retry.request(send, attempts=5, sleep=slept.append, max_wait=10)
    assert r.status_code == 200 and len(calls) == 3 and slept[1] == 2.0 and 1 <= slept[0] < 2


def test_request_gives_up():
    slept = []
    with pytest.raises(httpx.ReadTimeout):
        http_retry.request(lambda: (_ for _ in ()).throw(httpx.ReadTimeout("t")), attempts=2, sleep=slept.append)
    assert len(slept) == 1                                               # no sleep after the last attempt
    slept.clear()
    r = http_retry.request(lambda: httpx.Response(429, headers={"retry-after": "100"}), attempts=3,
                           sleep=slept.append, max_wait=5)
    assert r.status_code == 429 and slept == [5, 5]                       # capped, last 429 returned
    assert http_retry.request(lambda: httpx.Response(404), sleep=slept.append).status_code == 404 and len(slept) == 2


def test_post_uses_url_as_label(no_sleep):
    n = {"c": 0}

    def h(req):
        n["c"] += 1
        return httpx.Response(500 if n["c"] == 1 else 201)

    assert http_retry.post(mock(h), "https://x/y?z=1", attempts=3, json={}).status_code == 201 and len(no_sleep) == 1


# ── graph store factory ─────────────────────────────────────────────────────

def test_get_graph_store_backends(monkeypatch):
    from graphbuilder.graph import get_graph_store
    from graphbuilder.graph.gremlin import GremlinGraphStore

    st = get_settings()
    make = get_graph_store.__wrapped__                                   # bypass the lru_cache
    monkeypatch.setattr(st, "graph_backend", "cosmos")
    monkeypatch.setattr(st, "cosmos_gremlin_host", "")
    with pytest.raises(RuntimeError, match="COSMOS"):
        make()
    monkeypatch.setattr(st, "cosmos_gremlin_host", "acct.gremlin.cosmos.azure.com")
    monkeypatch.setattr(st, "cosmos_key", "k")
    monkeypatch.setattr(st, "cosmos_graphs", {"a": "b"})
    c = make()
    assert isinstance(c, cg.CosmosGremlinGraphStore) and c.graph_for("a") == "b" and c.graph_for("z") == "z"
    monkeypatch.setattr(st, "graph_backend", "neptune")
    monkeypatch.setattr(st, "neptune_endpoint", "")
    with pytest.raises(RuntimeError, match="NEPTUNE"):
        make()
    monkeypatch.setattr(st, "neptune_endpoint", "db.neptune.amazonaws.com")
    monkeypatch.setattr(st, "neptune_iam_auth", False)
    n = make()
    assert isinstance(n, GremlinGraphStore) and n._url == "wss://db.neptune.amazonaws.com:8182/gremlin"
    monkeypatch.setattr(st, "graph_backend", "gremlin")
    monkeypatch.setattr(st, "gremlin_url", "ws://g:8182/gremlin")
    assert make()._url == "ws://g:8182/gremlin"


# ── entity index (Azure AI Search) ──────────────────────────────────────────

@pytest.fixture
def es(monkeypatch):
    st = get_settings()
    monkeypatch.setattr(st, "entity_search_endpoint", "https://svc.search.windows.net/")
    monkeypatch.setattr(st, "azure_search_key", "k")
    return st


def test_entity_index_requires_endpoint(monkeypatch):
    monkeypatch.setattr(get_settings(), "entity_search_endpoint", "")
    with pytest.raises(RuntimeError, match="GB_ENTITY_SEARCH_ENDPOINT"):
        ei.ensure_index()


def test_index_definition_and_ensure(es):
    plain = ei.index_definition("x")
    assert "vectorSearch" not in plain and [f["name"] for f in plain["fields"]][-1] == "scopes"
    vec = ei.index_definition("x", 8)
    assert vec["fields"][-1]["dimensions"] == 8 and vec["vectorSearch"]["profiles"][0]["name"] == "gb-hnsw"
    seen = []

    def h(req):
        seen.append(req)
        return httpx.Response(201 if "good" in str(req.url) or len(seen) == 1 else 400, text="bad field")

    ei.ensure_index(4, client=mock(h))
    assert seen[0].method == "PUT" and seen[0].url.path == "/indexes/gb-entities"
    assert seen[0].headers["api-key"] == "k" and json.loads(seen[0].content)["fields"][-1]["dimensions"] == 4
    with pytest.raises(RuntimeError, match="creating index gb-entities failed: 400 bad field"):
        ei.ensure_index(client=mock(h))


def test_entity_index_uses_entra_token_without_key(es, monkeypatch):
    monkeypatch.setattr(es, "azure_search_key", "")
    monkeypatch.setattr(ei, "_token", types.SimpleNamespace(header=lambda: {"Authorization": "Bearer t"}))
    got = []
    ei.ensure_index(client=mock(lambda r: got.append(r) or httpx.Response(200)))
    assert got[0].headers["authorization"] == "Bearer t" and "api-key" not in got[0].headers


def _seed_entities():
    db.init_engine("sqlite://")
    with session_scope() as s:
        for i in range(3):
            s.add(EntityIndex(id=f"n{i}", workspace_id="w", class_name="Task", name=f"T{i}", norm=f"t{i}",
                              aliases=["a"] if i == 0 else None, search_text="x" * 40000 if i == 1 else None,
                              embedding=[0.1, 0.2] if i == 2 else None))
        s.add(EntityIndex(id="other", workspace_id="w2", class_name="Task", name="O", norm="o"))
        s.add(ExternalChunk(workspace_id="w", source="s", external_id="e1", content_sha="h", chunk_id="c1",
                            product="CAD", version="2406"))
        s.add(ExternalChunk(workspace_id="w", source="s", external_id="e2", content_sha="h2", chunk_id="c2",
                            product="CAD", version="2412", status="gone"))
        s.add(ElementMention(element_id="n0", chunk_id="c1", workspace_id="w"))
        s.add(ElementMention(element_id="n1", chunk_id="c2", workspace_id="w"))


def test_scopes_and_push_entities(es):
    _seed_entities()
    bodies = []

    def h(req):
        bodies.append(json.loads(req.content))
        return httpx.Response(200, json={})

    with session_scope() as s:
        assert ei.scopes_for(s, "w", ["n0", "n1"]) == {"n0": ["CAD|", "CAD|2406", "|2406"]}   # gone chunk ignored
        assert ei.push_entities(s, "w", client=mock(h), batch=2) == 3
    assert len(bodies) == 2 and [d["id"] for b in bodies for d in b["value"]] == ["n0", "n1", "n2"]
    d0, d1 = bodies[0]["value"]
    assert d0["scopes"] == ["CAD|", "CAD|2406", "|2406"] and d0["aliases"] == ["a"] and "vector" not in d0
    assert len(d1["search_text"]) == 30000 and d1["aliases"] == [] and d1["scopes"] == []
    assert bodies[1]["value"][0]["vector"] == [0.1, 0.2] and d0["@search.action"] == "mergeOrUpload"


def test_push_entities_upload_error(es):
    _seed_entities()
    with session_scope() as s, pytest.raises(RuntimeError, match="upload to gb-entities failed: 403"):
        ei.push_entities(s, "w", client=mock(lambda r: httpx.Response(403, text="forbidden")))


def test_azure_entity_search_filters_and_vectors(es):
    bodies = []

    def h(req):
        bodies.append(json.loads(req.content))
        return httpx.Response(200, json={"value": [{"id": "n1", "@search.score": 2.5}, {"id": "n2"}]})

    llm = types.SimpleNamespace(embed=lambda q: [[0.5, 0.5]])
    got = ei.azure_entity_search("o'ws", "hole", k=3, classes=["Task", "Product"], llm=llm, product="CAD",
                                 client=mock(h))
    assert got == [("n1", 2.5), ("n2", 0.0)]
    b = bodies[0]
    assert b["filter"] == "ws eq 'o''ws' and (class_name eq 'Task' or class_name eq 'Product') and " \
                          "scopes/any(x: x eq 'CAD|')"
    assert b["vectorQueries"][0]["k"] == 50 and b["top"] == 3

    def boom(q):
        raise RuntimeError("no embeddings")

    ei.azure_entity_search("w", "q", version="2406", llm=types.SimpleNamespace(embed=boom), client=mock(h))
    ei.azure_entity_search("w", "q", llm=types.SimpleNamespace(embed=lambda q: []), client=mock(h))
    assert "vectorQueries" not in bodies[1] and "x eq '|2406'" in bodies[1]["filter"]
    assert "vectorQueries" not in bodies[2] and bodies[2]["filter"] == "ws eq 'w'"
    with pytest.raises(RuntimeError, match="entity search failed: 500"):
        ei.azure_entity_search("w", "q", client=mock(lambda r: httpx.Response(500, text="oops")))


# ── sources ─────────────────────────────────────────────────────────────────

def test_metadata_map_validation():
    with pytest.raises(ValueError, match="needs metadata.topic"):
        srcmod.MetadataMap(content={})
    with pytest.raises(ValueError, match="content.when"):
        srcmod.MetadataMap(topic={}, content={"when": "sometimes"})
    with pytest.raises(ValueError, match="not a mapped entity field or topic"):
        srcmod.MetadataMap(topic={}, relations=[{"from": "x", "relation": "r", "to": "topic"}])
    with pytest.raises(ValueError, match="exactly one"):
        srcmod.SourceDef(index="a", jsonl="b.jsonl")
    cfg = SourcesFile(indexes=[{"index": "a"}])
    with pytest.raises(KeyError, match="configured: a"):
        cfg.get("b")


def test_load_sources_files_and_s3(tmp_path, monkeypatch):
    with pytest.raises(FileNotFoundError, match="GB_RAG_SOURCES_FILE"):
        srcmod.load_sources(tmp_path / "nope.yaml")
    j = tmp_path / "s.json"
    j.write_text(json.dumps({"endpoint": "https://e", "indexes": [{"index": "i"}]}))
    assert srcmod.load_sources(j).indexes[0].name == "i"
    y = tmp_path / "s.yml"
    y.write_text("")
    assert srcmod.load_sources(y).indexes == []

    import boto3

    class S3:
        def get_object(self, Bucket, Key):
            if Bucket == "bad":
                raise RuntimeError("AccessDenied")
            assert (Bucket, Key) == ("bkt", "cfg/rag.yaml")
            return {"Body": types.SimpleNamespace(read=lambda: b"endpoint: https://s3\nindexes: [{index: x}]")}

    monkeypatch.setattr(boto3, "client", lambda name: S3())
    assert srcmod.load_sources("s3://bkt/cfg/rag.yaml").endpoint == "https://s3"
    with pytest.raises(FileNotFoundError, match="not readable: s3://bad/k.yaml .AccessDenied"):
        srcmod.load_sources("s3://bad/k.yaml")


def test_values_and_records():
    assert srcmod._values([None, "a; b", "[\"c\", \"a\"]", "[not json]"], ";") == ["a", "b", "c", "[not json]"]
    f = srcmod.FieldMap(parent="", url="", title="", breadcrumb="")
    src = srcmod.SourceDef(index="i", product="P", version="V")
    assert srcmod.to_record({"chunk_id": "1", "content": "  "}, f, src) is None
    r = srcmod.to_record({"chunk_id": "1", "content": "t", "parent_id": "p"}, f, src)
    assert (r.parent_id, r.url, r.title, r.breadcrumb, r.product) == ("", "", "", "", "P")


def test_token_refresh(monkeypatch):
    import azure.identity

    calls = []

    class Cred:
        def get_token(self, scope):
            calls.append(scope)
            return types.SimpleNamespace(token=f"t{len(calls)}", expires_on=time.time() + (100 if len(calls) == 1 else 3600))

    monkeypatch.setattr(azure.identity, "DefaultAzureCredential", Cred)
    t = srcmod._Token()
    assert t.header() == {"Authorization": "Bearer t1"}
    assert t.header() == {"Authorization": "Bearer t2"}           # expiring within 5 minutes -> refreshed
    assert t.header() == {"Authorization": "Bearer t2"} and calls == ["https://search.azure.com/.default"] * 2


def test_iter_azure_errors_limit_and_token(monkeypatch, no_sleep):
    monkeypatch.delenv("GB_AZURE_SEARCH_KEY", raising=False)
    monkeypatch.setattr(srcmod._Token, "header", lambda self: {"Authorization": "Bearer z"})
    with pytest.raises(ValueError, match="no Azure AI Search endpoint"):
        list(srcmod.iter_azure(SourcesFile(indexes=[{"index": "i"}]), srcmod.SourceDef(index="i")))
    cfg = SourcesFile(endpoint="https://e", indexes=[{"index": "i", "filter": "lang eq 'en'"}])
    for code in (401, 403):
        with pytest.raises(PermissionError, match=f"access denied \\({code}\\)"):
            list(srcmod.iter_azure(cfg, cfg.indexes[0], client=mock(lambda r, c=code: httpx.Response(c))))
    with pytest.raises(httpx.HTTPStatusError):
        list(srcmod.iter_azure(cfg, cfg.indexes[0], client=mock(lambda r: httpx.Response(400))))
    seen = []

    def h(req):
        seen.append((req.headers.get("authorization"), json.loads(req.content)))
        return httpx.Response(200, json={"value": [{"chunk_id": str(i)} for i in range(5)], "@odata.count": 9})

    totals = []
    got = list(srcmod.iter_azure(cfg, cfg.indexes[0], client=mock(h), limit=3, on_total=totals.append))
    assert len(got) == 3 and totals == [3] and seen[0][0] == "Bearer z" and seen[0][1]["filter"] == "(lang eq 'en')"
    assert seen[0][1]["skip"] == 0 and seen[0][1]["count"] is True


def test_iter_azure_skip_paging(monkeypatch):
    monkeypatch.setenv("GB_AZURE_SEARCH_KEY", "k")
    monkeypatch.setattr(srcmod, "PAGE", 2)
    skips = []

    def h(req):
        b = json.loads(req.content)
        skips.append(b["skip"])
        return httpx.Response(200, json={"value": [{"chunk_id": f"{b['skip'] + i}"} for i in range(2 if b["skip"] < 4 else 1)]})

    cfg = SourcesFile(endpoint="https://e", indexes=[{"index": "i"}])
    assert len(list(srcmod.iter_azure(cfg, cfg.indexes[0], client=mock(h)))) == 5 and skips == [0, 2, 4]


def test_os_auth_and_sigv4(monkeypatch):
    import boto3
    from botocore.credentials import Credentials

    assert srcmod._os_auth(srcmod.OpenSearchConn(auth="none")) is None
    monkeypatch.setenv("GB_OPENSEARCH_USER", "u")
    monkeypatch.setenv("GB_OPENSEARCH_PASSWORD", "p")
    assert isinstance(srcmod._os_auth(srcmod.OpenSearchConn(auth="basic")), httpx.BasicAuth)
    monkeypatch.setenv("AWS_REGION", "ap-south-1")
    sig = srcmod._os_auth(srcmod.OpenSearchConn(auth="sigv4", service="aoss"))
    assert (sig.region, sig.service) == ("ap-south-1", "aoss")

    creds = {"v": Credentials("AKIDEXAMPLE", "secret")}
    monkeypatch.setattr(boto3, "Session", lambda: types.SimpleNamespace(get_credentials=lambda: creds["v"]))
    seen = []
    c = httpx.Client(auth=sig, transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200)))
    c.post("https://os.example/idx/_search", json={"a": 1})
    h = seen[0].headers
    assert h["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
    assert "/ap-south-1/aoss/" in h["authorization"] and len(h["x-amz-content-sha256"]) == 64
    creds["v"] = None
    with pytest.raises(PermissionError, match="no AWS credentials"):
        c.post("https://os.example/idx/_search", json={})


def test_iter_opensearch_paths(monkeypatch):
    sleeps = []
    monkeypatch.setattr(srcmod.time, "sleep", sleeps.append)
    with pytest.raises(ValueError, match="opensearch.endpoint"):
        list(srcmod.iter_opensearch(SourcesFile(), srcmod.SourceDef(opensearch_index="x")))
    cfg = SourcesFile(opensearch={"endpoint": "https://os", "auth": "none"},
                      indexes=[{"opensearch_index": "x", "filter": "lang:en"}])
    for code in (401, 403):
        with pytest.raises(PermissionError, match="access denied"):
            list(srcmod.iter_opensearch(cfg, cfg.indexes[0], client=mock(lambda r, c=code: httpx.Response(c))))
    monkeypatch.setattr(srcmod, "PAGE", 2)
    monkeypatch.setattr(srcmod, "OS_WINDOW", 4)
    calls = []

    def h(req):
        calls.append(json.loads(req.content))
        if len(calls) == 1:
            return httpx.Response(429)
        return httpx.Response(200, json={"hits": {"total": {"value": 50}, "hits": [{"_id": "a", "_source": {"k": 1}},
                                                                                   {"_id": "b"}]}})

    totals = []
    with pytest.raises(ValueError, match="more than 4 chunks"):
        list(srcmod.iter_opensearch(cfg, cfg.indexes[0], client=mock(h), on_total=totals.append))
    assert sleeps == [1] and totals == [50] and [c.get("from") for c in calls] == [0, 0, 2]
    assert calls[0]["query"] == {"query_string": {"query": "lang:en"}} and calls[0]["track_total_hits"] is True
    calls.clear()
    got = list(srcmod.iter_opensearch(cfg, cfg.indexes[0], client=mock(h), limit=1, on_total=totals.append))
    assert got == [{"k": 1, "_id": "a"}] and totals[-1] == 1


def test_search_index_azure_and_opensearch(monkeypatch):
    monkeypatch.setenv("GB_AZURE_SEARCH_KEY", "k")
    bodies = []

    def az(req):
        bodies.append(json.loads(req.content))
        return httpx.Response(200, json={"value": [{"chunk_id": "c1", "@search.rerankerScore": 3.2},
                                                   {"chunk_id": "c2", "@search.score": 1.0}]})

    f = {"product": "product", "version": "version"}
    cfg = SourcesFile(endpoint="https://e", fields=f, indexes=[
        {"index": "i", "filter": "lang eq 'en'", "vector_field": "v", "vectorizer": True, "semantic_config": "sem"},
        {"index": "j", "vector_field": "v"},
        {"opensearch_index": "o", "vector_field": "emb"},
        {"opensearch_index": "o2", "fields": {"id": "_id"}}], opensearch={"endpoint": "https://os", "auth": "none"})
    hits = srcmod.search_index(cfg, cfg.indexes[0], "hole", k=5, product="CAD", version="2406", client=mock(az))
    assert [(h.external_id, h.score) for h in hits] == [("c1", 3.2), ("c2", 1.0)]
    b = bodies[0]
    assert b["filter"] == "(lang eq 'en') and (product eq 'CAD') and (version eq '2406')"
    assert b["vectorQueries"] == [{"k": 50, "fields": "v", "kind": "text", "text": "hole"}]
    assert b["queryType"] == "semantic" and b["semanticConfiguration"] == "sem"
    srcmod.search_index(cfg, cfg.indexes[1], "q", query_vector=[0.1], client=mock(az))
    srcmod.search_index(cfg, cfg.indexes[1], "q", client=mock(az))
    assert bodies[1]["vectorQueries"][0]["vector"] == [0.1] and "vectorQueries" not in bodies[2]
    assert "filter" not in bodies[2]

    osb = []

    def os_(req):
        osb.append(json.loads(req.content))
        return httpx.Response(200, json={"hits": {"hits": [{"_id": "d1", "_score": 2, "_source": {"chunk_id": "c9"}},
                                                           {"_id": "d2"}]}})

    hits = srcmod.search_index(cfg, cfg.indexes[2], "q", k=4, query_vector=[1.0], product="CAD", client=mock(os_))
    assert [(h.external_id, h.score) for h in hits] == [("c9", 2.0), ("", 0.0)]
    assert osb[0]["query"]["bool"]["filter"] == [{"term": {"product": "CAD"}}]
    assert osb[0]["query"]["bool"]["should"][1] == {"knn": {"emb": {"vector": [1.0], "k": 4}}}
    hits = srcmod.search_index(cfg, cfg.indexes[3], "q", client=mock(os_))
    assert [h.external_id for h in hits] == ["d1", "d2"] and osb[1]["_source"] == []
    with pytest.raises(httpx.HTTPStatusError):
        srcmod.search_index(cfg, cfg.indexes[3], "q", client=mock(lambda r: httpx.Response(500)))


def test_iter_jsonl_limit(tmp_path):
    p = tmp_path / "x.jsonl"
    p.write_text('{"chunk_id": "1", "content": "a"}\n\n{"chunk_id": "2", "content": "b"}\n{"chunk_id": "3", "content": "c"}\n')
    totals = []
    src = srcmod.SourceDef(jsonl=str(p))
    assert [d["chunk_id"] for d in srcmod.iter_jsonl(src, limit=3, on_total=totals.append)] == ["1", "2"]
    assert totals == [3]
    recs = list(srcmod.iter_records(SourcesFile(), src))
    assert [r.external_id for r in recs] == ["1", "2", "3"]


# ── preflight ───────────────────────────────────────────────────────────────

FIELDS = {"id": "chunk_id", "text": "content", "parent": "parents", "url": "", "title": "title", "breadcrumb": ""}
META = {"entities": [{"field": "app", "class": "Application"}, {"field": "cmd", "class": "Command"}],
        "topic": {"id": "parents", "name": "title", "type": "topic_type"},
        "relations": [{"from": "topic", "relation": "usesCommand", "to": "cmd"}]}


def defn(**over):
    base = {n: {"name": n, "type": "Edm.String", "retrievable": True, "sortable": True, "filterable": True}
            for n in ("chunk_id", "content", "parents", "title", "app", "cmd", "topic_type")}
    base["chunk_id"]["key"] = True
    for k, v in over.items():
        if v is None:
            base.pop(k, None)
        else:
            base[k] = {"name": k, **v}
    return list(base.values())


def az_fake(fields=None, def_status=200, search=None, probe=None):
    calls = []

    def h(req):
        calls.append(req)
        if req.method == "GET":
            return httpx.Response(def_status, json={"fields": fields or []})
        body = json.loads(req.content)
        if "orderby" in body:
            return probe or httpx.Response(200, json={"value": []})
        return search or httpx.Response(200, json={"value": [], "@odata.count": 0})
    c = mock(h)
    c.calls = calls
    return c


def byname(r):
    return {c.name: c for c in r.checks}


def test_preflight_azure_no_endpoint_and_404(monkeypatch):
    monkeypatch.setenv("GB_AZURE_SEARCH_KEY", "k")
    c = SourcesFile(indexes=[{"index": "i"}])
    r = pf.preflight(c, c.indexes[0], client=az_fake())
    assert r.status == "fail" and "no Azure AI Search endpoint" in byname(r)["access"].detail
    c = SourcesFile(endpoint="https://e", indexes=[{"index": "i"}])
    r = pf.preflight(c, c.indexes[0], client=az_fake(def_status=404))
    assert byname(r)["access"].detail == "index 'i' not found at https://e"


def test_preflight_azure_definition_problems(monkeypatch):
    monkeypatch.delenv("GB_AZURE_SEARCH_KEY", raising=False)
    monkeypatch.setattr(pf._Token, "header", lambda self: {"Authorization": "Bearer q"})
    c = SourcesFile(endpoint="https://e", fields={**FIELDS, "id": "content"}, order_by="nope",
                    indexes=[{"index": "i", "vector_field": "vec", "filter": "x eq 1"}])
    cl = az_fake(defn(title={"type": "Edm.String", "retrievable": False}, parents=None))
    r = pf.preflight(c, c.indexes[0], client=cl)
    ch = [(x.name, x.status, x.detail) for x in r.checks]
    assert ("fields", "fail", "not in the index: parents (fix the names in fields: / metadata:)") in ch
    assert any(n == "fields" and "not retrievable" in d and "title" in d for n, _, d in ch)
    assert ("key", "warn", "fields.id is 'content' but the index key is 'chunk_id': chunk ids must be unique per index") in ch
    assert ("paging", "fail", "order_by field 'nope' is not in the index") in ch
    assert ("vectors", "fail", "vector_field 'vec' is not in the index") in ch
    assert cl.calls[0].headers["authorization"] == "Bearer q"
    assert json.loads(cl.calls[1].content)["filter"] == "x eq 1"

    c2 = SourcesFile(endpoint="https://e", fields=FIELDS, indexes=[{"index": "i", "vector_field": "vec"}])
    r = pf.preflight(c2, c2.indexes[0], client=az_fake(defn(vec={"type": "Edm.String"})))
    assert byname(r)["vectors"].status == "warn" and "doesn't look like a vector" in byname(r)["vectors"].detail
    r = pf.preflight(c2.model_copy(update={"indexes": [srcmod.SourceDef(index="i", vector_field="vec", vectorizer=True)]}),
                     srcmod.SourceDef(index="i", vector_field="vec", vectorizer=True),
                     client=az_fake(defn(vec={"type": "Collection(Edm.Single)"})))
    assert "vectorizer: true" in byname(r)["vectors"].detail and "dims" not in byname(r)["vectors"].detail


@pytest.mark.parametrize("status,match", [(401, "access denied (401)"), (403, "access denied (403)")])
def test_preflight_azure_access_denied(monkeypatch, status, match):
    monkeypatch.setenv("GB_AZURE_SEARCH_KEY", "k")
    c = SourcesFile(endpoint="https://e", fields=FIELDS, indexes=[{"index": "i"}])
    r = pf.preflight(c, c.indexes[0], client=az_fake(defn(), search=httpx.Response(status)))
    assert r.status == "fail" and match in byname(r)["access"].detail


def test_preflight_azure_sample_error_text_and_big_index(monkeypatch):
    monkeypatch.setenv("GB_AZURE_SEARCH_KEY", "k")
    c = SourcesFile(endpoint="https://e", fields=FIELDS, indexes=[{"index": "i"}])
    r = pf.preflight(c, c.indexes[0], client=az_fake(defn(), search=httpx.Response(500, text="<html>down</html>")))
    assert byname(r)["access"].detail == "sample query failed (500): <html>down</html>"
    big = httpx.Response(200, json={"value": [{"chunk_id": "1", "content": "x"}], "@odata.count": 250_000})
    r = pf.preflight(c, c.indexes[0], client=az_fake(defn(), search=big))
    assert byname(r)["paging"].status == "fail" and "250,000 chunks but no order_by" in byname(r)["paging"].detail


def test_preflight_azure_probe_paging_ok(monkeypatch):
    monkeypatch.setenv("GB_AZURE_SEARCH_KEY", "k")
    c = SourcesFile(endpoint="https://e", fields=FIELDS, order_by="chunk_id", indexes=[{"index": "i"}])
    sample = httpx.Response(200, json={"value": [{"chunk_id": "1", "content": "x"}, {"chunk_id": "", "content": "y"}]})
    r = pf.preflight(c, c.indexes[0], client=az_fake(def_status=403, search=sample))
    ch = byname(r)
    assert ch["paging"].status == "ok" and ch["records"].status == "warn" and "1/2 sample" in ch["records"].detail
    assert ch["access"].detail == "read 2 sample documents"


def test_preflight_unreachable(monkeypatch):
    monkeypatch.setenv("GB_AZURE_SEARCH_KEY", "k")
    c = SourcesFile(endpoint="https://e", indexes=[{"index": "i"}])

    def h(req):
        raise httpx.ConnectError("refused")

    r = pf.preflight(c, c.indexes[0], client=mock(h))
    assert r.status == "fail" and byname(r)["access"].detail == "can't reach the index: refused"


def test_err_helper():
    assert pf._err(httpx.Response(400, json={"error": {"message": "bad"}})) == "bad"
    assert pf._err(httpx.Response(400, json={"other": 1})) == '{"other":1}'
    assert pf._err(httpx.Response(400, text="plain")) == "plain"


def os_fake(mapping_status=200, props=None, search=None):
    def h(req):
        if req.method == "GET":
            return httpx.Response(mapping_status, json={"idx": {"mappings": {"properties": props or {}}}})
        return search or httpx.Response(200, json={"hits": {"total": {"value": 2}, "hits": [
            {"_id": "a", "_source": {"chunk_id": "1", "content": "x"}}, {"_id": "b", "_source": None}]}})
    return mock(h)


def test_preflight_opensearch(monkeypatch):
    c = SourcesFile(opensearch={"endpoint": "", "auth": "none"}, indexes=[{"opensearch_index": "idx"}])
    r = pf.preflight(c, c.indexes[0], client=os_fake())
    assert byname(r)["access"].detail.startswith("no OpenSearch endpoint")

    c = SourcesFile(opensearch={"endpoint": "https://os", "auth": "none"}, fields=FIELDS, order_by="chunk_id",
                    indexes=[{"opensearch_index": "idx", "vector_field": "emb", "filter": "a:b"}])
    props = {"chunk_id": {"type": "keyword"}, "content": {"type": "text"}, "parents": {}, "title": {},
             "emb": {"type": "knn_vector"}}
    r = pf.preflight(c, c.indexes[0], client=os_fake(props=props))
    ch = byname(r)
    assert ch["fields"].status == "ok" and ch["paging"].detail == "pages by 'chunk_id' (keyword)"
    assert ch["vectors"].status == "ok" and r.total == 2 and ch["access"].detail == "read 2 sample documents of 2"
    assert ch["records"].status == "warn"

    r = pf.preflight(c, c.indexes[0], client=os_fake(props={"chunk_id": {"type": "text"}}))
    ch = byname(r)
    assert ch["fields"].status == "fail" and "content" in ch["fields"].detail
    assert "is text; search_after" in ch["paging"].detail and ch["vectors"].detail == "'emb' is missing"

    for code in (401, 403):
        r = pf.preflight(c, c.indexes[0], client=os_fake(mapping_status=code))
        assert f"access denied ({code})" in byname(r)["access"].detail

    c2 = SourcesFile(opensearch={"endpoint": "https://os", "auth": "none"}, fields=FIELDS, indexes=[{"opensearch_index": "idx"}])
    big = httpx.Response(200, json={"hits": {"total": 20_000, "hits": []}})
    r = pf.preflight(c2, c2.indexes[0], client=os_fake(mapping_status=500, search=big))
    ch = byname(r)
    assert ch["definition"].status == "warn" and "20,000 chunks" in ch["paging"].detail and "records" not in ch
    r = pf.preflight(c2, c2.indexes[0], client=os_fake(search=httpx.Response(400, text="parse error")))
    assert byname(r)["access"].detail == "sample query failed (400): parse error"


def test_preflight_jsonl_missing_and_metadata_warnings(tmp_path):
    c = SourcesFile(fields=FIELDS, metadata=META, indexes=[{"jsonl": str(tmp_path / "none.jsonl")}])
    r = pf.preflight(c, c.indexes[0])
    assert "file not found" in byname(r)["access"].detail and r.preview["relation_count"] == 0

    docs = [{"chunk_id": "1", "content": "x", "parents": "t1", "title": "T", "cmd": "Hole", "topic_type": "Weird"},
            {"chunk_id": "2", "content": "y", "parents": "", "title": "U", "cmd": "Hole", "topic_type": "task"},
            {"chunk_id": "", "content": "z"}]
    p = tmp_path / "d.jsonl"
    p.write_text("\n".join(json.dumps(d) for d in docs) + "\n\n")
    meta = {**META, "skip_if": {"access": ["internal"]}}
    c = SourcesFile(fields=FIELDS, metadata=meta, indexes=[{"jsonl": str(p), "name": "d", "workspace": "w"}])
    r = pf.preflight(c, c.indexes[0], ontology=Ontology())
    ch = byname(r)
    assert ch["fields"].status == "warn" and "app" in ch["fields"].detail and "access" in ch["fields"].detail
    assert "app: empty in all 3 samples" in ch["metadata"].detail
    assert ch["topics"].status == "warn" and "2 sample document(s) have no parents" in ch["topics"].detail
    assert "unmapped types become Topic: weird" in ch["topics"].detail
    assert "0 would be skipped" in ch["skip_if"].detail and ch["records"].status == "warn"
    assert r.preview["entities"]["Topic"] == ["T"] and "T —usesCommand→ Hole" in r.preview["relations"]
    out = pf.format_result(r)
    assert out.startswith("! d (jsonl → graph 'w',") and "3 chunks" in out and "preview    " in out
    assert "T —usesCommand→ Hole" in out
    assert pf._first_with(["a", ["b"]], ";") == ""


def test_format_result_truncates_entities():
    r = pf.PreflightResult(source="s", kind="azure", workspace="w", status="fail",
                           preview={"entities": {"C": ["a", "b", "c"]}, "entity_counts": {"C": 9}, "relations": []})
    r.add("access", "fail", "nope")
    out = pf.format_result(r)
    assert "✗ s (azure" in out and "C: a, b, c…" in out and "✗ access" in out


# ── Cosmos DB Gremlin adapter ───────────────────────────────────────────────

def test_cosmos_helpers():
    assert cg.bucket("n_zzzz") == format(sum(map(ord, "n_zzzz")) % 256, "02x")
    assert cg.bucket("n_00ff") == "ff"
    assert cg._first([]) is None and cg._first("x") == "x" and cg._first([{"value": 1}, {"value": 2}]) == 2
    assert cg._sources("not json") == [] and cg._sources(None) == []
    v = cg.parse_vertex({"id": 1, "label": "T", "properties": {"_aliases": [{"value": "{bad"}], "p_k": [{"value": 3}]}})
    assert v.aliases == [] and v.properties == {"k": 3} and v.name == ""
    e = cg.parse_edge({"id": "e", "outV": "a", "inV": "b"})
    assert (e.view, e.confidence, e.relation) == ("entity", 0.0, "")


class Err(Exception):
    def __init__(self, msg="", **attrs):
        super().__init__(msg)
        self.status_attributes = attrs or None


def test_cosmos_error_classification():
    assert cg._is_throttle(Err("RequestRateTooLarge")) == 1.0
    assert cg._is_throttle(Err(**{"x-ms-status-code": 429, "x-ms-retry-after-ms": "bad"})) == 1.0
    assert cg._is_throttle(Err("nope")) is None
    assert cg._is_transient(TimeoutError()) == 2.0
    assert cg._is_transient(Err(**{"x-ms-status-code": 503})) == 1.0
    assert cg._is_transient(Err("ServiceUnavailable")) == 1.0
    assert cg._is_transient(Err("bad request")) is None


def test_cosmos_q_retries(monkeypatch):
    sleeps = []
    monkeypatch.setattr(cg.time, "sleep", sleeps.append)
    errs = [TimeoutError("stuck"), Err("connection closed by server")]

    def submit(g, s, b):
        if errs:
            raise errs.pop(0)
        return [1]

    st = cg.CosmosGremlinGraphStore("h", "k", "db", submit=submit)
    dropped = []
    monkeypatch.setattr(st, "_drop_client", dropped.append)
    assert st.q("ws", "g.V()") == [1] and sleeps == [2.0] and dropped == ["ws", "ws"]

    def bad(g, s, b):
        raise Err("syntax error")

    with pytest.raises(Err, match="syntax"):
        cg.CosmosGremlinGraphStore("h", "k", "db", submit=bad).q("ws", "x")

    n = {"c": 0}

    def unavailable(g, s, b):
        n["c"] += 1
        raise Err(**{"x-ms-status-code": 503})

    with pytest.raises(Err):
        cg.CosmosGremlinGraphStore("h", "k", "db", submit=unavailable).q("ws", "x")
    assert n["c"] == 5                                                    # transient: 4 retries, then raise

    n["c"] = 0

    def throttled(g, s, b):
        n["c"] += 1
        raise Err(**{"x-ms-status-code": 429, "x-ms-retry-after-ms": "10"})

    with pytest.raises(Err):
        cg.CosmosGremlinGraphStore("h", "k", "db", submit=throttled).q("ws", "x")
    assert n["c"] == 8


def test_cosmos_real_client_path(monkeypatch):
    from gremlin_python.driver import client as gclient

    made, closed = [], []

    class FakeClient:
        def __init__(self, url, src, **kw):
            made.append((url, kw["username"], kw["pool_size"]))

        def submit(self, script, bindings):
            fut = types.SimpleNamespace(result=lambda timeout: [{"script": script, "b": bindings, "t": timeout}])
            return types.SimpleNamespace(all=lambda: fut)

        def close(self):
            closed.append(1)

    monkeypatch.setattr(gclient, "Client", FakeClient)
    st = cg.CosmosGremlinGraphStore("acct.gremlin.cosmos.azure.com", "k", "db", graphs={"tc": "pdm"},
                                    concurrency=0, timeout_s=7)
    got = st.q("tc", "g.V().limit(1)", x=1)
    st.q("tc", "g.V()")
    assert got == [{"script": "g.V().limit(1)", "b": {"x": 1}, "t": 7}]
    assert made == [("wss://acct.gremlin.cosmos.azure.com:443/", "/dbs/db/colls/pdm", 1)]
    assert st.ping() is True
    st.close()
    assert closed == [1] and st._clients == {}


def test_cosmos_ping():
    assert cg.CosmosGremlinGraphStore("h", "k", "db", submit=lambda *a: []).ping() is True     # nothing to probe
    seen = []
    ok = cg.CosmosGremlinGraphStore("h", "k", "db", ping_graph="g1", submit=lambda g, s, b: seen.append((g, s)) or [0])
    assert ok.ping() and seen == [("g1", "g.V().limit(1).count()")]

    def down(g, s, b):
        raise Err("unauthorized")

    assert cg.CosmosGremlinGraphStore("h", "k", "db", ping_graph="g1", submit=down).ping() is False


def test_cosmos_execute_plan_scripts():
    calls = []
    vtx = {"id": "n_0001", "label": "Task", "properties": {"_name": [{"value": "A"}]}}

    def submit(g, s, b):
        calls.append((s, b))
        if "inE(" in s:
            return [{"id": "e1", "label": "next", "outV": "n_0002", "inV": "n_0001"}, "junk"]
        if s.startswith("g.V(i0)") and "hasLabel" not in s:
            return [{"id": "n_0002", "label": "Product", "properties": {}}]
        return [vtx]

    st = cg.CosmosGremlinGraphStore("h", "k", "db", submit=submit, pk_lookups=False)
    plan = QueryPlan(start_ids=["n_0001"], start_classes=["Task"], start_names=["The A"],
                     filters=[Filter(property="name", op="eq", value="A"), Filter(property="bad-prop", op="eq", value=1),
                              Filter(property="size", op="gt", value=2)],
                     hops=[Hop(relation="next", direction="in", target_classes=["Product"])], limit=5)
    sub = st.execute_plan("ws", plan)
    s0, b0 = calls[0]
    assert s0.startswith("g.V(i0).has('_ws', ws).hasLabel(c0).or(has('_norm', n0))")
    assert ".has('_name', f0)" in s0 and ".has('p_size', gt(f2))" in s0 and "bad-prop" not in s0
    assert s0.endswith(".limit(20)") and b0["f0"] == "A" and "f1" not in b0
    assert sub.result_ids == ["n_0002"] and [e.id for e in sub.edges] == ["e1"]
    plan2 = QueryPlan(start_classes=["Task"], hops=[Hop(relation="next", direction="in", target_classes=["Nope"])])
    assert st.execute_plan("ws", plan2).result_ids == []


def test_cosmos_store_misc_paths():
    fake = FakeCosmos()
    st = cg.CosmosGremlinGraphStore("h", "k", "db", submit=fake, concurrency=2)
    a = GraphNode(id="n_aaaa0000000000000000000a", class_name="Task", name="A",
                  properties={"tags": ["x", "y"], "bad key": 1, "none": None})
    b = GraphNode(id="n_bbbb0000000000000000000b", class_name="Product", name="B")
    good = GraphEdge(id="e_1", source=a.id, target=b.id, relation="in")
    bad = GraphEdge(id="e_2", source=a.id, target="n_cccc000000000000missing", relation="in")
    res = st.bulk_upsert("ws", [a, b], [good, bad])
    assert res == {"nodes": 2, "edges": 1, "edge_errors": 1}
    props = fake.v[a.id]["properties"]
    assert props["p_tags"][0]["value"] == '["x", "y"]' and "p_bad key" not in props and "p_none" not in props
    ex = st.export("ws", limit=10)
    assert {n.id for n in ex.nodes} == {a.id, b.id} and [e.id for e in ex.edges] == ["e_1"]
    assert [n.id for n in st.nodes_of_classes("ws", ["Product"], 5)] == [b.id]
    assert len(st.nodes_of_classes("ws", [], 5)) == 2
    assert [e.id for e in st.edges_among("ws", [a.id, b.id])] == ["e_1"] and st.edges_among("ws", [a.id]) == []
    assert st.delete_edge("ws", "e_missing") is False
    sub = st.neighborhood("ws", [a.id], depth=2, limit=1)                # limit reached before expanding
    assert [n.id for n in sub.nodes] == [a.id] and sub.edges == []
    stats = cg.CosmosGremlinGraphStore("h", "k", "db", submit=lambda g, s, b: []).stats("ws")
    assert stats == {"nodes": 0, "edges": 0, "by_class": {}, "by_relation": {}}
    cg.CosmosGremlinGraphStore("h", "k", "db", submit=lambda g, s, b: []).clear("ws")   # empty count -> done
