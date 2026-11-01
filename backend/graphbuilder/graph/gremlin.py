"""Gremlin graph store — works with Amazon Neptune (IAM SigV4 auth) and Apache TinkerPop Gremlin Server.

Data model on the property graph:
  vertex label = ontology class; T.id = deterministic node id
  reserved vertex props: _ws (tenant), _name, _norm, _anorm ("|alias|alias|"), _aliases (json), _sources (json)
  user properties are stored as plain single-cardinality properties
  edge label = ontology relation; reserved edge props: _ws, _view, _confidence, _sources (json)

Neptune only supports primitive property values, so lists are JSON-encoded strings.
Every traversal is scoped by `_ws` so multiple workspaces can share a cluster.
"""

from __future__ import annotations

import json
import logging
import threading
from collections import Counter
from collections.abc import Callable
from typing import Any, TypeVar

from gremlin_python.driver.driver_remote_connection import DriverRemoteConnection
from gremlin_python.process.anonymous_traversal import traversal
from gremlin_python.process.graph_traversal import GraphTraversalSource, __
from gremlin_python.process.traversal import Cardinality, Direction, P, T, TextP

from ..pipeline.normalize import normalize_name
from .base import (
    GraphEdge,
    GraphNode,
    GraphStore,
    QueryPlan,
    Source,
    Subgraph,
    merge_aliases,
    merge_sources,
)

log = logging.getLogger(__name__)
R = TypeVar("R")
single = Cardinality.single
RESERVED_V = {"_ws", "_name", "_norm", "_anorm", "_aliases", "_sources"}
BATCH = 200


def _neptune_headers(host: str, port: int, region: str) -> dict[str, str]:
    import boto3
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest

    creds = boto3.Session().get_credentials()
    if creds is None:
        raise RuntimeError("No AWS credentials available for Neptune IAM auth")
    req = AWSRequest(method="GET", url=f"https://{host}:{port}/gremlin", data=None)
    SigV4Auth(creds.get_frozen_credentials(), "neptune-db", region).add_auth(req)
    return dict(req.headers.items())


def _chunks(xs: list[str], n: int = BATCH):
    for i in range(0, len(xs), n):
        yield xs[i : i + n]


def _sources(raw: Any) -> list[Source]:
    if not raw:
        return []
    try:
        return [Source.model_validate(x) for x in json.loads(raw)]
    except (ValueError, TypeError):
        return []


def _dump_sources(srcs: list[Source]) -> str:
    return json.dumps([s.model_dump() for s in srcs], ensure_ascii=False)


def _vertex_from_map(m: dict[Any, Any]) -> GraphNode:
    props = {k: v for k, v in m.items() if isinstance(k, str) and k not in RESERVED_V}
    try:
        aliases = json.loads(m.get("_aliases") or "[]")
    except ValueError:
        aliases = []
    return GraphNode(
        id=str(m[T.id]), class_name=str(m[T.label]), name=str(m.get("_name", "")),
        properties=props, aliases=aliases, sources=_sources(m.get("_sources")),
    )


def _edge_from_map(m: dict[Any, Any]) -> GraphEdge:
    out_v, in_v = m[Direction.OUT], m[Direction.IN]
    return GraphEdge(
        id=str(m[T.id]), relation=str(m[T.label]),
        source=str(out_v[T.id]), target=str(in_v[T.id]),
        view=str(m.get("_view", "entity")), confidence=float(m.get("_confidence", 0.0) or 0.0),
        sources=_sources(m.get("_sources")),
    )


def _is_edge_map(m: Any) -> bool:
    return isinstance(m, dict) and Direction.IN in m


class GremlinGraphStore(GraphStore):
    def __init__(
        self, url: str, headers_factory: Callable[[], dict[str, str]] | None = None, pool_size: int = 8
    ) -> None:
        self._url = url
        self._headers_factory = headers_factory
        self._pool_size = pool_size
        self._lock = threading.Lock()
        self._conn: DriverRemoteConnection | None = None
        self._g: GraphTraversalSource | None = None

    @classmethod
    def for_neptune(cls, endpoint: str, port: int, region: str, iam_auth: bool = True) -> GremlinGraphStore:
        url = f"wss://{endpoint}:{port}/gremlin"
        factory = (lambda: _neptune_headers(endpoint, port, region)) if iam_auth else None
        return cls(url, headers_factory=factory)

    # ── connection management (re-signs SigV4 headers on reconnect) ──────
    def _connect(self) -> GraphTraversalSource:
        with self._lock:
            if self._g is None:
                headers = self._headers_factory() if self._headers_factory else None
                self._conn = DriverRemoteConnection(self._url, "g", headers=headers, pool_size=self._pool_size)
                self._g = traversal().with_remote(self._conn)
            return self._g

    def _reset(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:  # pragma: no cover
                    pass
            self._conn, self._g = None, None

    def _run(self, fn: Callable[[GraphTraversalSource], R]) -> R:
        try:
            return fn(self._connect())
        except Exception as e:
            msg = str(e)
            # connection-level failures: reconnect once (fresh SigV4 signature, new pool)
            if any(s in msg for s in ("closed", "Connection", "403", "Expired", "timeout", "ConnectionReset")):
                log.warning("gremlin: reconnecting after error: %s", msg[:200])
                self._reset()
                return fn(self._connect())
            raise

    def close(self) -> None:
        self._reset()

    def ping(self) -> bool:
        try:
            return self._run(lambda g: g.inject(1).next()) == 1
        except Exception:
            return False

    # ── writes ───────────────────────────────────────────────────────────
    def upsert_node(self, ws: str, node: GraphNode) -> GraphNode:
        existing = self.get_node(ws, node.id)
        if existing:
            merged = GraphNode(
                id=node.id, class_name=existing.class_name, name=existing.name,
                properties={**existing.properties, **node.properties},
                aliases=merge_aliases(existing.aliases, [node.name, *node.aliases], existing.name),
                sources=merge_sources(existing.sources, node.sources),
            )
        else:
            merged = node.model_copy(update={"aliases": merge_aliases([], node.aliases, node.name)})
        anorm = "|" + "|".join(normalize_name(a) for a in merged.aliases) + "|"

        def write(g: GraphTraversalSource) -> None:
            t = (
                g.V(merged.id).fold()
                .coalesce(__.unfold(), __.addV(merged.class_name).property(T.id, merged.id))
                .property(single, "_ws", ws)
                .property(single, "_name", merged.name)
                .property(single, "_norm", normalize_name(merged.name))
                .property(single, "_anorm", anorm)
                .property(single, "_aliases", json.dumps(merged.aliases, ensure_ascii=False))
                .property(single, "_sources", _dump_sources(merged.sources))
            )
            for k, v in merged.properties.items():
                if v is not None and not k.startswith("_"):
                    t = t.property(single, k, v)
            t.iterate()

        self._run(write)
        return merged

    def upsert_edge(self, ws: str, edge: GraphEdge) -> GraphEdge:
        ends = {n.id for n in self.get_nodes(ws, [edge.source, edge.target])}
        if edge.source not in ends or edge.target not in ends:
            raise KeyError("edge endpoints must exist")
        cur = self._run(lambda g: g.E(edge.id).has("_ws", ws).elementMap().toList())
        if cur:
            old = _edge_from_map(cur[0])
            edge = edge.model_copy(update={
                "sources": merge_sources(old.sources, edge.sources),
                "confidence": max(old.confidence, edge.confidence),
            })

        def write(g: GraphTraversalSource) -> None:
            (
                g.E(edge.id).fold()
                .coalesce(
                    __.unfold(),
                    __.addE(edge.relation).from_(__.V(edge.source)).to(__.V(edge.target)).property(T.id, edge.id),
                )
                .property("_ws", ws)
                .property("_view", edge.view)
                .property("_confidence", float(edge.confidence))
                .property("_sources", _dump_sources(edge.sources))
                .iterate()
            )

        self._run(write)
        return edge

    def delete_node(self, ws: str, id_: str) -> bool:
        if not self.get_node(ws, id_):
            return False
        self._run(lambda g: g.V(id_).has("_ws", ws).drop().iterate())
        return True

    def delete_edge(self, ws: str, id_: str) -> bool:
        n = self._run(lambda g: g.E(id_).has("_ws", ws).count().next())
        if not n:
            return False
        self._run(lambda g: g.E(id_).has("_ws", ws).drop().iterate())
        return True

    def clear(self, ws: str) -> None:
        self._run(lambda g: g.V().has("_ws", ws).drop().iterate())

    # ── reads ────────────────────────────────────────────────────────────
    def get_nodes(self, ws: str, ids: list[str]) -> list[GraphNode]:
        ids = [i for i in dict.fromkeys(ids) if i]
        out: list[GraphNode] = []
        for batch in _chunks(ids):
            maps = self._run(lambda g, b=batch: g.V(*b).has("_ws", ws).elementMap().toList())
            out += [_vertex_from_map(m) for m in maps]
        order = {i: k for k, i in enumerate(ids)}
        return sorted(out, key=lambda n: order.get(n.id, 0))

    def neighborhood(self, ws, seed_ids, depth=1, relations=None, limit=300) -> Subgraph:
        seeds = [n.id for n in self.get_nodes(ws, seed_ids)]
        seen_nodes: set[str] = set(seeds)
        edges: dict[str, GraphEdge] = {}
        frontier = list(seeds)
        rels = sorted(relations) if relations else []
        for _ in range(max(depth, 0)):
            nxt: list[str] = []
            for batch in _chunks(frontier):
                def q(g, b=batch):
                    t = g.V(*b).has("_ws", ws)
                    t = t.bothE(*rels) if rels else t.bothE()
                    return t.has("_ws", ws).limit(limit).elementMap().toList()

                for m in self._run(q):
                    e = _edge_from_map(m)
                    edges[e.id] = e
                    for end in (e.source, e.target):
                        if end not in seen_nodes:
                            seen_nodes.add(end)
                            nxt.append(end)
                if len(seen_nodes) >= limit:
                    break
            frontier = nxt
            if not frontier or len(seen_nodes) >= limit:
                break
        nodes = self.get_nodes(ws, list(seen_nodes)[:limit])
        ids = {n.id for n in nodes}
        return Subgraph(
            nodes=nodes,
            edges=[e for e in edges.values() if e.source in ids and e.target in ids],
            result_ids=seeds,
        )

    def execute_plan(self, ws: str, plan: QueryPlan) -> Subgraph:
        def q(g: GraphTraversalSource):
            t = g.V(*plan.start_ids) if plan.start_ids else g.V()
            t = t.has("_ws", ws)
            if plan.start_classes:
                t = t.hasLabel(*plan.start_classes)
            if plan.start_names:
                norms = [normalize_name(n) for n in plan.start_names]
                t = t.or_(
                    __.has("_norm", P.within(*norms)),
                    *[__.has("_anorm", TextP.containing(f"|{n}|")) for n in norms],
                )
            for f in plan.filters:
                key = "_name" if f.property == "name" else f.property
                if f.op == "eq":
                    t = t.has(key, f.value)
                elif f.op == "contains":
                    t = t.has(key, TextP.containing(str(f.value)))
                elif f.op == "gt":
                    t = t.has(key, P.gt(f.value))
                elif f.op == "lt":
                    t = t.has(key, P.lt(f.value))
            for hop in plan.hops:
                if hop.direction == "out":
                    t = t.outE(hop.relation).has("_ws", ws).inV()
                elif hop.direction == "in":
                    t = t.inE(hop.relation).has("_ws", ws).outV()
                else:
                    t = t.bothE(hop.relation).has("_ws", ws).otherV()
                if hop.target_classes:
                    t = t.hasLabel(*hop.target_classes)
            return t.limit(plan.limit).path().by(__.elementMap()).toList()

        paths = self._run(q)
        nodes: dict[str, GraphNode] = {}
        edges: dict[str, GraphEdge] = {}
        result: list[str] = []
        for p in paths:
            objs = list(getattr(p, "objects", p))
            for o in objs:
                if _is_edge_map(o):
                    e = _edge_from_map(o)
                    edges[e.id] = e
                elif isinstance(o, dict):
                    n = _vertex_from_map(o)
                    nodes[n.id] = n
            if objs and isinstance(objs[-1], dict) and not _is_edge_map(objs[-1]):
                result.append(str(objs[-1][T.id]))
        return Subgraph(nodes=list(nodes.values()), edges=list(edges.values()),
                        result_ids=list(dict.fromkeys(result)))

    def export(self, ws: str, limit: int = 5000) -> Subgraph:
        vmaps = self._run(lambda g: g.V().has("_ws", ws).limit(limit).elementMap().toList())
        nodes = [_vertex_from_map(m) for m in vmaps]
        ids = {n.id for n in nodes}
        emaps = self._run(lambda g: g.E().has("_ws", ws).limit(limit * 3).elementMap().toList())
        edges = [e for e in (_edge_from_map(m) for m in emaps) if e.source in ids and e.target in ids]
        return Subgraph(nodes=nodes, edges=edges)

    def nodes_of_classes(self, ws: str, classes: list[str], limit: int) -> list[GraphNode]:
        def run(g):
            t = g.V().has("_ws", ws)
            if classes:
                t = t.hasLabel(*classes)
            return t.limit(limit).project("id", "label", "name").by(T.id).by(T.label).by(
                __.coalesce(__.values("_name"), __.constant(""))).toList()
        return [GraphNode(id=str(m["id"]), class_name=str(m["label"]), name=str(m["name"]))
                for m in self._run(run)]

    def edges_among(self, ws: str, ids: list[str]) -> list[GraphEdge]:
        keep, out = set(ids), []
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            rows = self._run(lambda g, part=part: g.V(*part).outE().project("id", "label", "s", "t")
                             .by(T.id).by(T.label).by(__.outV().id_()).by(__.inV().id_()).toList())
            out += [GraphEdge(id=str(r["id"]), relation=str(r["label"]), source=str(r["s"]), target=str(r["t"]))
                    for r in rows if str(r["t"]) in keep]
        return out

    def stats(self, ws: str) -> dict[str, Any]:
        by_class = self._run(lambda g: g.V().has("_ws", ws).groupCount().by(T.label).next())
        by_rel = self._run(lambda g: g.E().has("_ws", ws).groupCount().by(T.label).next())
        by_class, by_rel = Counter(dict(by_class or {})), Counter(dict(by_rel or {}))
        return {
            "nodes": sum(by_class.values()), "edges": sum(by_rel.values()),
            "by_class": dict(by_class), "by_relation": dict(by_rel),
        }
