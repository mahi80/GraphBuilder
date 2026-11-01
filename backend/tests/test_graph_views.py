"""Big-graph views: class-level overview and the light skeleton (memory store, API, and the Cosmos adapter)."""

from graphbuilder.graph.base import GraphEdge, GraphNode, edge_id
from graphbuilder.graph.memory import MemoryGraphStore

from .test_rag import FakeCosmos, _build


def _fill(st):
    tasks = [GraphNode(id=f"n_{i:04x}aaaaaaaaaaaaaaaaaaaa", class_name="Task", name=f"task {i}",
                       properties={"secret": "x" * 50}) for i in range(30)]
    prods = [GraphNode(id=f"n_{i:04x}bbbbbbbbbbbbbbbbbbbb", class_name="Product", name=f"prod {i}") for i in range(3)]
    for n in tasks + prods:
        st.upsert_node("w", n)
    for i, t in enumerate(tasks):
        p = prods[i % 3]
        st.upsert_edge("w", GraphEdge(id=edge_id("w", t.id, "appliesTo", p.id), source=t.id, target=p.id,
                                      relation="appliesTo"))
    return tasks, prods


def _check(st):
    sk = st.skeleton("w", ["Product"], limit=100)
    assert {n.class_name for n in sk.nodes} == {"Product"} and not sk.edges         # no edges among products
    sk = st.skeleton("w", ["Product"], limit=100, neighbors=True)
    assert len(sk.nodes) == 33 and len(sk.edges) == 30                             # tasks pulled in as neighbours
    sk = st.skeleton("w", [], limit=10)
    assert len(sk.nodes) == 10 and sk.truncated
    assert all(set(n.model_dump()) == {"id", "class_name", "name"} for n in sk.nodes)   # no properties shipped
    ids = {n.id for n in sk.nodes}
    assert all(e.source in ids and e.target in ids for e in sk.edges)


def test_skeleton_memory_store():
    st = MemoryGraphStore()
    _fill(st)
    _check(st)


def test_skeleton_cosmos_adapter():
    from graphbuilder.graph.cosmos_gremlin import CosmosGremlinGraphStore

    st = CosmosGremlinGraphStore("a.gremlin.cosmos.azure.com", "k", "db", graphs={"w": "g"}, submit=FakeCosmos())
    _fill(st)
    _check(st)


def test_overview_and_skeleton_api(client, tmp_path):
    _build(client, tmp_path)
    ov = client.get("/api/workspaces/bank/graph/overview").json()
    counts = {n["class_name"]: n["count"] for n in ov["nodes"]}
    assert sum(counts.values()) == ov["total_nodes"] > 0
    rel = next(e for e in ov["edges"] if e["relation"] == "regulatedBy")
    assert rel["count"] >= 1 and rel["target"] == "Regulator"
    assert {e["source"] for e in ov["edges"]} | {e["target"] for e in ov["edges"]} <= set(counts)
    sk = client.get("/api/workspaces/bank/graph/skeleton", params={"classes": "Regulator", "neighbors": True}).json()
    assert any(n["class_name"] == "Regulator" for n in sk["nodes"]) and len(sk["nodes"]) > 1
    assert "properties" not in sk["nodes"][0]
