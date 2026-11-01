"""In-memory graph store — for unit tests and quick local runs (not persistent)."""

from __future__ import annotations

import threading
from collections import Counter
from typing import Any

from ..pipeline.normalize import normalize_name
from .base import (
    GraphEdge,
    GraphNode,
    GraphStore,
    QueryPlan,
    Subgraph,
    merge_aliases,
    merge_sources,
)


def _match_filter(node: GraphNode, f) -> bool:
    v = node.properties.get(f.property) if f.property != "name" else node.name
    if v is None:
        return False
    if f.op == "eq":
        return str(v).lower() == str(f.value).lower()
    if f.op == "contains":
        return str(f.value).lower() in str(v).lower()
    try:
        if f.op == "gt":
            return v > type(v)(f.value)
        if f.op == "lt":
            return v < type(v)(f.value)
    except (TypeError, ValueError):
        return False
    return False


class MemoryGraphStore(GraphStore):
    def __init__(self) -> None:
        self._nodes: dict[str, dict[str, GraphNode]] = {}
        self._edges: dict[str, dict[str, GraphEdge]] = {}
        self._lock = threading.RLock()

    def _n(self, ws: str) -> dict[str, GraphNode]:
        return self._nodes.setdefault(ws, {})

    def _e(self, ws: str) -> dict[str, GraphEdge]:
        return self._edges.setdefault(ws, {})

    def upsert_node(self, ws: str, node: GraphNode) -> GraphNode:
        with self._lock:
            cur = self._n(ws).get(node.id)
            if cur:
                node = GraphNode(
                    id=node.id, class_name=node.class_name, name=cur.name,
                    properties={**cur.properties, **node.properties},
                    aliases=merge_aliases(cur.aliases, [node.name, *node.aliases], cur.name),
                    sources=merge_sources(cur.sources, node.sources),
                )
            self._n(ws)[node.id] = node
            return node

    def upsert_edge(self, ws: str, edge: GraphEdge) -> GraphEdge:
        with self._lock:
            if edge.source not in self._n(ws) or edge.target not in self._n(ws):
                raise KeyError("edge endpoints must exist")
            cur = self._e(ws).get(edge.id)
            if cur:
                edge = edge.model_copy(update={
                    "sources": merge_sources(cur.sources, edge.sources),
                    "confidence": max(cur.confidence, edge.confidence),
                })
            self._e(ws)[edge.id] = edge
            return edge

    def get_nodes(self, ws: str, ids: list[str]) -> list[GraphNode]:
        n = self._n(ws)
        return [n[i] for i in ids if i in n]

    def neighborhood(self, ws, seed_ids, depth=1, relations=None, limit=300) -> Subgraph:
        nodes = self._n(ws)
        frontier = {i for i in seed_ids if i in nodes}
        seen_nodes = set(frontier)
        seen_edges: dict[str, GraphEdge] = {}
        for _ in range(max(depth, 0)):
            nxt = set()
            for e in self._e(ws).values():
                if relations and e.relation not in relations:
                    continue
                if e.source in frontier or e.target in frontier:
                    seen_edges[e.id] = e
                    for end in (e.source, e.target):
                        if end not in seen_nodes:
                            nxt.add(end)
                if len(seen_nodes) + len(nxt) >= limit:
                    break
            seen_nodes |= nxt
            frontier = nxt
            if not frontier:
                break
        keep = list(seen_nodes)[:limit]
        ks = set(keep)
        return Subgraph(
            nodes=[nodes[i] for i in keep],
            edges=[e for e in seen_edges.values() if e.source in ks and e.target in ks],
            result_ids=[i for i in seed_ids if i in nodes],
        )

    def execute_plan(self, ws: str, plan: QueryPlan) -> Subgraph:
        nodes = self._n(ws)
        cur = list(nodes.values())
        if plan.start_ids:
            cur = [n for n in cur if n.id in set(plan.start_ids)]
        if plan.start_classes:
            cur = [n for n in cur if n.class_name in set(plan.start_classes)]
        if plan.start_names:
            norms = {normalize_name(x) for x in plan.start_names}
            cur = [n for n in cur if normalize_name(n.name) in norms
                   or any(normalize_name(a) in norms for a in n.aliases)]
        for f in plan.filters:
            cur = [n for n in cur if _match_filter(n, f)]
        all_nodes = {n.id: n for n in cur}
        all_edges: dict[str, GraphEdge] = {}
        frontier = [n.id for n in cur]
        for hop in plan.hops:
            nxt: list[str] = []
            fset = set(frontier)
            for e in self._e(ws).values():
                if e.relation != hop.relation:
                    continue
                pairs = []
                if hop.direction in ("out", "both") and e.source in fset:
                    pairs.append(e.target)
                if hop.direction in ("in", "both") and e.target in fset:
                    pairs.append(e.source)
                for t in pairs:
                    tn = nodes[t]
                    if hop.target_classes and tn.class_name not in hop.target_classes:
                        continue
                    all_edges[e.id] = e
                    all_nodes[t] = tn
                    nxt.append(t)
            frontier = list(dict.fromkeys(nxt))
        result = frontier[: plan.limit]
        return Subgraph(nodes=list(all_nodes.values())[: plan.limit * 4],
                        edges=list(all_edges.values()), result_ids=result)

    def delete_node(self, ws: str, id_: str) -> bool:
        with self._lock:
            if id_ not in self._n(ws):
                return False
            del self._n(ws)[id_]
            for eid in [k for k, e in self._e(ws).items() if id_ in (e.source, e.target)]:
                del self._e(ws)[eid]
            return True

    def delete_edge(self, ws: str, id_: str) -> bool:
        with self._lock:
            return self._e(ws).pop(id_, None) is not None

    def export(self, ws: str, limit: int = 5000) -> Subgraph:
        nodes = list(self._n(ws).values())[:limit]
        ids = {n.id for n in nodes}
        edges = [e for e in self._e(ws).values() if e.source in ids and e.target in ids]
        return Subgraph(nodes=nodes, edges=edges)

    def nodes_of_classes(self, ws: str, classes: list[str], limit: int) -> list[GraphNode]:
        want = set(classes)
        out = []
        for n in self._n(ws).values():
            if not want or n.class_name in want:
                out.append(n)
                if len(out) >= limit:
                    break
        return out

    def edges_among(self, ws: str, ids: list[str]) -> list[GraphEdge]:
        keep = set(ids)
        return [e for e in self._e(ws).values() if e.source in keep and e.target in keep]

    def stats(self, ws: str) -> dict[str, Any]:
        return {
            "nodes": len(self._n(ws)),
            "edges": len(self._e(ws)),
            "by_class": dict(Counter(n.class_name for n in self._n(ws).values())),
            "by_relation": dict(Counter(e.relation for e in self._e(ws).values())),
        }

    def clear(self, ws: str) -> None:
        self._nodes.pop(ws, None)
        self._edges.pop(ws, None)
