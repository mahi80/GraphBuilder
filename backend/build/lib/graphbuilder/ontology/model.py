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
    iri: str | None = None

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
    iri: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not NAME_RE.match(v):
            raise ValueError(f"relation '{v}' must be camelCase (e.g. 'regulatedBy')")
        return v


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
        return self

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
            label_toks = set(re.findall(r"[a-z]{3,}", (c.label or "").lower()))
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
            desc = f" — {c.description}" if c.description else ""
            lines.append(f"- {c.name}{parent}{desc}" + (f" [props: {props}]" if props else ""))
        lines.append("RELATIONS (domain -relation-> range):")
        for r in self.relations:
            desc = f" — {r.description}" if r.description else ""
            lines.append(f"- {r.domain} -{r.name}-> {r.range} [{r.view}]{desc}")
        return "\n".join(lines)
