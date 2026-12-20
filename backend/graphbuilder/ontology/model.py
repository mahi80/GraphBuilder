"""Ontology model: classes (with inheritance and typed properties) and relations (domain/range/view).

The ontology is the contract for extraction and validation. It is versioned per workspace;
only the active version is used by the pipeline.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, PrivateAttr, field_validator, model_validator

Datatype = Literal["string", "integer", "float", "boolean", "date"]
RelationView = Literal["semantic", "temporal", "causal", "entity"]

CLASS_RE = re.compile(r"^[A-Z][A-Za-z0-9]*$")
NAME_RE = re.compile(r"^[a-z][A-Za-z0-9]*$")
RESERVED = {"id", "name", "label", "ws"}


class PropertyDef(BaseModel):
    name: str
    datatype: Datatype = "string"
    required: bool = False
    description: str = ""
    iri: str | None = None  # original IRI when imported (e.g. FIBO)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not NAME_RE.match(v):
            raise ValueError(f"property '{v}' must be camelCase (e.g. 'dateOfIncorporation')")
        if v in RESERVED:
            raise ValueError(f"property name '{v}' is reserved")
        return v


class ClassDef(BaseModel):
    name: str
    description: str = ""
    parent: str | None = None
    properties: list[PropertyDef] = Field(default_factory=list)
    label: str = ""  # human label (rdfs:label / skos:prefLabel) when imported
    aliases: list[str] = Field(default_factory=list)  # other names for the same concept (skos:altLabel)
    iri: str | None = None
    disjoint_with: list[str] = Field(default_factory=list)  # classes that share no instances with this one

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not CLASS_RE.match(v):
            raise ValueError(f"class '{v}' must be PascalCase (e.g. 'FinancialInstitution')")
        return v


class RelationDef(BaseModel):
    name: str
    domain: str
    range: str
    description: str = ""
    view: RelationView = "entity"
    inverse_of: str | None = None
    label: str = ""
    aliases: list[str] = Field(default_factory=list)  # other names for the same relation (skos:altLabel)
    iri: str | None = None
    # axioms (all optional, off by default; used by the reasoning module and the OWL/SHACL exports)
    transitive: bool = False            # a r b, b r c  =>  a r c
    symmetric: bool = False             # a r b  =>  b r a
    asymmetric: bool = False            # a r b forbids b r a
    irreflexive: bool = False           # a r a is forbidden
    functional: bool = False            # at most one target per source (at a time)
    inverse_functional: bool = False    # at most one source per target (at a time)
    sub_relation_of: str | None = None  # a r b  =>  a parent b
    chain: list[list[str]] = Field(default_factory=list)  # [[r1, r2]]: a r1 b, b r2 c  =>  a <this> c

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not NAME_RE.match(v):
            raise ValueError(f"relation '{v}' must be camelCase (e.g. 'regulatedBy')")
        return v


class AxiomFinding(BaseModel):
    """One ontology self-consistency finding. `error` findings make the ontology invalid; `warning` ones load."""

    severity: Literal["error", "warning"]
    code: str
    message: str
    term: str                 # class or relation the finding is about
    field: str                # the axiom field that causes it (reset it to its default to fix)
    kind: Literal["class", "relation"] = "relation"


def axiom_findings(onto: Ontology) -> list[AxiomFinding]:
    """Self-consistency of the axioms: unknown names, inverse domain/range mismatch, cycles in sub_relation_of,
    symmetric + asymmetric, a class disjoint with itself or an ancestor, malformed chains."""
    out: list[AxiomFinding] = []
    classes = {c.name: c for c in onto.classes}
    rels = {r.name: r for r in onto.relations}

    def add(sev: str, code: str, msg: str, term: str, fld: str, kind: str = "relation") -> None:
        out.append(AxiomFinding(severity=sev, code=code, message=msg, term=term, field=fld, kind=kind))  # type: ignore[arg-type]

    def ancestors(name: str) -> list[str]:
        seen: list[str] = []
        cur: str | None = name
        while cur and cur not in seen:
            seen.append(cur)
            cur = classes[cur].parent if cur in classes else None
        return seen

    def compatible(a: str, b: str) -> bool:
        return a == b or b in ancestors(a) or a in ancestors(b)

    for c in onto.classes:
        for d in c.disjoint_with:
            if d not in classes:
                add("error", "unknown_class", f"class '{c.name}' is disjoint with unknown class '{d}'", c.name,
                    "disjoint_with", "class")
            elif d in ancestors(c.name):
                what = "itself" if d == c.name else f"its ancestor '{d}'"
                add("error", "disjoint_with_ancestor", f"class '{c.name}' cannot be disjoint with {what}", c.name,
                    "disjoint_with", "class")
            elif c.name in ancestors(d):
                add("error", "disjoint_with_ancestor", f"class '{c.name}' cannot be disjoint with its subclass '{d}'",
                    c.name, "disjoint_with", "class")
    for r in onto.relations:
        if r.symmetric and r.asymmetric:
            add("error", "symmetric_and_asymmetric", f"relation '{r.name}' cannot be both symmetric and asymmetric",
                r.name, "asymmetric")
        if r.sub_relation_of:
            if r.sub_relation_of not in rels:
                add("error", "unknown_relation", f"relation '{r.name}' is a sub-relation of unknown relation "
                    f"'{r.sub_relation_of}'", r.name, "sub_relation_of")
            else:
                seen, cur = {r.name}, r.sub_relation_of
                while cur:
                    if cur in seen:
                        add("error", "sub_relation_cycle", f"sub-relation cycle involving '{r.name}'", r.name,
                            "sub_relation_of")
                        break
                    seen.add(cur)
                    cur = rels[cur].sub_relation_of if cur in rels else None
                else:
                    sup = rels[r.sub_relation_of]
                    if not (compatible(r.domain, sup.domain) and compatible(r.range, sup.range)):
                        add("warning", "sub_relation_mismatch",
                            f"relation '{r.name}' ({r.domain} -> {r.range}) does not fit its parent relation "
                            f"'{sup.name}' ({sup.domain} -> {sup.range})", r.name, "sub_relation_of")
        if r.inverse_of:
            inv = rels.get(r.inverse_of)
            if inv is None:
                add("error", "unknown_relation", f"relation '{r.name}' has unknown inverse '{r.inverse_of}'", r.name,
                    "inverse_of")
            elif not (compatible(r.domain, inv.range) and compatible(r.range, inv.domain)):
                add("warning", "inverse_mismatch",
                    f"relation '{r.name}' ({r.domain} -> {r.range}) and its inverse '{inv.name}' "
                    f"({inv.domain} -> {inv.range}) do not have mirrored domain and range", r.name, "inverse_of")
        if (r.symmetric or r.transitive) and not compatible(r.domain, r.range):
            what = "symmetric" if r.symmetric else "transitive"
            add("warning", f"{what}_domain_range", f"relation '{r.name}' is {what} but its domain '{r.domain}' and "
                f"range '{r.range}' are unrelated classes", r.name, what)
        for ch in r.chain:
            if len(ch) < 2 or len(ch) > 4:
                add("error", "bad_chain", f"relation '{r.name}': a chain needs 2 to 4 relations, got {len(ch)}", r.name,
                    "chain")
            missing = [x for x in ch if x not in rels]
            if missing:
                add("error", "unknown_relation", f"relation '{r.name}' has a chain over unknown relation "
                    f"'{missing[0]}'", r.name, "chain")
    return out


class Ontology(BaseModel):
    name: str = "default"
    namespace: str = "https://graphbuilder.local/onto#"
    description: str = ""
    classes: list[ClassDef] = Field(default_factory=list)
    relations: list[RelationDef] = Field(default_factory=list)
    _cidx: dict[str, ClassDef] | None = PrivateAttr(default=None)
    _ridx: dict[str, RelationDef] | None = PrivateAttr(default=None)

    @model_validator(mode="after")
    def _consistency(self) -> Ontology:
        names = [c.name for c in self.classes]
        dupes = {n for n in names if names.count(n) > 1}
        if dupes:
            raise ValueError(f"duplicate classes: {sorted(dupes)}")
        rnames = [r.name for r in self.relations]
        rdupes = {n for n in rnames if rnames.count(n) > 1}
        if rdupes:
            raise ValueError(f"duplicate relations: {sorted(rdupes)}")
        known = set(names)
        for c in self.classes:
            if c.parent and c.parent not in known:
                raise ValueError(f"class '{c.name}' has unknown parent '{c.parent}'")
        for r in self.relations:
            for end in (r.domain, r.range):
                if end not in known:
                    raise ValueError(f"relation '{r.name}' references unknown class '{end}'")
            if r.inverse_of and r.inverse_of not in rnames:
                raise ValueError(f"relation '{r.name}' has unknown inverse '{r.inverse_of}'")
        # cycle check
        parents = {c.name: c.parent for c in self.classes}
        for start in parents:
            seen, cur = set(), start
            while cur:
                if cur in seen:
                    raise ValueError(f"class hierarchy cycle involving '{start}'")
                seen.add(cur)
                cur = parents.get(cur)
        for f in axiom_findings(self):
            if f.severity == "error":
                raise ValueError(f.message)
        return self

    def consistency(self) -> list[AxiomFinding]:
        """Axiom self-consistency findings (errors and warnings); see `axiom_findings`."""
        return axiom_findings(self)

    # ── lookups ───────────────────────────────────────────────────────────
    def cls(self, name: str) -> ClassDef | None:
        idx = getattr(self, "__pydantic_private__", None) and self._cidx
        if not idx or len(idx) != len(self.classes):
            idx = {c.name: c for c in self.classes}
            try:
                self._cidx = idx
            except (AttributeError, TypeError):  # pragma: no cover
                pass
        return idx.get(name)

    def rel(self, name: str) -> RelationDef | None:
        idx = getattr(self, "__pydantic_private__", None) and self._ridx
        if not idx or len(idx) != len(self.relations):
            idx = {r.name: r for r in self.relations}
            try:
                self._ridx = idx
            except (AttributeError, TypeError):  # pragma: no cover
                pass
        return idx.get(name)

    def ancestors(self, name: str) -> list[str]:
        """The class itself followed by all its ancestors."""
        out: list[str] = []
        cur: str | None = name
        while cur and cur not in out:
            out.append(cur)
            c = self.cls(cur)
            cur = c.parent if c else None
        return out

    def is_a(self, name: str, ancestor: str) -> bool:
        return ancestor in self.ancestors(name)

    def all_properties(self, name: str) -> dict[str, PropertyDef]:
        """Properties of a class including inherited ones (child overrides parent)."""
        props: dict[str, PropertyDef] = {}
        for c in reversed(self.ancestors(name)):
            cd = self.cls(c)
            if cd:
                for p in cd.properties:
                    props[p.name] = p
        return props

    def merge(self, other: Ontology) -> Ontology:
        """Return a new ontology with classes/relations of `other` added (existing names win)."""
        classes = list(self.classes)
        have = {c.name for c in classes}
        classes += [c for c in other.classes if c.name not in have]
        rels = list(self.relations)
        rhave = {r.name for r in rels}
        rels += [r for r in other.relations if r.name not in rhave]
        return Ontology(
            name=self.name, namespace=self.namespace, description=self.description,
            classes=classes, relations=rels,
        )

    def subset_for(self, text: str, max_classes: int = 80) -> Ontology:
        """For large ontologies (e.g. FIBO): keep only classes relevant to `text` plus their ancestors,
        and relations among them, so prompts stay small and focused. Small ontologies are returned as-is."""
        if len(self.classes) <= max_classes:
            return self
        words = set(re.findall(r"[a-z]{3,}", text.lower()))

        def score(c: ClassDef) -> float:
            name_toks = set(re.findall(r"[a-z]{3,}", re.sub(r"(?<!^)(?=[A-Z])", " ", c.name).lower()))
            label_toks = set(re.findall(r"[a-z]{3,}", " ".join([c.label or "", *c.aliases]).lower()))
            desc_toks = set(re.findall(r"[a-z]{3,}", (c.description or "").lower()))
            hits = len((name_toks | label_toks) & words)
            return hits * 3 + len(desc_toks & words) * 0.2 + (hits / max(len(name_toks | label_toks), 1))

        ranked = sorted(self.classes, key=score, reverse=True)
        keep: list[str] = []
        for c in ranked:
            if len(keep) >= max_classes:
                break
            if score(c) <= 0 and keep:
                break
            for a in self.ancestors(c.name):
                if a not in keep:
                    keep.append(a)
        # relations whose domain and range resolve inside the kept set (allowing subclass use)
        kept = set(keep)
        rels = [r for r in self.relations if r.domain in kept and r.range in kept]
        classes = [c for c in self.classes if c.name in kept]
        return Ontology.model_construct(name=self.name, namespace=self.namespace, description=self.description,
                                        classes=classes, relations=rels)

    def compact_prompt(self) -> str:
        """A token-efficient rendering of the ontology for LLM prompts."""
        lines = ["CLASSES:"]
        for c in self.classes:
            props = ", ".join(
                f"{p.name}:{p.datatype}{'!' if p.required else ''}" for p in self.all_properties(c.name).values()
            )
            parent = f" (is a {c.parent})" if c.parent else ""
            if c.label and c.label.replace(" ", "").lower() != c.name.lower():
                parent += f' "{c.label}"'
            if c.aliases:
                parent += f" (also called: {', '.join(c.aliases[:8])})"
            desc = f" — {c.description}" if c.description else ""
            lines.append(f"- {c.name}{parent}{desc}" + (f" [props: {props}]" if props else ""))
        lines.append("RELATIONS (domain -relation-> range):")
        for r in self.relations:
            desc = f" — {r.description}" if r.description else ""
            aka = f" (also called: {', '.join(r.aliases[:8])})" if r.aliases else ""
            lines.append(f"- {r.domain} -{r.name}-> {r.range} [{r.view}]{aka}{desc}")
        return "\n".join(lines)
