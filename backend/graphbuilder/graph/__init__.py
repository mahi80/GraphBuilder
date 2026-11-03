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
    if s.graph_backend == "cosmos":
        from .cosmos_gremlin import CosmosGremlinGraphStore

        if not (s.cosmos_gremlin_host and s.cosmos_key):
            raise RuntimeError("GB_COSMOS_GREMLIN_HOST and GB_COSMOS_KEY are required when GB_GRAPH_BACKEND=cosmos")
        return CosmosGremlinGraphStore(s.cosmos_gremlin_host, s.cosmos_key, s.cosmos_database, graphs=s.cosmos_graphs,
                                       partition_key=s.cosmos_partition_key, concurrency=s.cosmos_concurrency,
                                       pk_lookups=s.cosmos_pk_lookups)
    from .gremlin import GremlinGraphStore

    if s.graph_backend == "neptune":
        if not s.neptune_endpoint:
            raise RuntimeError("GB_NEPTUNE_ENDPOINT is required when GB_GRAPH_BACKEND=neptune")
        return GremlinGraphStore.for_neptune(
            s.neptune_endpoint, s.neptune_port, s.aws_region, iam_auth=s.neptune_iam_auth
        )
    return GremlinGraphStore(s.gremlin_url)


__all__ = ["GraphEdge", "GraphNode", "GraphStore", "QueryPlan", "Source", "Subgraph", "get_graph_store"]
