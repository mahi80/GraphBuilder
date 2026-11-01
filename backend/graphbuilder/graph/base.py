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

    def ping(self) -> bool:
        return True

    def close(self) -> None:  # pragma: no cover - default no-op
        return None
