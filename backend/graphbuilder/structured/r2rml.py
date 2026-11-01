"""W3C R2RML generation and in-process materialization.

* to_r2rml()      -> R2RML mapping (Turtle) runnable by Ontop (virtual SPARQL), Morph-KGC / RMLMapper (materialize).
* materialize()   -> executes the same mapping against the database with SQLAlchemy and writes nodes/edges into
                    the workspace graph (Neptune / Gremlin) with provenance, so database rows sit next to the
                    facts extracted from documents. Optionally emits N-Triples for the Neptune bulk loader.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from rdflib import BNode, Graph, Literal, Namespace, URIRef
from rdflib.namespace import RDF, XSD

from ..graph.base import GraphEdge, GraphNode, GraphStore, Source, edge_id
from ..ontology.export import XSD_MAP, _Iri
from ..ontology.model import Ontology
from .mapping import Mapping, TableMap, table_key

RR = Namespace("http://www.w3.org/ns/r2rml#")


def _ident(name: str) -> str:
    """Quote an SQL identifier when needed (R2RML uses delimited identifiers verbatim)."""
    return name if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name) else f'"{name}"'


def subject_template(m: Mapping, t: TableMap) -> str:
    keys = "/".join("{" + _ident(c) + "}" for c in t.subject_columns)
    return f"{m.base_iri.rstrip('/')}/{table_key(t.table).lower()}/{keys}"


def to_r2rml(m: Mapping, onto: Ontology) -> Graph:
    g = Graph()
    ex = Namespace(m.base_iri.rstrip("/") + "/mapping#")
    g.bind("rr", RR)
    g.bind("map", ex)
    g.bind("onto", Namespace(onto.namespace))
    g.bind("xsd", XSD)
    iri = _Iri(onto)
    tables = {table_key(t.table): t for t in m.tables if t.include}
    for key, t in tables.items():
        tm = ex[f"{key}_TriplesMap"]
        g.add((tm, RDF.type, RR.TriplesMap))
        lt = BNode()
        g.add((tm, RR.logicalTable, lt))
        g.add((lt, RR.tableName, Literal(".".join(_ident(p) for p in t.table.split(".")))))
        sm = BNode()
        g.add((tm, RR.subjectMap, sm))
        g.add((sm, RR.template, Literal(subject_template(m, t))))
        g.add((sm, RR["class"], iri.c(t.class_name)))
        if t.label_column:
            _pom(g, tm, URIRef("http://www.w3.org/2000/01/rdf-schema#label"), column=t.label_column)
        for c in t.columns:
            if c.include:
                _pom(g, tm, iri.p(c.property), column=c.column, datatype=XSD_MAP.get(c.datatype))
        for r in t.relations:
            parent = tables.get(table_key(r.ref_table))
            if not (r.include and parent):
                continue
            pom, om = BNode(), BNode()
            g.add((tm, RR.predicateObjectMap, pom))
            g.add((pom, RR.predicate, iri.r(r.relation)))
            g.add((pom, RR.objectMap, om))
            g.add((om, RR.parentTriplesMap, ex[f"{table_key(parent.table)}_TriplesMap"]))
            for child, par in zip(r.columns, r.ref_columns, strict=False):
                jc = BNode()
                g.add((om, RR.joinCondition, jc))
                g.add((jc, RR.child, Literal(_ident(child))))
                g.add((jc, RR.parent, Literal(_ident(par))))
    return g


def _pom(g: Graph, tm, predicate, *, column: str, datatype=None) -> None:
    pom, om = BNode(), BNode()
    g.add((tm, RR.predicateObjectMap, pom))
    g.add((pom, RR.predicate, predicate))
    g.add((pom, RR.objectMap, om))
    g.add((om, RR.column, Literal(_ident(column))))
    if datatype is not None and datatype != XSD.string:
        g.add((om, RR.datatype, datatype))


# ── in-process execution ────────────────────────────────────────────────────

def _rows(conn, table: str, cols: list[str], limit: int | None) -> Iterator[dict[str, Any]]:
    """SELECT via SQLAlchemy constructs: identifiers quoted per dialect, LIMIT/TOP handled per dialect."""
    from sqlalchemy import column, select
    from sqlalchemy import table as sql_table

    schema, _, name = table.rpartition(".")
    tbl = sql_table(name, *[column(c) for c in dict.fromkeys(cols)], schema=schema or None)
    q = select(*tbl.c)
    if limit:
        q = q.limit(int(limit))
    for row in conn.execute(q).mappings():
        yield dict(row)


def _node_id(ws: str, t: TableMap, row: dict[str, Any]) -> str:
    import hashlib

    key = "|".join(str(row.get(c)) for c in t.subject_columns)
    return "r_" + hashlib.sha256(f"{ws}|{table_key(t.table)}|{key}".encode()).hexdigest()[:24]


def subject_iri(m: Mapping, t: TableMap, row: dict[str, Any]) -> URIRef:
    """Same IRI the R2RML template produces (values percent-encoded as R2RML requires)."""
    from urllib.parse import quote

    keys = "/".join(quote(str(row.get(c)), safe="") for c in t.subject_columns)
    return URIRef(f"{m.base_iri.rstrip('/')}/{table_key(t.table).lower()}/{keys}")


RDFS_LABEL = URIRef("http://www.w3.org/2000/01/rdf-schema#label")


def materialize(m: Mapping, onto: Ontology, db_url: str, store: GraphStore | None, ws: str, *,
                limit_per_table: int | None = None, ntriples: Graph | None = None,
                on_node=None) -> dict[str, Any]:
    """Run the mapping against the database. Writes to `store` (if given) and/or adds triples to `ntriples`."""
    from sqlalchemy import create_engine

    from ..ontology.validate import coerce

    eng = create_engine(db_url)
    tables = {table_key(t.table): t for t in m.tables if t.include}
    iri = _Iri(onto)
    out: dict[str, Any] = {"nodes": 0, "edges": 0, "tables": {}, "errors": []}
    try:
        with eng.connect() as conn:
            for key, t in tables.items():
                cols = [*t.subject_columns, *[c.column for c in t.columns if c.include],
                        *([t.label_column] if t.label_column else [])]
                n = 0
                try:
                    for row in _rows(conn, t.table, cols, limit_per_table):
                        props: dict[str, Any] = {}
                        for c in t.columns:
                            v = row.get(c.column)
                            if not c.include or v is None:
                                continue
                            v = v.isoformat() if hasattr(v, "isoformat") else v
                            try:
                                props[c.property] = coerce(v, c.datatype)
                            except (ValueError, TypeError):
                                props[c.property] = str(v)
                        name = str(row.get(t.label_column) or "") if t.label_column else ""
                        name = name or f"{t.class_name} {'/'.join(str(row.get(c)) for c in t.subject_columns)}"
                        if store is not None:
                            ev = f"{t.table} " + ", ".join(f"{c}={row.get(c)}" for c in t.subject_columns)
                            node = store.upsert_node(ws, GraphNode(
                                id=_node_id(ws, t, row), class_name=t.class_name, name=name, properties=props,
                                sources=[Source(document_id=f"db:{key}", evidence=ev, confidence=1.0,
                                                approved_by="mapping")]))
                            if on_node is not None:
                                on_node(node)
                        if ntriples is not None:
                            s_ = subject_iri(m, t, row)
                            ntriples.add((s_, RDF.type, iri.c(t.class_name)))
                            ntriples.add((s_, RDFS_LABEL, Literal(name)))
                            for c in t.columns:
                                if c.include and c.property in props:
                                    dt = XSD_MAP.get(c.datatype)
                                    lit = Literal(props[c.property], datatype=dt if dt != XSD.string else None)
                                    ntriples.add((s_, iri.p(c.property), lit))
                        n += 1
                    out["tables"][key] = n
                    out["nodes"] += n
                except Exception as e:  # one bad table must not stop the rest
                    out["errors"].append(f"{t.table}: {str(e)[:200]}")
            # relations: second pass so every target exists
            for key, t in tables.items():
                for r in t.relations:
                    parent = tables.get(table_key(r.ref_table))
                    if not (r.include and parent):
                        continue
                    try:
                        pcols = list(dict.fromkeys([*parent.subject_columns, *r.ref_columns]))
                        lookup = {tuple(str(p[c]) for c in r.ref_columns): p
                                  for p in _rows(conn, parent.table, pcols, None)}
                        ccols = list(dict.fromkeys([*t.subject_columns, *r.columns]))
                        for row in _rows(conn, t.table, ccols, limit_per_table):
                            if any(row.get(c) is None for c in r.columns):
                                continue
                            prow = lookup.get(tuple(str(row.get(c)) for c in r.columns))
                            if prow is None:
                                continue
                            if store is not None:
                                s_id, o_id = _node_id(ws, t, row), _node_id(ws, parent, prow)
                                store.upsert_edge(ws, GraphEdge(
                                    id=edge_id(ws, s_id, r.relation, o_id), source=s_id, target=o_id,
                                    relation=r.relation, view="entity", confidence=1.0,
                                    sources=[Source(document_id=f"db:{key}", confidence=1.0, approved_by="mapping",
                                                    evidence=f"FK {t.table}({','.join(r.columns)})")]))
                            if ntriples is not None:
                                ntriples.add((subject_iri(m, t, row), iri.r(r.relation),
                                              subject_iri(m, parent, prow)))
                            out["edges"] += 1
                    except Exception as e:
                        out["errors"].append(f"{t.table} -> {r.ref_table}: {str(e)[:200]}")
    finally:
        eng.dispose()
    return out
