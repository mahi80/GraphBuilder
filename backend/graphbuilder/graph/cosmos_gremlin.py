"""Azure Cosmos DB for Apache Gremlin graph store.

Cosmos differs from TinkerPop/Neptune in ways that shape this adapter (see Microsoft's "Gremlin support" page):
* no bytecode: every query is a *text script* with bindings (values are never concatenated into the script);
* GraphSON v2 only; results come back in Cosmos' JSON shape (id, label, type, properties{k:[{id,value}]}, inV/outV);
* only listed steps are used here (no valueMap / id() / within / lambdas / match / sideEffect);
* vertex properties are list-cardinality, so a value is replaced by dropping it first;
* every vertex carries the container's partition key property (default `pk` = a hash bucket of the id, so large
  graphs spread across physical partitions); edges live in their out-vertex's partition. Because the bucket is
  derived from the id, single-vertex reads and writes add `.has(pk, bucket)` and stay in one partition
  (`pk_lookups=False` turns this off for vertices written by other tools with another partition scheme).

One workspace = one graph container by default (50 indexes -> 50 graphs); GB_COSMOS_GRAPHS overrides the mapping.
Multi-step traversals run hop by hop from the application, which keeps RU cost predictable.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from ..pipeline.normalize import normalize_name
from .base import GraphEdge, GraphNode, GraphStore, QueryPlan, Source, Subgraph, merge_aliases, merge_sources

log = logging.getLogger(__name__)
PROP_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,62}$")
RESERVED = {"_ws", "_name", "_norm", "_aliases", "_sources", "_view", "_confidence"}
ID_BATCH = 100


def bucket(id_: str, n: int = 256) -> str:
    """Partition key value: deterministic from the id, so point reads never need a cross-partition scan."""
    h = id_.split("_", 1)[-1]
    try:
        return format(int(h[:4], 16) % n, "02x")
    except ValueError:
        return format(sum(map(ord, id_)) % n, "02x")


def _first(v: Any) -> Any:
    """Cosmos vertex property: [{"id":..., "value": x}, ...] -> last value."""
    if isinstance(v, list):
        if not v:
            return None
        v = v[-1]
    if isinstance(v, dict) and "value" in v:
        return v["value"]
    return v


def _sources(raw: Any) -> list[Source]:
    try:
        return [Source.model_validate(x) for x in json.loads(raw or "[]")]
    except (ValueError, TypeError):
        return []


def parse_vertex(d: dict[str, Any]) -> GraphNode:
    props = d.get("properties") or {}
    user = {k[2:]: _first(v) for k, v in props.items() if k.startswith("p_")}
    try:
        aliases = json.loads(_first(props.get("_aliases")) or "[]")
    except ValueError:
        aliases = []
    return GraphNode(id=str(d["id"]), class_name=str(d.get("label", "")), name=str(_first(props.get("_name")) or ""),
                     properties=user, aliases=aliases, sources=_sources(_first(props.get("_sources"))))


def parse_edge(d: dict[str, Any]) -> GraphEdge:
    props = d.get("properties") or {}
    return GraphEdge(id=str(d["id"]), source=str(d["outV"]), target=str(d["inV"]), relation=str(d.get("label", "")),
                     view=str(_first(props.get("_view")) or "entity"),
                     confidence=float(_first(props.get("_confidence")) or 0.0),
                     sources=_sources(_first(props.get("_sources"))))


def _is_throttle(e: Exception) -> float | None:
    """Seconds to wait if Cosmos returned 429 (RU budget exhausted), else None."""
    attrs = getattr(e, "status_attributes", None) or {}
    code = attrs.get("x-ms-status-code") or getattr(e, "status_code", None)
    if str(code) == "429" or "RequestRateTooLarge" in str(e) or "429" in str(e)[:200]:
        try:
            return float(attrs.get("x-ms-retry-after-ms", 1000)) / 1000
        except (TypeError, ValueError):
            return 1.0
    return None


def _is_transient(e: Exception) -> float | None:
    """Seconds to wait for a timeout or a transient Cosmos status (408 timeout, 449 retry-with, 503), else None."""
    import concurrent.futures

    if isinstance(e, (TimeoutError, concurrent.futures.TimeoutError)):
        return 2.0
    attrs = getattr(e, "status_attributes", None) or {}
    code = str(attrs.get("x-ms-status-code") or getattr(e, "status_code", "") or "")
    if code in ("408", "449", "503") or any(f"{c}" in str(e)[:200] for c in ("ServiceUnavailable", "RetryWith")):
        return 1.0
    return None


class CosmosGremlinGraphStore(GraphStore):
    def __init__(self, account_host: str, key: str, database: str, *, graphs: dict[str, str] | None = None,
                 partition_key: str = "pk", concurrency: int = 8, submit=None, ping_graph: str = "",
                 pk_lookups: bool = True, timeout_s: float = 120) -> None:
        """account_host: <account>.gremlin.cosmos.azure.com. `submit(graph, script, bindings) -> list` is injectable
        for tests; by default a gremlinpython Client per graph container is used (GraphSON v2, text scripts)."""
        self.host, self.key, self.database = account_host, key, database
        self.graphs = graphs or {}
        if not PROP_RE.match(partition_key):
            raise ValueError(f"invalid partition key property '{partition_key}'")
        self.pk = partition_key
        self.pk_lookups = pk_lookups
        self.timeout_s = timeout_s              # no Gremlin call may hang a worker forever
        self.concurrency = max(1, concurrency)
        self._submit_fn = submit
        self.ping_graph = ping_graph
        self._clients: dict[str, Any] = {}
        self._lock = threading.Lock()

    # ── plumbing ─────────────────────────────────────────────────────────────
    def graph_for(self, ws: str) -> str:
        return self.graphs.get(ws, ws)

    def _client(self, graph: str):
        with self._lock:
            c = self._clients.get(graph)
            if c is None:
                from gremlin_python.driver import client, serializer

                c = client.Client(f"wss://{self.host}:443/", "g", username=f"/dbs/{self.database}/colls/{graph}",
                                  password=self.key, message_serializer=serializer.GraphSONSerializersV2d0(),
                                  pool_size=self.concurrency)
                self._clients[graph] = c
            return c

    def _drop_client(self, graph: str) -> None:
        with self._lock:
            c = self._clients.pop(graph, None)
        if c is not None:
            try:
                c.close()
            except Exception:  # pragma: no cover
                pass

    def q(self, workspace: str, script: str, /, **bindings: Any) -> list[Any]:
        graph = self.graph_for(workspace)
        for attempt in range(8):
            try:
                if self._submit_fn is not None:
                    return list(self._submit_fn(graph, script, bindings))
                return self._client(graph).submit(script, bindings).all().result(timeout=self.timeout_s)
            except Exception as e:
                wait = _is_throttle(e)
                if wait is None and attempt < 4:
                    wait = _is_transient(e)
                    if wait is not None and isinstance(e, TimeoutError):
                        self._drop_client(graph)    # a stuck websocket: reconnect
                if wait is not None and attempt < 7:
                    time.sleep(min(wait * (1 + attempt * 0.5), 30))
                    continue
                if attempt < 2 and ("closed" in str(e).lower() or "connection" in str(e).lower()):
                    self._drop_client(graph)        # Cosmos closes idle websockets after 30 minutes
                    continue
                raise
        return []

    def _one(self, id_var: str, pk_var: str, id_: str, b: dict[str, Any]) -> str:
        """Start a traversal at one vertex; with pk lookups it is a single-partition read."""
        if not self.pk_lookups:
            return f"g.V({id_var})"
        b[pk_var] = bucket(id_)
        return f"g.V({id_var}).has('{self.pk}', {pk_var})"

    # ── reads ────────────────────────────────────────────────────────────────
    def _vertices(self, ws: str, ids: list[str]) -> list[GraphNode]:
        out: list[GraphNode] = []
        ids = list(dict.fromkeys(ids))
        for i in range(0, len(ids), ID_BATCH):
            part = ids[i:i + ID_BATCH]
            args: dict[str, Any] = {f"i{k}": v for k, v in enumerate(part)}
            start = self._one("i0", "pk0", part[0], args) if len(part) == 1 else f"g.V({', '.join(args)})"
            script = f"{start}.has('_ws', ws)"
            out += [parse_vertex(d) for d in self.q(ws, script, ws=ws, **args) if isinstance(d, dict)]
        return out

    def get_nodes(self, ws: str, ids: list[str]) -> list[GraphNode]:
        got = {n.id: n for n in self._vertices(ws, ids)}
        return [got[i] for i in ids if i in got]

    def _edges_of(self, ws: str, ids: list[str], direction: str = "both",
                  relations: set[str] | None = None) -> list[GraphEdge]:
        step = {"out": "outE", "in": "inE", "both": "bothE"}[direction]
        rel_args = {f"r{k}": r for k, r in enumerate(sorted(relations or []))}
        out: list[GraphEdge] = []
        for i in range(0, len(ids), ID_BATCH):
            part = ids[i:i + ID_BATCH]
            args: dict[str, Any] = {f"i{k}": v for k, v in enumerate(part)}
            start = self._one("i0", "pk0", part[0], args) if len(part) == 1 else f"g.V({', '.join(args)})"
            script = f"{start}.has('_ws', ws).{step}({', '.join(rel_args)})"
            out += [parse_edge(d) for d in self.q(ws, script, ws=ws, **args, **rel_args) if isinstance(d, dict)]
        return list({e.id: e for e in out}.values())

    def neighborhood(self, ws, seed_ids, depth=1, relations=None, limit=300) -> Subgraph:
        nodes = {n.id: n for n in self._vertices(ws, list(seed_ids))}
        frontier = list(nodes)
        edges: dict[str, GraphEdge] = {}
        for _ in range(max(depth, 0)):
            if not frontier or len(nodes) >= limit:
                break
            found = self._edges_of(ws, frontier, "both", relations)
            new_ids = []
            for e in found:
                edges[e.id] = e
                for end in (e.source, e.target):
                    if end not in nodes and end not in new_ids:
                        new_ids.append(end)
            new_ids = new_ids[: max(limit - len(nodes), 0)]
            for n in self._vertices(ws, new_ids):
                nodes[n.id] = n
            frontier = new_ids
        keep = set(nodes)
        return Subgraph(nodes=list(nodes.values()),
                        edges=[e for e in edges.values() if e.source in keep and e.target in keep],
                        result_ids=[i for i in seed_ids if i in keep])

    def execute_plan(self, ws: str, plan: QueryPlan) -> Subgraph:
        script, b = "g.V().has('_ws', ws)", {"ws": ws}
        if plan.start_ids:
            ids = {f"i{k}": v for k, v in enumerate(plan.start_ids[:ID_BATCH])}
            script, b = f"g.V({', '.join(ids)}).has('_ws', ws)", {"ws": ws, **ids}
        if plan.start_classes:
            labels = {f"c{k}": v for k, v in enumerate(plan.start_classes)}
            script += f".hasLabel({', '.join(labels)})"
            b.update(labels)
        if plan.start_names:
            names = {f"n{k}": normalize_name(v) for k, v in enumerate(plan.start_names)}
            script += ".or(" + ", ".join(f"has('_norm', {k})" for k in names) + ")"
            b.update(names)
        for k, f in enumerate(plan.filters):
            prop = "_name" if f.property == "name" else f"p_{f.property}"
            if not PROP_RE.match(prop.lstrip("_")):
                continue
            b[f"f{k}"] = f.value
            pred = {"eq": f"f{k}", "contains": f"TextP.containing(f{k})", "gt": f"gt(f{k})", "lt": f"lt(f{k})"}[f.op]
            script += f".has('{prop}', {pred})"
        script += f".limit({int(plan.limit) * 4})"
        start = [parse_vertex(d) for d in self.q(ws, script, **b) if isinstance(d, dict)]
        nodes = {n.id: n for n in start}
        edges: dict[str, GraphEdge] = {}
        frontier = [n.id for n in start]
        for hop in plan.hops:
            found = self._edges_of(ws, frontier, hop.direction, {hop.relation})
            fset, nxt = set(frontier), []
            for e in found:
                ends = []
                if hop.direction in ("out", "both") and e.source in fset:
                    ends.append(e.target)
                if hop.direction in ("in", "both") and e.target in fset:
                    ends.append(e.source)
                for t in ends:
                    edges[e.id] = e
                    nxt.append(t)
            fetched = {n.id: n for n in self._vertices(ws, [t for t in nxt if t not in nodes])}
            nodes.update(fetched)
            frontier = [t for t in dict.fromkeys(nxt)
                        if t in nodes and (not hop.target_classes or nodes[t].class_name in hop.target_classes)]
        return Subgraph(nodes=list(nodes.values())[: plan.limit * 4], edges=list(edges.values()),
                        result_ids=frontier[: plan.limit])

    # ── writes ───────────────────────────────────────────────────────────────
    def upsert_node(self, ws: str, node: GraphNode) -> GraphNode:
        cur = self._vertices(ws, [node.id])
        if cur:
            c = cur[0]
            node = GraphNode(id=node.id, class_name=c.class_name, name=c.name,
                             properties={**c.properties, **node.properties},
                             aliases=merge_aliases(c.aliases, [node.name, *node.aliases], c.name),
                             sources=merge_sources(c.sources, node.sources))
        props: dict[str, Any] = {"_name": node.name, "_norm": normalize_name(node.name),
                                 "_aliases": json.dumps(node.aliases, ensure_ascii=False),
                                 "_sources": json.dumps([s.model_dump() for s in node.sources], ensure_ascii=False)}
        for k, v in node.properties.items():
            if PROP_RE.match(k) and v is not None:
                props[f"p_{k}"] = v if isinstance(v, (str, int, float, bool)) else json.dumps(v, ensure_ascii=False)
        names = list(props)
        b = {f"v{k}": props[n] for k, n in enumerate(names)}
        sets = "".join(f".property('{n}', v{k})" for k, n in enumerate(names))
        if cur:   # list cardinality: drop the old values of the keys we rewrite, then set them
            keys = ", ".join(f"'{n}'" for n in names)
            pb: dict[str, Any] = {}
            start = self._one("vid", "vpk", node.id, pb)
            self.q(ws, f"{start}.has('_ws', ws).properties({keys}).drop()", vid=node.id, ws=ws, **pb)
            self.q(ws, f"{start}.has('_ws', ws){sets}", vid=node.id, ws=ws, **pb, **b)
        else:
            self.q(ws, f"g.addV(lbl).property('id', vid).property('{self.pk}', pk).property('_ws', ws){sets}",
                   lbl=node.class_name, vid=node.id, pk=bucket(node.id), ws=ws, **b)
        return node

    def upsert_edge(self, ws: str, edge: GraphEdge) -> GraphEdge:
        found = [e for e in self._edges_of(ws, [edge.source], "out", {edge.relation}) if e.id == edge.id]
        if found:
            cur = found[0]
            edge = edge.model_copy(update={"sources": merge_sources(cur.sources, edge.sources),
                                           "confidence": max(cur.confidence, edge.confidence)})
        b = {"view": edge.view, "conf": float(edge.confidence),
             "src": json.dumps([s.model_dump() for s in edge.sources], ensure_ascii=False)}
        sets = ".property('_view', view).property('_confidence', conf).property('_sources', src)"
        if found:
            self.q(ws, f"g.E(eid){sets}", eid=edge.id, **b)
        else:
            if len(self._vertices(ws, [edge.source, edge.target])) < 2 and edge.source != edge.target:
                raise KeyError("edge endpoints must exist")
            pb: dict[str, Any] = {}
            src, tgt = self._one("s", "spk", edge.source, pb), self._one("t", "tpk", edge.target, pb)
            self.q(ws, f"{src}.has('_ws', ws).addE(rel).to({tgt}).property('id', eid).property('_ws', ws){sets}",
                   s=edge.source, t=edge.target, rel=edge.relation, eid=edge.id, ws=ws, **pb, **b)
        return edge

    def bulk_upsert(self, ws: str, nodes: list[GraphNode], edges: list[GraphEdge]) -> dict[str, int]:
        """Parallel writes within the RU budget (429s are retried with Cosmos' retry-after)."""
        with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
            list(pool.map(lambda n: self.upsert_node(ws, n), nodes))
            errs = 0
            for r in pool.map(lambda e: self._safe_edge(ws, e), edges):
                errs += 0 if r else 1
        return {"nodes": len(nodes), "edges": len(edges) - errs, "edge_errors": errs}

    def upsert_many(self, ws: str, nodes: list[GraphNode],
                    edges: list[GraphEdge]) -> tuple[dict[str, GraphNode], dict[str, str]]:
        """Parallel within the RU budget: all nodes, then all edges. Only missing endpoints are reported per edge;
        anything else raises (after the 429 retries in `q`), so the caller rolls back and retries the batch."""
        with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
            written = {n.id: n for n in pool.map(lambda n: self.upsert_node(ws, n), nodes)}

            def one(e: GraphEdge) -> tuple[str, str | None]:
                try:
                    self.upsert_edge(ws, e)
                    return e.id, None
                except KeyError:
                    return e.id, "edge endpoints must exist"

            errors = {i: err for i, err in pool.map(one, edges) if err}
        return written, errors

    def _safe_edge(self, ws: str, e: GraphEdge) -> bool:
        try:
            self.upsert_edge(ws, e)
            return True
        except KeyError:
            return False

    def delete_node(self, ws: str, id_: str) -> bool:
        if not self._vertices(ws, [id_]):
            return False
        pb: dict[str, Any] = {}
        self.q(ws, f"{self._one('vid', 'vpk', id_, pb)}.has('_ws', ws).drop()", vid=id_, ws=ws, **pb)
        return True

    def delete_edge(self, ws: str, id_: str) -> bool:
        got = self.q(ws, "g.E(eid).has('_ws', ws)", eid=id_, ws=ws)
        if not got:
            return False
        self.q(ws, "g.E(eid).drop()", eid=id_)
        return True

    def export(self, ws: str, limit: int = 5000) -> Subgraph:
        nodes = [parse_vertex(d) for d in self.q(ws, f"g.V().has('_ws', ws).limit({int(limit)})", ws=ws)
                 if isinstance(d, dict)]
        ids = {n.id for n in nodes}
        edges = [e for e in self._edges_of(ws, list(ids), "out") if e.target in ids]
        return Subgraph(nodes=nodes, edges=edges)

    def nodes_of_classes(self, ws: str, classes: list[str], limit: int) -> list[GraphNode]:
        args = {f"c{k}": c for k, c in enumerate(classes)}
        label = f".hasLabel({', '.join(args)})" if args else ""
        return [parse_vertex(d) for d in self.q(ws, f"g.V().has('_ws', ws){label}.limit({int(limit)})", ws=ws, **args)
                if isinstance(d, dict)]

    def edges_among(self, ws: str, ids: list[str]) -> list[GraphEdge]:
        keep = set(ids)
        return [e for e in self._edges_of(ws, ids, "out") if e.target in keep]

    def stats(self, ws: str) -> dict[str, Any]:
        def grouped(script: str) -> dict[str, int]:
            got = self.q(ws, script, ws=ws)
            return {str(k): int(v) for k, v in (got[0].items() if got and isinstance(got[0], dict) else [])}

        by_class = grouped("g.V().has('_ws', ws).group().by(label).by(count())")
        by_rel = grouped("g.E().has('_ws', ws).group().by(label).by(count())")
        return {"nodes": sum(by_class.values()), "edges": sum(by_rel.values()),
                "by_class": dict(Counter(by_class)), "by_relation": dict(Counter(by_rel))}

    def clear(self, ws: str) -> None:
        for _ in range(100000):                         # batched so a big graph doesn't blow one request's RUs
            got = self.q(ws, "g.V().has('_ws', ws).limit(500).count()", ws=ws)
            if not got or int(got[0]) == 0:
                return
            self.q(ws, "g.V().has('_ws', ws).limit(500).drop()", ws=ws)

    def ping(self) -> bool:
        ws = next(iter(self.graphs), None) or self.ping_graph   # q() maps a workspace to its graph container
        if not ws:
            return True                                   # nothing to probe until a workspace exists
        try:
            self.q(ws, "g.V().limit(1).count()")
            return True
        except Exception:
            return False

    def close(self) -> None:
        for g in list(self._clients):
            self._drop_client(g)
