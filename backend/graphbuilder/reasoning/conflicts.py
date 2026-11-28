"""Conflict detection over a snapshot of the graph (pure functions; the service stores and resolves the findings).

Kinds:
  functional          two different targets for a functional relation (or two sources for an inverse-functional one)
  temporal_overlap    one fact recorded with validity periods that overlap each other or run backwards
  disjoint_classes    an entity typed with two disjoint classes, or an edge whose endpoint class no longer fits the
                      relation's domain / range
  asymmetric          A r B and B r A for an asymmetric relation
  irreflexive         A r A for an irreflexive relation
  derived_vs_asserted any of the pairwise conflicts above where one fact is derived and the other asserted
  ontology            self-consistency findings of the ontology itself
"""

from __future__ import annotations

import datetime as dt
import hashlib
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from ..graph.base import GraphEdge, GraphNode
from ..ontology.model import Ontology
from .models import MAX_PAIRS_PER_GROUP

DERIVED_PREFIX = "derived:"
KINDS = ("functional", "temporal_overlap", "disjoint_classes", "asymmetric", "irreflexive", "derived_vs_asserted",
         "ontology")
PAIR_CHOICES = ["keep_a", "keep_b", "keep_both", "ignore"]
Period = tuple[Any, Any]             # (valid_from, valid_to); None = open-ended


@dataclass
class Snapshot:
    nodes: dict[str, GraphNode]
    edges: list[GraphEdge]
    truncated: bool = False


@dataclass
class Found:
    kind: str
    key: str
    summary: str
    facts: list[dict[str, Any]] = field(default_factory=list)
    choices: list[str] = field(default_factory=list)

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(f"{self.kind}|{self.key}".encode()).hexdigest()[:40]


def is_derived(edge: GraphEdge) -> bool:
    """An edge is derived when the reasoner is its only source. An edge that also has (or only has) other
    provenance is asserted, even if the reasoner once wrote it."""
    return bool(edge.sources) and all(s.candidate_id.startswith(DERIVED_PREFIX) for s in edge.sources)


class Disjointness:
    """Class disjointness including inheritance: subclasses of disjoint classes are disjoint too."""

    def __init__(self, onto: Ontology):
        self.onto = onto
        self.pairs = {frozenset((c.name, d)) for c in onto.classes for d in c.disjoint_with}

    def reason(self, a: str, b: str) -> tuple[str, str] | None:
        """The declared disjoint pair that makes classes a and b disjoint, or None."""
        if not self.pairs or a == b:
            return None
        for x in self.onto.ancestors(a):
            for y in self.onto.ancestors(b):
                if x != y and frozenset((x, y)) in self.pairs:
                    return x, y
        return None


def _iso(v: Any) -> str | None:
    if v is None or v == "":
        return None
    return v.isoformat() if isinstance(v, dt.datetime | dt.date) else str(v)


def norm_period(p: Any) -> Period:
    """Accepts (from, to) pairs or mappings with valid_from / valid_to; values become ISO strings or None."""
    if isinstance(p, dict):
        return _iso(p.get("valid_from")), _iso(p.get("valid_to"))
    a, b = (list(p) + [None, None])[:2]
    return _iso(a), _iso(b)


def overlaps(a: Period, b: Period) -> bool:
    return (a[0] is None or b[1] is None or a[0] <= b[1]) and (b[0] is None or a[1] is None or b[0] <= a[1])


def _backwards(p: Period) -> bool:
    return p[0] is not None and p[1] is not None and p[0] > p[1]


def _usable(ps: list[Period] | None) -> list[Period]:
    """Periods to compare: a fact without a (sane) period is taken to hold at all times."""
    return [p for p in ps or [] if not _backwards(p)] or [(None, None)]


def _period_dict(p: Period) -> dict[str, Any]:
    return {"valid_from": p[0], "valid_to": p[1]}


def edge_fact(edge: GraphEdge, nodes: dict[str, GraphNode], label: str,
              periods: dict[str, list[Period]] | None = None) -> dict[str, Any]:
    """A fact as stored on a conflict: names for people, ids and evidence pointers for follow-up."""
    src, tgt = nodes.get(edge.source), nodes.get(edge.target)
    real = [s for s in edge.sources if not s.candidate_id.startswith(DERIVED_PREFIX)]
    derived = is_derived(edge)
    return {
        "label": label, "type": "edge", "edge_id": edge.id, "relation": edge.relation,
        "source": edge.source, "source_name": src.name if src else edge.source,
        "source_class": src.class_name if src else "",
        "target": edge.target, "target_name": tgt.name if tgt else edge.target,
        "target_class": tgt.class_name if tgt else "",
        "derived": derived, "confidence": edge.confidence,
        "derived_by": next((s.approved_by.split(":", 1)[-1] for s in edge.sources), "") if derived else "",
        "candidate_ids": sorted({s.candidate_id for s in real if s.candidate_id}),
        "evidence": [{"candidate_id": s.candidate_id, "document_id": s.document_id, "chunk_id": s.chunk_id,
                      "evidence": s.evidence[:300]} for s in real[:5]],
        "periods": [_period_dict(p) for p in (periods or {}).get(edge.id, [])],
    }


def _text(f: dict[str, Any]) -> str:
    return f"{f['source_name']} {f['relation']} {f['target_name']}"


def _pair(kind: str, a: GraphEdge, b: GraphEdge, nodes: dict[str, GraphNode], periods: dict[str, list[Period]],
          why: str) -> Found:
    """A two-fact conflict. When exactly one fact is derived, the asserted one is A and wins by default."""
    da, db = is_derived(a), is_derived(b)
    if da != db:
        if da:
            a, b = b, a
        fa, fb = edge_fact(a, nodes, "A", periods), edge_fact(b, nodes, "B", periods)
        return Found("derived_vs_asserted", f"{kind}|{a.id}|{b.id}",
                     f"Derived fact '{_text(fb)}' contradicts asserted fact '{_text(fa)}' ({why})",
                     [fa, fb], ["keep_a", "ignore"])
    fa, fb = edge_fact(a, nodes, "A", periods), edge_fact(b, nodes, "B", periods)
    return Found(kind, f"{a.id}|{b.id}", f"'{_text(fa)}' and '{_text(fb)}' cannot both hold ({why})", [fa, fb],
                 list(PAIR_CHOICES))


def _functional(onto: Ontology, snap: Snapshot, periods: dict[str, list[Period]], temporal: bool) -> list[Found]:
    out: list[Found] = []
    for inverse in (False, True):
        rels = {r.name for r in onto.relations if (r.inverse_functional if inverse else r.functional)}
        if not rels:
            continue
        groups: dict[tuple[str, str], list[GraphEdge]] = defaultdict(list)
        for e in snap.edges:
            if e.relation in rels:
                groups[(e.relation, e.target if inverse else e.source)].append(e)
        for (rel, _), edges in sorted(groups.items()):
            edges.sort(key=lambda e: e.id)
            n = 0
            for i, a in enumerate(edges):
                for b in edges[i + 1:]:
                    if n >= MAX_PAIRS_PER_GROUP:
                        break
                    if temporal and not any(overlaps(pa, pb) for pa in _usable(periods.get(a.id))
                                            for pb in _usable(periods.get(b.id))):
                        continue                 # one after the other in time: not a conflict
                    what = "one source per target" if inverse else "one target per source"
                    when = " and their valid periods overlap" if temporal else ""
                    out.append(_pair("functional", a, b, snap.nodes, periods,
                                     f"'{rel}' allows {what} at a time{when}"))
                    n += 1
    return out


def _temporal(snap: Snapshot, periods: dict[str, list[Period]]) -> list[Found]:
    out: list[Found] = []
    by_id = {e.id: e for e in snap.edges}
    for eid in sorted(periods):
        e, ps = by_id.get(eid), periods[eid]
        if e is None:
            continue
        backwards = [p for p in ps if _backwards(p)]
        clash = [(a, b) for i, a in enumerate(ps) for b in ps[i + 1:] if overlaps(a, b)]
        if not backwards and not clash:
            continue
        f = edge_fact(e, snap.nodes, "A", periods)
        why = "a validity period ends before it starts" if backwards else "its validity periods overlap each other"
        out.append(Found("temporal_overlap", eid, f"'{_text(f)}': {why}", [f], ["keep_both", "ignore"]))
    return out


def _typing(label: str, cls: str, node: GraphNode, ev: list[dict[str, Any]]) -> dict[str, Any]:
    return {"label": label, "type": "typing", "entity_id": node.id, "name": node.name, "class_name": cls,
            "current": cls == node.class_name, "derived": False,
            "candidate_ids": sorted({x["candidate_id"] for x in ev}), "evidence": ev[:5]}


def _classes(onto: Ontology, snap: Snapshot, typings: dict[str, dict[str, list[dict[str, Any]]]]) -> list[Found]:
    out: list[Found] = []
    dis = Disjointness(onto)
    for nid in sorted(typings):
        node = snap.nodes.get(nid)
        if node is None:
            continue
        seen = dict(typings[nid])
        seen.setdefault(node.class_name, [])
        names = sorted(seen)
        for i, a in enumerate(names):
            for b in names[i + 1:]:
                pair = dis.reason(a, b)
                if pair is None:
                    continue

                out.append(Found("disjoint_classes", f"typing|{nid}|{a}|{b}",
                                 f"'{node.name}' is typed as both {a} and {b}, but {pair[0]} and {pair[1]} are disjoint",
                                 [_typing("A", a, node, seen[a]), _typing("B", b, node, seen[b])],
                                 ["keep_a", "keep_b", "ignore"]))
    for e in sorted(snap.edges, key=lambda x: x.id):
        rdef = onto.rel(e.relation)
        if rdef is None:
            continue
        for end, want, role in ((e.source, rdef.domain, "domain"), (e.target, rdef.range, "range")):
            node = snap.nodes.get(end)
            if node is None or onto.cls(node.class_name) is None or onto.is_a(node.class_name, want):
                continue
            f = edge_fact(e, snap.nodes, "A")
            pair = dis.reason(node.class_name, want)
            extra = f" ({pair[0]} and {pair[1]} are disjoint)" if pair else ""
            out.append(Found("disjoint_classes", f"{role}|{e.id}",
                             f"'{_text(f)}': the {role} of '{e.relation}' is {want}, but '{node.name}' is a "
                             f"{node.class_name}{extra}", [f | {"violates": role}], ["remove", "ignore"]))
    return out


def _direction(onto: Ontology, snap: Snapshot, periods: dict[str, list[Period]]) -> list[Found]:
    out: list[Found] = []
    asym = {r.name for r in onto.relations if r.asymmetric}
    irr = {r.name for r in onto.relations if r.irreflexive}
    by_fact = {(e.source, e.relation, e.target): e for e in snap.edges}
    for e in sorted(snap.edges, key=lambda x: x.id):
        if e.source == e.target:
            if e.relation in irr or e.relation in asym:
                f = edge_fact(e, snap.nodes, "A", periods)
                kind = "irreflexive" if e.relation in irr else "asymmetric"
                out.append(Found(kind, f"self|{e.id}", f"'{_text(f)}': '{e.relation}' cannot relate a thing to itself",
                                 [f], ["remove", "ignore"]))
            continue
        back = by_fact.get((e.target, e.relation, e.source))
        if e.relation in asym and back is not None and e.id < back.id:
            out.append(_pair("asymmetric", e, back, snap.nodes, periods, f"'{e.relation}' is asymmetric"))
    return out


def _ontology(onto: Ontology) -> list[Found]:
    return [Found("ontology", f"{f.code}|{f.kind}|{f.term}|{f.field}", f.message,
                  [{"label": "A", "type": "ontology", "term": f.term, "term_kind": f.kind, "field": f.field,
                    "code": f.code, "severity": f.severity, "derived": False}], ["ignore"])
            for f in onto.consistency()]


def detect(onto: Ontology, snap: Snapshot, *, typings: dict[str, dict[str, list[dict[str, Any]]]] | None = None,
           periods: dict[str, list[Period]] | None = None, temporal: bool = False) -> list[Found]:
    """All conflicts in the snapshot. `periods` maps edge ids to validity periods (from the temporal module);
    with `temporal` set, functional conflicts are only reported when the two facts' periods overlap."""
    periods = periods or {}
    found = [*_functional(onto, snap, periods, temporal), *_temporal(snap, periods),
             *_classes(onto, snap, typings or {}), *_direction(onto, snap, periods), *_ontology(onto)]
    uniq: dict[str, Found] = {}
    for f in found:
        uniq.setdefault(f.fingerprint, f)
    return list(uniq.values())
