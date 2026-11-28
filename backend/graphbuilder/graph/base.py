"""Graph store abstraction. Implementations: in-memory (tests/dev) and Gremlin (TinkerPop / Amazon Neptune)."""

from __future__ import annotations

import hashlib
from abc import ABC, abstractmethod
from typing import Any, Literal

from pydantic import BaseModel, Field

MAX_SOURCES = 25  # cap provenance entries kept on a single element


class Source(BaseModel):
    candidate_id: str = ""
    document_id: str = ""
    chunk_id: str = ""
    evidence: str = ""
    confidence: float = 0.0
    approved_by: str = ""


class GraphNode(BaseModel):
    id: str
    class_name: str
    name: str
    properties: dict[str, Any] = Field(default_factory=dict)
    aliases: list[str] = Field(default_factory=list)
    sources: list[Source] = Field(default_factory=list)


class GraphEdge(BaseModel):
    id: str
    source: str
    target: str
    relation: str
    view: str = "entity"
    confidence: float = 0.0
    sources: list[Source] = Field(default_factory=list)


class Filter(BaseModel):
    property: str
    op: Literal["eq", "contains", "gt", "lt"] = "eq"
    value: str | int | float | bool


class Hop(BaseModel):
    relation: str
    direction: Literal["out", "in", "both"] = "out"
    target_classes: list[str] = Field(default_factory=list)  # empty = any


class QueryPlan(BaseModel):
    """A safe, structured traversal (compiled to Gremlin) — used instead of executing LLM-written Gremlin."""

    start_classes: list[str] = Field(default_factory=list)
    start_names: list[str] = Field(default_factory=list)  # matched on normalized name
    start_ids: list[str] = Field(default_factory=list)
    filters: list[Filter] = Field(default_factory=list)
    hops: list[Hop] = Field(default_factory=list, max_length=4)
    limit: int = Field(default=50, ge=1, le=500)


class Subgraph(BaseModel):
    nodes: list[GraphNode] = Field(default_factory=list)
    edges: list[GraphEdge] = Field(default_factory=list)
    result_ids: list[str] = Field(default_factory=list)


class LightNode(BaseModel):
    """What a big canvas needs per node: no properties or provenance (those load on click)."""

    id: str
    class_name: str
    name: str


class LightEdge(BaseModel):
    source: str
    target: str
    relation: str


class Skeleton(BaseModel):
    nodes: list[LightNode] = Field(default_factory=list)
    edges: list[LightEdge] = Field(default_factory=list)
    truncated: bool = False


def to_skeleton(nodes: list[GraphNode], edges: list[GraphEdge], limit: int) -> Skeleton:
    ids = {n.id for n in nodes}
    return Skeleton(nodes=[LightNode(id=n.id, class_name=n.class_name, name=n.name) for n in nodes],
                    edges=[LightEdge(source=e.source, target=e.target, relation=e.relation)
                           for e in edges if e.source in ids and e.target in ids],
                    truncated=len(nodes) >= limit)


def node_id(workspace_id: str, class_root: str, norm_name: str) -> str:
    h = hashlib.sha256(f"{workspace_id}|{class_root}|{norm_name}".encode()).hexdigest()[:24]
    return f"n_{h}"


def edge_id(workspace_id: str, source: str, relation: str, target: str) -> str:
    h = hashlib.sha256(f"{workspace_id}|{source}|{relation}|{target}".encode()).hexdigest()[:24]
    return f"e_{h}"


def merge_sources(old: list[Source], new: list[Source]) -> list[Source]:
    seen = {(s.candidate_id, s.evidence) for s in old}
    out = list(old)
    for s in new:
        if (s.candidate_id, s.evidence) not in seen:
            out.append(s)
            seen.add((s.candidate_id, s.evidence))
    return out[-MAX_SOURCES:]


def merge_aliases(old: list[str], new: list[str], name: str) -> list[str]:
    out = [a for a in old if a != name]
    for a in new:
        if a and a != name and a not in out:
            out.append(a)
    return out[:50]


class GraphStore(ABC):
    @abstractmethod
    def upsert_node(self, ws: str, node: GraphNode) -> GraphNode: ...

    @abstractmethod
    def upsert_edge(self, ws: str, edge: GraphEdge) -> GraphEdge: ...

    @abstractmethod
    def get_nodes(self, ws: str, ids: list[str]) -> list[GraphNode]: ...

    def get_node(self, ws: str, id_: str) -> GraphNode | None:
        got = self.get_nodes(ws, [id_])
        return got[0] if got else None

    @abstractmethod
    def neighborhood(
        self, ws: str, seed_ids: list[str], depth: int = 1,
        relations: set[str] | None = None, limit: int = 300,
    ) -> Subgraph: ...

    @abstractmethod
    def execute_plan(self, ws: str, plan: QueryPlan) -> Subgraph: ...

    @abstractmethod
    def delete_node(self, ws: str, id_: str) -> bool: ...

    @abstractmethod
    def delete_edge(self, ws: str, id_: str) -> bool: ...

    @abstractmethod
    def export(self, ws: str, limit: int = 5000) -> Subgraph: ...

    @abstractmethod
    def stats(self, ws: str) -> dict[str, Any]: ...

    @abstractmethod
    def clear(self, ws: str) -> None: ...

    def nodes_of_classes(self, ws: str, classes: list[str], limit: int) -> list[GraphNode]:
        """Up to `limit` nodes whose class is in `classes` (all classes when empty). Stores override with a
        server-side label filter; this default scans an export."""
        got = self.export(ws, limit if not classes else max(limit * 20, 100_000)).nodes
        return [n for n in got if not classes or n.class_name in classes][:limit]

    def edges_among(self, ws: str, ids: list[str]) -> list[GraphEdge]:
        """Edges whose both ends are in `ids` (stores override with batched out-edge queries)."""
        keep = set(ids)
        sub = self.neighborhood(ws, ids, depth=1, limit=len(ids) * 50 + 1)
        return [e for e in sub.edges if e.source in keep and e.target in keep]

    def skeleton(self, ws: str, classes: list[str] | None = None, limit: int = 20_000,
                 neighbors: bool = False) -> Skeleton:
        """Ids, names, classes and edges only, for the large-graph canvas (properties load on click).

        With `neighbors`, nodes of the chosen classes are joined by their 1-hop neighbours (still capped at limit)."""
        nodes = {n.id: n for n in self.nodes_of_classes(ws, list(classes or []), limit)}
        if neighbors and nodes and len(nodes) < limit:
            sub = self.neighborhood(ws, list(nodes)[:5000], depth=1, limit=limit)
            for n in sub.nodes:
                if len(nodes) >= limit:
                    break
                nodes.setdefault(n.id, n)
        return to_skeleton(list(nodes.values()), self.edges_among(ws, list(nodes)), limit)

    def bulk_upsert(self, ws: str, nodes: list[GraphNode], edges: list[GraphEdge]) -> dict[str, int]:
        """Write many elements; stores override this with parallel / batched writes."""
        errs = 0
        for n in nodes:
            self.upsert_node(ws, n)
        for e in edges:
            try:
                self.upsert_edge(ws, e)
            except KeyError:
                errs += 1
        return {"nodes": len(nodes), "edges": len(edges) - errs, "edge_errors": errs}

    def upsert_many(self, ws: str, nodes: list[GraphNode],
                    edges: list[GraphEdge]) -> tuple[dict[str, GraphNode], dict[str, str]]:
        """Nodes first, then edges. Returns (written nodes by id, {edge id: error} for edges whose endpoints are
        missing). Any other failure raises, so the caller's transaction rolls back and the batch can be retried
        (writes are idempotent upserts). Stores override this with parallel writes."""
        written = {n.id: self.upsert_node(ws, n) for n in nodes}
        errors: dict[str, str] = {}
        for e in edges:
            try:
                self.upsert_edge(ws, e)
            except KeyError as ex:
                errors[e.id] = str(ex).strip("'\"") or "edge endpoints must exist"
        return written, errors

    def edges_of(self, ws: str, id_: str, limit: int = 100_000) -> list[GraphEdge]:
        """Every edge that starts or ends at one node (both directions, self-loops included), sorted by id.

        Built on `neighborhood`, so it works on every store; stores may override it with a direct edge query."""
        sub = self.neighborhood(ws, [id_], depth=1, limit=limit)
        return sorted((e for e in sub.edges if id_ in (e.source, e.target)), key=lambda e: e.id)

    def replace_node(self, ws: str, node: GraphNode) -> GraphNode:
        """Set a node to exactly `node` (upsert only ever adds properties, aliases and provenance).

        The node is dropped and written again, then its edges are put back unchanged. Edges whose other end no
        longer exists are skipped."""
        edges = self.edges_of(ws, node.id)
        self.delete_node(ws, node.id)
        out = self.upsert_node(ws, node)
        for e in edges:
            try:
                self.upsert_edge(ws, e)
            except KeyError:
                continue
        return out

    def replace_edge(self, ws: str, edge: GraphEdge) -> GraphEdge:
        """Set an edge to exactly `edge` (upsert only ever adds provenance and raises confidence)."""
        self.delete_edge(ws, edge.id)
        return self.upsert_edge(ws, edge)

    def ping(self) -> bool:
        return True

    def close(self) -> None:  # pragma: no cover - default no-op
        return None
