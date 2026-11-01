"""Schema -> ontology mapping: generate, refine with an LLM, apply to the workspace ontology.

Matching order for a table:  glossary term on the table  >  table name ~ class name/label  >  new class.
Columns: an existing (inherited) property of the mapped class, otherwise a new typed property.
Foreign keys become relations; columns classified as PII / sensitive are excluded unless you include them.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field

from ..llm.base import LLM
from ..ontology.importer import _camel, _pascal
from ..ontology.model import ClassDef, Ontology, PropertyDef, RelationDef
from ..pipeline.normalize import similarity
from .sources import SchemaSnapshot, SourceTable

SQL_TO_XSD = {
    "integer": ("INT", "INTEGER", "BIGINT", "SMALLINT", "TINYINT", "BYTEINT", "LONG", "SERIAL", "BIGSERIAL"),
    "float": ("FLOAT", "DOUBLE", "DECIMAL", "NUMERIC", "NUMBER", "REAL", "MONEY"),
    "boolean": ("BOOLEAN", "BOOL", "BIT"),
    "date": ("DATE", "DATETIME", "TIMESTAMP", "TIMESTAMPZ", "TIMESTAMP_NTZ", "TIMESTAMP_LTZ", "TIMESTAMPTZ"),
}
PII_PATTERN = re.compile(r"pii|sensitive|personal|confidential|gdpr|dpdp|phi", re.I)


def datatype_for(sql_type: str) -> str:
    base = re.split(r"[\s(]", (sql_type or "").strip().upper(), maxsplit=1)[0]   # NUMERIC(10,2) -> NUMERIC
    for dt, names in SQL_TO_XSD.items():
        if base in names:
            return dt
    return "string"


def table_key(name: str) -> str:
    return name.split(".")[-1]


class ColumnMap(BaseModel):
    column: str
    property: str
    datatype: Literal["string", "integer", "float", "boolean", "date"] = "string"
    include: bool = True
    reason: str = ""              # why excluded / how matched


class RelationMap(BaseModel):
    columns: list[str]
    ref_table: str
    ref_columns: list[str]
    relation: str
    include: bool = True


class TableMap(BaseModel):
    table: str                    # physical table name used in SQL
    class_name: str
    new_class: bool = True
    parent: str | None = None
    subject_columns: list[str] = Field(default_factory=list)   # primary key -> subject IRI
    label_column: str | None = None                             # human name for the node (e.g. name, title)
    include: bool = True
    matched_by: str = ""          # glossary | name | llm | new
    columns: list[ColumnMap] = Field(default_factory=list)
    relations: list[RelationMap] = Field(default_factory=list)


class Mapping(BaseModel):
    base_iri: str = "https://graphbuilder.local/data/"
    tables: list[TableMap] = Field(default_factory=list)


LABEL_HINTS = ("name", "title", "label", "legal_name", "full_name", "display_name", "description", "code")


def _singular(name: str) -> str:
    n = name
    for suf, rep in (("ies", "y"), ("sses", "ss"), ("ses", "s"), ("xes", "x")):
        if n.lower().endswith(suf):
            return n[: -len(suf)] + rep
    return n[:-1] if n.lower().endswith("s") and not n.lower().endswith("ss") else n


def _match_class(onto: Ontology, t: SourceTable) -> tuple[str | None, str]:
    labels = {c.name: [c.name, c.label or ""] for c in onto.classes}
    for g in t.glossary:                                  # glossary term attached in OpenMetadata
        term = g.split(".")[-1]
        for cname, names in labels.items():
            if any(n and similarity(term, n) >= 0.92 for n in names):
                return cname, "glossary"
    base = _pascal(_singular(table_key(t.name)))
    best, score = None, 0.0
    for cname, names in labels.items():
        sc = max(similarity(base, n) for n in names if n)
        if sc > score:
            best, score = cname, sc
    if best and score >= 0.92:
        return best, "name"
    return None, "new"


def generate_mapping(snap: SchemaSnapshot, onto: Ontology, base_iri: str | None = None) -> Mapping:
    m = Mapping(base_iri=base_iri or "https://graphbuilder.local/data/")
    used_classes = {c.name for c in onto.classes}
    class_of: dict[str, str] = {}
    for t in snap.tables:
        cname, how = _match_class(onto, t)
        new = cname is None
        if new:
            cname = _pascal(_singular(table_key(t.name)))
            while cname in used_classes and cname not in class_of.values():
                cname += "Record"
            used_classes.add(cname)
        class_of[table_key(t.name)] = cname
        existing = onto.all_properties(cname) if not new else {}
        fk_cols = {c for fk in t.foreign_keys for c in fk.columns}
        cols: list[ColumnMap] = []
        for c in t.columns:
            if c.name in fk_cols:
                continue                                   # represented as a relation
            pii = [x for x in c.classifications if PII_PATTERN.search(x)]
            prop = _camel(c.name)
            if prop in {"id", "name", "label", "ws"}:
                prop = "has" + prop.capitalize()
            match = next((p for p in existing if similarity(p, prop) >= 0.92), None)
            surrogate = c.primary_key and len(t.primary_key) == 1 and datatype_for(c.data_type) == "integer"
            cols.append(ColumnMap(
                column=c.name, property=match or prop,
                datatype=existing[match].datatype if match else datatype_for(c.data_type),
                include=not pii and not surrogate,
                reason=(f"excluded: classified {', '.join(pii)}" if pii else
                        "surrogate key (used in the IRI)" if c.primary_key else
                        f"existing property {match}" if match else "")))
        # a real name beats a description: exact name-like columns, then *_name / *_title, then description / code
        label = next((c.name for h in LABEL_HINTS[:6] for c in t.columns if c.name.lower() == h), None) or \
            next((c.name for c in t.columns if any(h in c.name.lower() for h in LABEL_HINTS[:3])), None) or \
            next((c.name for h in LABEL_HINTS[6:] for c in t.columns if c.name.lower() == h), None)
        m.tables.append(TableMap(
            table=t.name, class_name=cname, new_class=new, subject_columns=t.primary_key or [t.columns[0].name],
            label_column=label, matched_by=how, columns=cols, relations=[]))
    # relations from foreign keys (after all classes are known)
    for t, tm in zip(snap.tables, m.tables, strict=True):
        for fk in t.foreign_keys:
            target = class_of.get(table_key(fk.ref_table))
            if not target:
                continue
            col = fk.columns[0]
            base = re.sub(r"_?(id|key|code|fk|ref)$", "", col, flags=re.I) or table_key(fk.ref_table)
            tm.relations.append(RelationMap(columns=fk.columns, ref_table=fk.ref_table, ref_columns=fk.ref_columns,
                                            relation=_camel("has_" + base) if base.lower() != col.lower() else _camel(base)))
    return m


def apply_to_ontology(m: Mapping, onto: Ontology) -> tuple[Ontology, dict[str, int]]:
    """Add the mapping's new classes / properties / relations to the ontology (existing names win)."""
    classes = {c.name: c.model_copy(deep=True) for c in onto.classes}
    rels = {r.name: r for r in onto.relations}
    added = {"classes": 0, "properties": 0, "relations": 0}
    by_table = {table_key(t.table): t for t in m.tables if t.include}
    for t in by_table.values():
        if t.class_name not in classes:
            classes[t.class_name] = ClassDef(name=t.class_name, parent=t.parent if t.parent in classes else None,
                                             description=f"Mapped from table {t.table}")
            added["classes"] += 1
        cls = classes[t.class_name]
        view = Ontology.model_construct(classes=list(classes.values()), relations=[])
        inherited = set(view.all_properties(t.class_name))
        for c in t.columns:
            if c.include and c.property not in inherited:
                cls.properties.append(PropertyDef(name=c.property, datatype=c.datatype, description=f"column {c.column}"))
                inherited.add(c.property)
                added["properties"] += 1
    for t in by_table.values():
        for r in t.relations:
            target = by_table.get(table_key(r.ref_table))
            if r.include and target and r.relation not in rels:
                rels[r.relation] = RelationDef(name=r.relation, domain=t.class_name, range=target.class_name,
                                               description=f"foreign key {t.table}.{','.join(r.columns)}")
                added["relations"] += 1
    new = Ontology(name=onto.name, namespace=onto.namespace, description=onto.description,
                   classes=list(classes.values()), relations=list(rels.values()))
    return new, added


# ── LLM refinement for tables the deterministic matcher couldn't place ──────

class TableSuggestion(BaseModel):
    table: str
    class_name: str = Field(description="An existing ontology class, or a new PascalCase class name")
    parent: str | None = Field(default=None, description="Existing parent class for a new class")
    label_column: str | None = None
    rationale: str = ""


class MappingSuggestions(BaseModel):
    tables: list[TableSuggestion] = Field(default_factory=list)


SUGGEST_SYSTEM = """You map relational tables onto an existing ontology. For each table, choose the best EXISTING
class if one fits (prefer specific subclasses), otherwise propose a new PascalCase class with an existing parent.
Pick the column that best serves as a human-readable label. Use only class names from the ontology or new ones."""


def suggest_with_llm(m: Mapping, snap: SchemaSnapshot, onto: Ontology, llm: LLM, ws: str = "") -> Mapping:
    todo = [t for t in m.tables if t.matched_by == "new"]
    if not todo:
        return m
    by = {table_key(t.name): t for t in snap.tables}
    desc = []
    for t in todo:
        src = by.get(table_key(t.table))
        cols = ", ".join(f"{c.name}:{c.data_type}" + (f" ({c.description[:60]})" if c.description else "")
                         for c in (src.columns if src else [])[:30])
        desc.append(f"- {t.table}: {src.description[:200] if src else ''} [columns: {cols}]")
    view = onto.subset_for(" ".join(desc), max_classes=120)
    out = llm.structured(SUGGEST_SYSTEM, f"ONTOLOGY:\n{view.compact_prompt()}\n\nTABLES:\n" + "\n".join(desc),
                         MappingSuggestions, purpose="schema", workspace_id=ws, max_tokens=2000)
    names = {c.name for c in onto.classes}
    for sug in out.tables:
        tm = next((t for t in todo if table_key(t.table).lower() == table_key(sug.table).lower()), None)
        if not tm or not re.match(r"^[A-Z][A-Za-z0-9]*$", sug.class_name):
            continue
        tm.class_name, tm.matched_by = sug.class_name, "llm"
        tm.new_class = sug.class_name not in names
        tm.parent = sug.parent if sug.parent in names else None
        if sug.label_column and src_has(by.get(table_key(tm.table)), sug.label_column):
            tm.label_column = sug.label_column
    return m


def src_has(t: SourceTable | None, col: str) -> bool:
    return bool(t) and any(c.name == col for c in t.columns)
