"""Mapping projects: persistence helpers, connection resolution and mapping validation."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import MappingProject, now
from ..ontology.model import Ontology
from .mapping import Mapping, generate_mapping, table_key
from .sources import SchemaSnapshot, from_database, from_openmetadata, redact_url


class StructuredError(ValueError):
    pass


def resolve_connection(connection: str) -> str:
    """A named source (GB_SOURCES) or a URL that carries no password. Passwords never live in the app DB."""
    if not connection:
        raise StructuredError("no database connection set for this mapping (name a source from GB_SOURCES)")
    sources = get_settings().sources
    if connection in sources:
        return sources[connection]
    if "://" not in connection:
        raise StructuredError(f"unknown source '{connection}'; configured: {sorted(sources) or 'none'}")
    if redact_url(connection) != connection:
        raise StructuredError("URL contains a password; put it in GB_SOURCES and reference it by name")
    return connection


def storable_connection(connection: str) -> str:
    """What we persist: the source name, or the URL only if it has no password."""
    if not connection or connection in get_settings().sources:
        return connection
    return connection if redact_url(connection) == connection else ""


def introspect(s: Session, ws: str, onto: Ontology, *, name: str, origin: str, actor: str,
               connection: str = "", url: str = "", sql_schema: str | None = None, tables: list[str] | None = None,
               om_url: str = "", om_token: str = "", om_database_schema: str = "", om_database: str = "",
               base_iri: str | None = None, om_client=None) -> MappingProject:
    if origin == "openmetadata":
        st = get_settings()
        snap = from_openmetadata(om_url or st.openmetadata_url, om_token or st.openmetadata_token,
                                 database_schema=om_database_schema, database=om_database, tables=tables,
                                 client=om_client)
        if not snap.tables:
            raise StructuredError("OpenMetadata returned no tables for that scope")
        if sql_schema:  # qualify physical names for the database the rows are read from
            for t in snap.tables:
                t.name = f"{sql_schema}.{t.name}"
                for fk in t.foreign_keys:
                    fk.ref_table = f"{sql_schema}.{table_key(fk.ref_table)}"
        stored = storable_connection(connection)
    elif origin == "database":
        target = url or connection
        if not target:
            raise StructuredError("give a source name or a database URL")
        real = get_settings().sources.get(target, target)
        snap = from_database(real, schema=sql_schema, tables=tables)
        stored = storable_connection(target)
    else:
        raise StructuredError(f"unknown origin {origin}")
    m = generate_mapping(snap, onto, base_iri)
    p = MappingProject(workspace_id=ws, name=name, origin=origin, location=snap.location, connection=stored,
                       snapshot=snap.model_dump(), mapping=m.model_dump(), created_by=actor)
    s.add(p)
    s.flush()
    return p


def validate_mapping(m: Mapping, snap: SchemaSnapshot) -> list[str]:
    """Every table/column in an (edited) mapping must exist in the introspected snapshot."""
    errs: list[str] = []
    tables = {t.name: {c.name for c in t.columns} for t in snap.tables}
    keys = {table_key(t) for t in tables}
    for t in m.tables:
        cols = tables.get(t.table)
        if cols is None:
            errs.append(f"unknown table {t.table}")
            continue
        if t.include and not t.subject_columns:
            errs.append(f"{t.table}: choose subject (key) columns; the table has no primary key")
        used = [*t.subject_columns, *([t.label_column] if t.label_column else []), *[c.column for c in t.columns],
                *[c for r in t.relations for c in r.columns]]
        errs += [f"{t.table}: unknown column {c}" for c in used if c not in cols]
        for r in t.relations:
            if table_key(r.ref_table) not in keys:
                errs.append(f"{t.table}: relation to unknown table {r.ref_table}")
            if len(r.columns) != len(r.ref_columns):
                errs.append(f"{t.table}.{r.relation}: column count mismatch")
        for c in t.columns:
            if c.include and not c.property:
                errs.append(f"{t.table}.{c.column}: property name required")
    return errs


def summary(p: MappingProject) -> dict[str, Any]:
    m = p.mapping or {}
    tabs = m.get("tables", [])
    return {"id": p.id, "name": p.name, "origin": p.origin, "location": p.location, "connection": p.connection,
            "tables": len(tabs), "included": sum(1 for t in tabs if t.get("include")),
            "new_classes": sum(1 for t in tabs if t.get("include") and t.get("matched_by") in ("new", "llm")
                               and t.get("new_class")),
            "last_run": p.last_run, "created_by": p.created_by, "created_at": p.created_at,
            "updated_at": p.updated_at}


def touch(p: MappingProject) -> None:
    p.updated_at = now()
