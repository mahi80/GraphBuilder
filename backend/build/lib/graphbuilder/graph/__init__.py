from __future__ import annotations

from functools import lru_cache

from ..config import get_settings
from .base import GraphEdge, GraphNode, GraphStore, QueryPlan, Source, Subgraph


@lru_cache
def get_graph_store() -> GraphStore:
    s = get_settings()
    if s.graph_backend == "memory":
        from .memory import MemoryGraphStore

        return MemoryGraphStore()
    from .gremlin import GremlinGraphStore

    if s.graph_backend == "neptune":
        if not s.neptune_endpoint:
            raise RuntimeError("GB_NEPTUNE_ENDPOINT is required when GB_GRAPH_BACKEND=neptune")
        return GremlinGraphStore.for_neptune(
            s.neptune_endpoint, s.neptune_port, s.aws_region, iam_auth=s.neptune_iam_auth
        )
    return GremlinGraphStore(s.gremlin_url)


__all__ = ["GraphEdge", "GraphNode", "GraphStore", "QueryPlan", "Source", "Subgraph", "get_graph_store"]
