"""Contract tests run against every GraphStore implementation.

The Gremlin variant runs when GB_TEST_GREMLIN_URL is set (CI starts a TinkerPop Gremlin Server).
"""

import os
import uuid

import pytest

from graphbuilder.graph.base import Filter, GraphEdge, GraphNode, Hop, QueryPlan, Source, edge_id
from graphbuilder.graph.memory import MemoryGraphStore

GREMLIN_URL = os.environ.get("GB_TEST_GREMLIN_URL")
params = [pytest.param("memory", id="memory")]
if GREMLIN_URL:
    params.append(pytest.param("gremlin", id="gremlin", marks=pytest.mark.gremlin))


@pytest.fixture(params=params)
def store(request):
    if request.param == "memory":
        st = MemoryGraphStore()
    else:
        from graphbuilder.graph.gremlin import GremlinGraphStore

        st = GremlinGraphStore(GREMLIN_URL)
    yield st
    st.close()


@pytest.fixture
def ws(store):
    w = "t" + uuid.uuid4().hex[:8]
    yield w
    store.clear(w)


def n(id_, cls, name, **props):
    return GraphNode(id=id_, class_name=cls, name=name, properties=props,
                     sources=[Source(candidate_id="c-" + id_, evidence=f"{name} evidence")])


def build(store, ws):
    store.upsert_node(ws, n("hdfc", "FinancialInstitution", "HDFC Bank", headquarters="Mumbai"))
    store.upsert_node(ws, n("rbi", "Regulator", "Reserve Bank of India"))
    store.upsert_node(ws, n("card", "FinancialProduct", "Regalia", interestRate=3.5))
    store.upsert_node(ws, n("md", "Regulation", "Master Direction"))
    for s, r, t in [("hdfc", "regulatedBy", "rbi"), ("hdfc", "offers", "card"), ("md", "issuedBy", "rbi")]:
        store.upsert_edge(ws, GraphEdge(id=edge_id(ws, s, r, t), source=s, target=t, relation=r, confidence=0.9,
                                        sources=[Source(candidate_id=f"{s}{r}", evidence="ev")]))


def test_upsert_merges_sources_aliases_props(store, ws):
    build(store, ws)
    again = n("hdfc", "FinancialInstitution", "HDFC Bank Limited", registrationNumber="L65920")
    again.sources = [Source(candidate_id="c2", evidence="second mention")]
    store.upsert_node(ws, again)
    got = store.get_node(ws, "hdfc")
    assert got.name == "HDFC Bank" and "HDFC Bank Limited" in got.aliases
    assert got.properties == {"headquarters": "Mumbai", "registrationNumber": "L65920"}
    assert [s.candidate_id for s in got.sources] == ["c-hdfc", "c2"]


def test_edges_require_endpoints_and_merge(store, ws):
    build(store, ws)
    with pytest.raises(KeyError):
        store.upsert_edge(ws, GraphEdge(id="x", source="hdfc", target="nope", relation="offers"))
    eid = edge_id(ws, "hdfc", "offers", "card")
    store.upsert_edge(ws, GraphEdge(id=eid, source="hdfc", target="card", relation="offers", confidence=0.95,
                                    sources=[Source(candidate_id="again", evidence="ev2")]))
    sub = store.neighborhood(ws, ["card"], depth=1)
    e = [e for e in sub.edges if e.id == eid][0]
    assert e.confidence == 0.95 and len(e.sources) == 2


def test_neighborhood_and_relation_filter(store, ws):
    build(store, ws)
    sub = store.neighborhood(ws, ["hdfc"], depth=1)
    assert {x.id for x in sub.nodes} == {"hdfc", "rbi", "card"}
    sub2 = store.neighborhood(ws, ["hdfc"], depth=2)
    assert "md" in {x.id for x in sub2.nodes}
    sub3 = store.neighborhood(ws, ["hdfc"], depth=2, relations={"offers"})
    assert {x.id for x in sub3.nodes} == {"hdfc", "card"}


def test_execute_plan(store, ws):
    build(store, ws)
    plan = QueryPlan(start_classes=["FinancialInstitution"], start_names=["hdfc bank ltd"],
                     hops=[Hop(relation="regulatedBy"), Hop(relation="issuedBy", direction="in")])
    sub = store.execute_plan(ws, plan)
    assert sub.result_ids == ["md"]
    assert {e.relation for e in sub.edges} == {"regulatedBy", "issuedBy"}
    f = store.execute_plan(ws, QueryPlan(start_classes=["FinancialProduct"],
                                         filters=[Filter(property="interestRate", op="gt", value=3)]))
    assert f.result_ids == ["card"]
    c = store.execute_plan(ws, QueryPlan(filters=[Filter(property="name", op="contains", value="Reserve")]))
    assert c.result_ids == ["rbi"]


def test_isolation_delete_stats(store, ws):
    build(store, ws)
    other = ws + "x"
    try:
        assert store.get_node(other, "hdfc") is None
        assert store.stats(other)["nodes"] == 0
        st = store.stats(ws)
        assert st["nodes"] == 4 and st["edges"] == 3 and st["by_class"]["Regulator"] == 1
        assert store.delete_node(ws, "rbi")
        assert store.stats(ws)["edges"] == 1
        assert not store.delete_node(ws, "rbi")
        exp = store.export(ws)
        assert len(exp.nodes) == 3 and len(exp.edges) == 1
    finally:
        store.clear(other)
