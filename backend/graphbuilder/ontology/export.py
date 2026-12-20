"""Standards export: OWL (Turtle) for the schema, SHACL shapes for validation, RDF for instance data."""

from __future__ import annotations

from typing import Any

from rdflib import BNode, Graph, Literal, Namespace, URIRef
from rdflib.collection import Collection
from rdflib.namespace import OWL, RDF, RDFS, SH, SKOS, XSD

from .model import Ontology

XSD_MAP = {
    "string": XSD.string,
    "integer": XSD.integer,
    "float": XSD.double,
    "boolean": XSD.boolean,
    "date": XSD.date,
}
PROV = Namespace("http://www.w3.org/ns/prov#")
# relation axiom flag -> OWL property characteristic
AXIOM_TYPES = {
    "transitive": OWL.TransitiveProperty, "symmetric": OWL.SymmetricProperty, "asymmetric": OWL.AsymmetricProperty,
    "irreflexive": OWL.IrreflexiveProperty, "functional": OWL.FunctionalProperty,
    "inverse_functional": OWL.InverseFunctionalProperty,
}


def _ns(onto: Ontology) -> Namespace:
    return Namespace(onto.namespace)


class _Iri:
    """Resolve a term to its original IRI (imported ontologies) or the workspace namespace."""

    def __init__(self, onto: Ontology):
        ns = _ns(onto)
        self.ns = ns
        self.map: dict[str, URIRef] = {}
        for c in onto.classes:
            self.map[c.name] = URIRef(c.iri) if c.iri else ns[c.name]
            for p in c.properties:
                self.map.setdefault("p:" + p.name, URIRef(p.iri) if p.iri else ns[p.name])
        for r in onto.relations:
            self.map["r:" + r.name] = URIRef(r.iri) if r.iri else ns[r.name]

    def c(self, name: str) -> URIRef:
        return self.map.get(name, self.ns[name])

    def p(self, name: str) -> URIRef:
        return self.map.get("p:" + name, self.ns[name])

    def r(self, name: str) -> URIRef:
        return self.map.get("r:" + name, self.ns[name])


def to_owl(onto: Ontology) -> Graph:
    g = Graph()
    ns = _ns(onto)
    iri = _Iri(onto)
    g.bind("onto", ns)
    g.bind("owl", OWL)
    base = URIRef(onto.namespace.rstrip("#/"))
    g.add((base, RDF.type, OWL.Ontology))
    g.add((base, RDFS.label, Literal(onto.name)))
    if onto.description:
        g.add((base, RDFS.comment, Literal(onto.description)))
    for c in onto.classes:
        u = iri.c(c.name)
        g.add((u, RDF.type, OWL.Class))
        g.add((u, RDFS.label, Literal(c.label or c.name)))
        for a in c.aliases:
            g.add((u, SKOS.altLabel, Literal(a)))
        if c.description:
            g.add((u, RDFS.comment, Literal(c.description)))
        if c.parent:
            g.add((u, RDFS.subClassOf, iri.c(c.parent)))
        for d in c.disjoint_with:
            g.add((u, OWL.disjointWith, iri.c(d)))
        for p in c.properties:
            pu = iri.p(p.name)
            g.add((pu, RDF.type, OWL.DatatypeProperty))
            g.add((pu, RDFS.domain, u))
            g.add((pu, RDFS.range, XSD_MAP[p.datatype]))
            if p.description:
                g.add((pu, RDFS.comment, Literal(p.description)))
    for r in onto.relations:
        ru = iri.r(r.name)
        g.add((ru, RDF.type, OWL.ObjectProperty))
        if r.label:
            g.add((ru, RDFS.label, Literal(r.label)))
        for a in r.aliases:
            g.add((ru, SKOS.altLabel, Literal(a)))
        g.add((ru, RDFS.domain, iri.c(r.domain)))
        g.add((ru, RDFS.range, iri.c(r.range)))
        g.add((ru, ns["relationView"], Literal(r.view)))
        if r.description:
            g.add((ru, RDFS.comment, Literal(r.description)))
        if r.inverse_of:
            g.add((ru, OWL.inverseOf, iri.r(r.inverse_of)))
        for flag, owl_type in AXIOM_TYPES.items():
            if getattr(r, flag):
                g.add((ru, RDF.type, owl_type))
        if r.sub_relation_of:
            g.add((ru, RDFS.subPropertyOf, iri.r(r.sub_relation_of)))
        for chain in r.chain:
            head = BNode()
            Collection(g, head, [iri.r(x) for x in chain])
            g.add((ru, OWL.propertyChainAxiom, head))
    return g


def to_shacl(onto: Ontology) -> Graph:
    g = Graph()
    ns = _ns(onto)
    shapes = Namespace(onto.namespace.rstrip("#/") + "/shapes#")
    g.bind("sh", SH)
    g.bind("onto", ns)
    g.bind("shape", shapes)
    iri = _Iri(onto)
    for c in onto.classes:
        shape = shapes[c.name + "Shape"]
        g.add((shape, RDF.type, SH.NodeShape))
        g.add((shape, SH.targetClass, iri.c(c.name)))
        for p in onto.all_properties(c.name).values():
            ps = BNode()
            g.add((shape, SH.property, ps))
            g.add((ps, SH.path, iri.p(p.name)))
            g.add((ps, SH.datatype, XSD_MAP[p.datatype]))
            g.add((ps, SH.maxCount, Literal(1)))
            if p.required:
                g.add((ps, SH.minCount, Literal(1)))
        for d in c.disjoint_with:                      # owl:disjointWith -> sh:not [ sh:class other ]
            neg = BNode()
            g.add((shape, SH["not"], neg))
            g.add((neg, SH["class"], iri.c(d)))
        for r in onto.relations:
            if onto.is_a(c.name, r.domain):
                ps = BNode()
                g.add((shape, SH.property, ps))
                g.add((ps, SH.path, iri.r(r.name)))
                g.add((ps, SH["class"], iri.c(r.range)))
                if r.functional:
                    g.add((ps, SH.maxCount, Literal(1)))
            if r.inverse_functional and onto.is_a(c.name, r.range):
                ps = BNode()
                inv = BNode()
                g.add((shape, SH.property, ps))
                g.add((inv, SH.inversePath, iri.r(r.name)))
                g.add((ps, SH.path, inv))
                g.add((ps, SH.maxCount, Literal(1)))
    return g


def instances_to_rdf(onto: Ontology, nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> Graph:
    """Instance data as RDF, with PROV-O provenance of each node's supporting evidence."""
    g = to_owl(onto)
    data = Namespace(onto.namespace.rstrip("#/") + "/data/")
    g.bind("data", data)
    g.bind("prov", PROV)
    iri = _Iri(onto)
    for n in nodes:
        u = data[n["id"]]
        g.add((u, RDF.type, iri.c(n["class_name"])))
        g.add((u, RDFS.label, Literal(n["name"])))
        for k, v in (n.get("properties") or {}).items():
            g.add((u, iri.p(k), Literal(v)))
        for s in n.get("sources") or []:
            ev = BNode()
            g.add((u, PROV.wasDerivedFrom, ev))
            g.add((ev, PROV.value, Literal(s.get("evidence", ""))))
            if s.get("document_id"):
                g.add((ev, PROV.hadPrimarySource, data["doc/" + s["document_id"]]))
    for e in edges:
        g.add((data[e["source"]], iri.r(e["relation"]), data[e["target"]]))
    return g


def owl_turtle(onto: Ontology) -> str:
    return to_owl(onto).serialize(format="turtle")


def shacl_turtle(onto: Ontology) -> str:
    return to_shacl(onto).serialize(format="turtle")


__all__ = ["owl_turtle", "shacl_turtle", "instances_to_rdf", "to_owl", "to_shacl"]
