"""Import an existing ontology — FIBO, schema.org, a corporate OWL model, or GraphBuilder JSON.

Supported inputs: Turtle (.ttl), RDF/XML (.owl/.rdf/.xml), JSON-LD (.jsonld/.json with @context),
N-Triples (.nt), N3 (.n3) and native GraphBuilder JSON. Several files can be imported together
(e.g. the FIBO modules you need); their triples are merged before conversion.

Mapping (OWL -> GraphBuilder):
  owl:Class / rdfs:Class            -> ClassDef (name from IRI local name, label from rdfs:label/skos:prefLabel)
  rdfs:subClassOf (named class)     -> parent (single inheritance; extra parents noted in description)
  owl:DatatypeProperty + domain     -> PropertyDef on the domain class (xsd range -> datatype)
  owl:ObjectProperty + domain/range -> RelationDef (missing / complex domain or range -> generic 'Thing')
  owl:inverseOf / schema:inverseOf  -> inverse_of
  owl:TransitiveProperty, owl:SymmetricProperty, owl:AsymmetricProperty, owl:IrreflexiveProperty,
  owl:FunctionalProperty, owl:InverseFunctionalProperty -> the matching RelationDef flags
  rdfs:subPropertyOf                -> sub_relation_of (first named parent relation)
  owl:propertyChainAxiom            -> chain (2 to 4 relations, all imported)
  owl:disjointWith / owl:AllDisjointClasses -> ClassDef.disjoint_with
  (an axiom that would make the ontology inconsistent is dropped with a warning)
Original IRIs are kept, so OWL/SHACL/RDF exports use the source vocabulary's IRIs (e.g. FIBO's).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from rdflib import BNode, Graph, Literal, URIRef
from rdflib.collection import Collection
from rdflib.namespace import OWL, RDF, RDFS, SKOS, XSD

from .model import ClassDef, Ontology, PropertyDef, RelationDef, axiom_findings

FORMATS = {
    ".ttl": "turtle", ".turtle": "turtle", ".owl": "xml", ".rdf": "xml", ".xml": "xml",
    ".jsonld": "json-ld", ".json-ld": "json-ld", ".nt": "nt", ".n3": "n3", ".trig": "trig",
}
BUILTIN_NS = (str(OWL), str(RDF), str(RDFS), str(XSD), str(SKOS))
XSD_TYPES = {
    "string": "string", "normalizedString": "string", "token": "string", "anyURI": "string", "langString": "string",
    "integer": "integer", "int": "integer", "long": "integer", "short": "integer", "nonNegativeInteger": "integer",
    "positiveInteger": "integer", "negativeInteger": "integer", "nonPositiveInteger": "integer",
    "unsignedInt": "integer", "unsignedLong": "integer",
    "decimal": "float", "double": "float", "float": "float",
    "boolean": "boolean",
    "date": "date", "dateTime": "date", "dateTimeStamp": "date", "gYear": "date", "gYearMonth": "date",
}
DCT_DESC = URIRef("http://purl.org/dc/terms/description")
SDO_HTTPS, SDO_HTTP = "https://schema.org/", "http://schema.org/"
SDO_DATATYPES = {"Text": "string", "URL": "string", "Number": "float", "Float": "float", "Integer": "integer",
                 "Boolean": "boolean", "Date": "date", "DateTime": "date", "Time": "string"}
VIEW_RULES = [
    ("causal", re.compile(r"caus|result|lead|trigger|enable|prevent|mitigat|impose|creat|produc|influenc", re.I)),
    ("temporal", re.compile(r"before|after|precede|follow|supersed|replac|start|end|during|since|until", re.I)),
    ("semantic", re.compile(r"^(is|has)?(part|member|kind|type|instance|subclass|categor|classif)|partOf|memberOf", re.I)),
]


class OntologyImportError(ValueError):
    pass


@dataclass
class ImportReport:
    classes: int = 0
    relations: int = 0
    datatype_properties: int = 0
    generic_relations: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    namespaces: dict[str, int] = field(default_factory=dict)

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1

    def warn(self, msg: str) -> None:
        if len(self.warnings) < 50:
            self.warnings.append(msg)


def _local(iri: str) -> str:
    return re.split(r"[#/:]", iri.rstrip("/#"))[-1] or iri


def _ns_of(iri: str) -> str:
    local = _local(iri)
    return iri[: len(iri.rstrip("/#")) - len(local)]


def _pascal(s: str) -> str:
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", s) if p]
    out = "".join(p[0].upper() + p[1:] for p in parts) or "C"
    return ("C" + out) if out[0].isdigit() else out


def _camel(s: str) -> str:
    p = _pascal(s)
    out = p[0].lower() + p[1:]
    return ("p" + p) if not out[0].isalpha() else out


def _alt_labels(g: Graph, s) -> list[str]:
    """skos:altLabel values (other names for the term), English or untagged, deduplicated, at most 20."""
    out = [str(o).strip() for o in g.objects(s, SKOS.altLabel)
           if isinstance(o, Literal) and o.language in (None, "en", "en-US", "en-GB") and str(o).strip()]
    return sorted(dict.fromkeys(out))[:20]


def _text(g: Graph, s, *preds) -> str:
    best = ""
    for pred in preds:
        for o in g.objects(s, pred):
            if isinstance(o, Literal):
                if o.language in (None, "en", "en-US", "en-GB"):
                    return str(o).strip()
                best = best or str(o).strip()
    return best


def _view_for(name: str) -> str:
    for view, rx in VIEW_RULES:
        if rx.search(name):
            return view
    return "entity"


def _unique(base: str, used: set[str]) -> str:
    name, i = base, 2
    while name in used:
        name, i = f"{base}{i}", i + 1
    used.add(name)
    return name


def parse_rdf(files: list[tuple[str, bytes]]) -> Graph:
    g = Graph()
    for filename, data in files:
        ext = (re.search(r"(\.[A-Za-z-]+)$", filename.lower()) or [None, ""])[1] if filename else ""
        fmt = FORMATS.get(ext)
        if ext == ".json":
            fmt = "json-ld"
        try:
            g.parse(data=data, format=fmt) if fmt else g.parse(data=data)
        except Exception as e:  # rdflib raises many parser-specific types
            raise OntologyImportError(f"could not parse {filename} as {fmt or 'RDF'}: {e}") from e
    return g


def from_rdf(g: Graph, *, include_namespaces: list[str] | None = None, max_classes: int = 5000,
             name: str = "imported", generic_relations: bool = True) -> tuple[Ontology, ImportReport]:
    rep = ImportReport()
    inc = [n for n in (include_namespaces or []) if n]

    def wanted(iri: URIRef) -> bool:
        s = str(iri)
        if s.startswith(BUILTIN_NS):
            return False
        return not inc or any(s.startswith(n) for n in inc)

    # ── classes ────────────────────────────────────────────────────────────
    class_iris = sorted({s for t in (OWL.Class, RDFS.Class) for s in g.subjects(RDF.type, t)
                         if isinstance(s, URIRef) and wanted(s)
                         and not (str(s).startswith((SDO_HTTPS, SDO_HTTP)) and _local(str(s)) in {*SDO_DATATYPES, "DataType"})},
                        key=str)
    # ancestors of kept classes are always included (even outside the namespace filter) so the hierarchy
    # stays intact, e.g. keeping a FIBO module also keeps its Commons superclasses
    seen = set(class_iris)
    i = 0
    while i < len(class_iris):
        for o in g.objects(class_iris[i], RDFS.subClassOf):
            if isinstance(o, URIRef) and not str(o).startswith(BUILTIN_NS) and o not in seen and not (
                    str(o).startswith((SDO_HTTPS, SDO_HTTP)) and _local(str(o)) in {*SDO_DATATYPES, "DataType"}):
                seen.add(o)
                class_iris.append(o)
        i += 1
    if not class_iris:
        raise OntologyImportError("no classes found (expected owl:Class or rdfs:Class definitions)")
    if len(class_iris) > max_classes:
        rep.warn(f"{len(class_iris)} classes found; keeping the first {max_classes} (raise max_classes or filter namespaces)")
        class_iris = class_iris[:max_classes]
    used: set[str] = set()
    names: dict[URIRef, str] = {}
    for iri in class_iris:
        names[iri] = _unique(_pascal(_local(str(iri))), used)
        ns = _ns_of(str(iri))
        rep.namespaces[ns] = rep.namespaces.get(ns, 0) + 1
    classes: dict[str, ClassDef] = {}
    for iri in class_iris:
        parents = sorted((names[o] for o in g.objects(iri, RDFS.subClassOf) if isinstance(o, URIRef) and o in names
                          and o != iri), key=str)
        desc = _text(g, iri, SKOS.definition, RDFS.comment, DCT_DESC)[:400]
        if len(parents) > 1:
            desc = (desc + f" [also a subclass of: {', '.join(parents[1:])}]").strip()
            rep.skip("extra_superclasses")
        classes[names[iri]] = ClassDef(name=names[iri], label=_text(g, iri, SKOS.prefLabel, RDFS.label),
                                       description=desc, parent=parents[0] if parents else None, iri=str(iri),
                                       aliases=_alt_labels(g, iri))
    # break any subclass cycles (equivalent classes modelled as mutual subclasses)
    for c in classes.values():
        seen, cur = {c.name}, c.parent
        while cur:
            if cur in seen:
                rep.warn(f"subclass cycle broken at {c.name}")
                c.parent = None
                break
            seen.add(cur)
            cur = classes[cur].parent if cur in classes else None

    thing_needed = False

    def end(iri_obj, role: str, prop: str) -> str | None:
        nonlocal thing_needed
        if isinstance(iri_obj, URIRef) and iri_obj in names:
            return names[iri_obj]
        if not generic_relations:
            return None
        if iri_obj is not None and not isinstance(iri_obj, BNode | URIRef):
            return None
        thing_needed = True
        return "Thing"

    # ── datatype properties ────────────────────────────────────────────────
    for p in sorted({s for s in g.subjects(RDF.type, OWL.DatatypeProperty) if isinstance(s, URIRef)}, key=str):
        if inc and not wanted(p):
            continue
        domains = [names[d] for d in g.objects(p, RDFS.domain) if isinstance(d, URIRef) and d in names]
        if not domains:
            rep.skip("datatype_property_without_named_domain")
            continue
        rng = next((o for o in g.objects(p, RDFS.range) if isinstance(o, URIRef)), None)
        dt = XSD_TYPES.get(_local(str(rng)), "string") if rng is not None else "string"
        pname = _camel(_local(str(p)))
        if pname in {"id", "name", "label", "ws"}:
            pname = "has" + pname.capitalize()
        for d in domains:
            if any(x.name == pname for x in classes[d].properties):
                continue
            classes[d].properties.append(PropertyDef(name=pname, datatype=dt, iri=str(p),
                                                     description=_text(g, p, SKOS.definition, RDFS.comment)[:200]))
            rep.datatype_properties += 1

    # ── schema.org-style rdf:Property with domainIncludes / rangeIncludes ──
    rel_names: dict[URIRef, str] = {}
    rels: list[RelationDef] = []
    rused: set[str] = set()
    owl_props = set(g.subjects(RDF.type, OWL.DatatypeProperty)) | set(g.subjects(RDF.type, OWL.ObjectProperty))
    for p in sorted({s for s in g.subjects(RDF.type, RDF.Property) if isinstance(s, URIRef)} - owl_props, key=str):
        if inc and not wanted(p) or str(p).startswith(BUILTIN_NS):
            continue
        dom_iris = [o for ns_ in (SDO_HTTPS, SDO_HTTP) for o in g.objects(p, URIRef(ns_ + "domainIncludes"))]
        dom_iris += list(g.objects(p, RDFS.domain))
        rng_iris = [o for ns_ in (SDO_HTTPS, SDO_HTTP) for o in g.objects(p, URIRef(ns_ + "rangeIncludes"))]
        rng_iris += list(g.objects(p, RDFS.range))
        doms = sorted({names[d] for d in dom_iris if isinstance(d, URIRef) and d in names})
        if not doms:
            rep.skip("property_without_known_domain")
            continue
        def is_dtype(r) -> bool:
            return (str(r).startswith((SDO_HTTPS, SDO_HTTP)) and _local(str(r)) in SDO_DATATYPES) or \
                str(r).startswith(str(XSD))
        dtypes = [SDO_DATATYPES.get(_local(str(r))) or XSD_TYPES.get(_local(str(r)), "string")
                  for r in rng_iris if is_dtype(r)]
        cls_rngs = sorted({names[r] for r in rng_iris if isinstance(r, URIRef) and r in names and not is_dtype(r)})
        pname = _camel(_local(str(p)))
        if dtypes and dtypes[0] and not cls_rngs:
            if pname in {"id", "name", "label", "ws"}:
                pname = "has" + pname.capitalize()
            for d in doms[:25]:
                if not any(x.name == pname for x in classes[d].properties):
                    classes[d].properties.append(PropertyDef(name=pname, datatype=dtypes[0], iri=str(p),
                                                             description=_text(g, p, RDFS.comment)[:200]))
                    rep.datatype_properties += 1
            continue
        if not cls_rngs:
            rep.skip("property_without_known_range")
            continue
        dom = doms[0] if len(doms) == 1 else "Thing"
        rng = cls_rngs[0] if len(cls_rngs) == 1 else "Thing"
        if not generic_relations and "Thing" in (dom, rng):
            rep.skip("object_property_without_named_domain_or_range")
            continue
        if "Thing" in (dom, rng):
            thing_needed = True
            rep.generic_relations += 1
        rname = _unique(pname, rused)
        rel_names[p] = rname
        rels.append(RelationDef(name=rname, domain=dom, range=rng, view=_view_for(rname), iri=str(p),
                                label=_text(g, p, RDFS.label), description=_text(g, p, RDFS.comment)[:300]))

    # ── object properties ──────────────────────────────────────────────────
    for p in sorted({s for s in g.subjects(RDF.type, OWL.ObjectProperty) if isinstance(s, URIRef)}, key=str):
        if inc and not wanted(p):
            continue
        dom_obj = next(iter(g.objects(p, RDFS.domain)), None)
        rng_obj = next(iter(g.objects(p, RDFS.range)), None)
        dom, rng = end(dom_obj, "domain", str(p)), end(rng_obj, "range", str(p))
        if dom is None or rng is None:
            rep.skip("object_property_without_named_domain_or_range")
            continue
        if "Thing" in (dom, rng):
            rep.generic_relations += 1
        rname = _unique(_camel(_local(str(p))), rused)
        rel_names[p] = rname
        rels.append(RelationDef(name=rname, domain=dom, range=rng, view=_view_for(rname), iri=str(p),
                                label=_text(g, p, SKOS.prefLabel, RDFS.label), aliases=_alt_labels(g, p),
                                description=_text(g, p, SKOS.definition, RDFS.comment)[:300]))
    for r in rels:
        inv = next((o for o in g.objects(URIRef(r.iri), OWL.inverseOf) if o in rel_names), None) if r.iri else None
        if inv is not None:
            r.inverse_of = rel_names[inv]
    _import_axioms(g, classes, names, rels, rel_names)

    if thing_needed:
        if "Thing" in classes:
            rep.warn("a class named Thing already exists; generic relations attach to it")
        else:
            classes["Thing"] = ClassDef(name="Thing", description="Generic top class (added on import)",
                                        iri=str(OWL.Thing))
        for c in classes.values():
            if c.parent is None and c.name != "Thing":
                c.parent = "Thing"

    _drop_inconsistent_axioms(classes, rels, rep)
    rep.classes, rep.relations = len(classes), len(rels)
    onto = Ontology(name=name, namespace=_guess_namespace(rep.namespaces),
                    description=f"Imported ontology ({len(classes)} classes, {len(rels)} relations)",
                    classes=list(classes.values()), relations=rels)
    return onto, rep


AXIOM_TYPES = {
    OWL.TransitiveProperty: "transitive", OWL.SymmetricProperty: "symmetric", OWL.AsymmetricProperty: "asymmetric",
    OWL.IrreflexiveProperty: "irreflexive", OWL.FunctionalProperty: "functional",
    OWL.InverseFunctionalProperty: "inverse_functional",
}
AXIOM_DEFAULTS = {"disjoint_with": [], "chain": [], "sub_relation_of": None, "inverse_of": None}


def _import_axioms(g: Graph, classes: dict[str, ClassDef], names: dict[URIRef, str], rels: list[RelationDef],
                   rel_names: dict[URIRef, str]) -> None:
    """Map OWL property characteristics, sub-properties, property chains and class disjointness onto the model."""
    for r in rels:
        if not r.iri:
            continue
        u = URIRef(r.iri)
        if r.inverse_of is None:               # schema.org declares inverses with its own predicate
            inv = sorted(rel_names[o] for ns_ in (SDO_HTTPS, SDO_HTTP)
                         for o in g.objects(u, URIRef(ns_ + "inverseOf")) if o in rel_names)
            r.inverse_of = inv[0] if inv else None
        types = set(g.objects(u, RDF.type))
        for owl_type, flag in AXIOM_TYPES.items():
            if owl_type in types:
                setattr(r, flag, True)
        parents = sorted(rel_names[o] for o in g.objects(u, RDFS.subPropertyOf) if o in rel_names and o != u)
        if parents:
            r.sub_relation_of = parents[0]
        for head in g.objects(u, OWL.propertyChainAxiom):
            try:
                members = list(Collection(g, head))
            except Exception:  # malformed rdf:List
                continue
            if 2 <= len(members) <= 4 and all(m in rel_names for m in members):
                chain = [rel_names[m] for m in members]
                if chain not in r.chain:
                    r.chain.append(chain)
        r.chain.sort()
    pairs: set[tuple[str, str]] = set()
    for a, b in g.subject_objects(OWL.disjointWith):
        if a in names and b in names and a != b:
            pairs.add((names[a], names[b]))
    for node in g.subjects(RDF.type, OWL.AllDisjointClasses):
        for head in g.objects(node, OWL.members):
            try:
                members = [names[m] for m in Collection(g, head) if m in names]
            except Exception:  # malformed rdf:List
                continue
            pairs |= {(a, b) for a in members for b in members if a < b}
    for a, b in sorted(pairs):
        if a in classes and b in classes and b not in classes[a].disjoint_with and a not in classes[b].disjoint_with:
            classes[a].disjoint_with.append(b)


def _drop_inconsistent_axioms(classes: dict[str, ClassDef], rels: list[RelationDef], rep: ImportReport) -> None:
    """Source ontologies are not always self-consistent by our rules (e.g. equivalent properties modelled as mutual
    sub-properties). Drop the offending axiom, keep the term, and say so in the report."""
    rmap = {r.name: r for r in rels}
    for _ in range(len(rels) + len(classes) + 1):
        probe = Ontology.model_construct(classes=list(classes.values()), relations=rels)
        errors = [f for f in axiom_findings(probe) if f.severity == "error"]
        if not errors:
            return
        f = errors[0]
        target = classes.get(f.term) if f.kind == "class" else rmap.get(f.term)
        if target is None:  # pragma: no cover - findings always name an existing term
            return
        setattr(target, f.field, AXIOM_DEFAULTS.get(f.field, False))
        rep.skip("inconsistent_axiom")
        rep.warn(f"dropped {f.field} of {f.term}: {f.message}")


def _guess_namespace(counts: dict[str, int]) -> str:
    if not counts:
        return "https://graphbuilder.local/onto#"
    top = max(counts, key=lambda k: counts[k])
    return top if top.endswith(("#", "/")) else top + "#"


def import_files(files: list[tuple[str, bytes]], *, include_namespaces: list[str] | None = None,
                 max_classes: int = 5000, name: str = "imported",
                 generic_relations: bool = True) -> tuple[Ontology, ImportReport]:
    """Entry point: native JSON (single file) or any RDF serialisation(s)."""
    if not files:
        raise OntologyImportError("no files provided")
    if len(files) == 1 and files[0][0].lower().endswith(".json"):
        try:
            data = json.loads(files[0][1])
        except ValueError as e:
            raise OntologyImportError(f"invalid JSON: {e}") from e
        if isinstance(data, dict) and "@context" not in data and "@graph" not in data:
            try:
                onto = Ontology.model_validate(data.get("ontology", data))
            except ValueError as e:
                raise OntologyImportError(f"not a valid GraphBuilder ontology: {e}") from e
            return onto, ImportReport(classes=len(onto.classes), relations=len(onto.relations))
    g = parse_rdf(files)
    return from_rdf(g, include_namespaces=include_namespaces, max_classes=max_classes, name=name,
                    generic_relations=generic_relations)
