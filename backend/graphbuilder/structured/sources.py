"""Read relational schemas from OpenMetadata or directly from a database into one neutral snapshot.

OpenMetadata adds what a raw schema lacks: descriptions, glossary terms linked to tables/columns,
PII classifications and owners — all of which drive better, safer mappings.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx
from pydantic import BaseModel, Field

log = logging.getLogger(__name__)


class SourceColumn(BaseModel):
    name: str
    data_type: str = "STRING"
    description: str = ""
    nullable: bool = True
    primary_key: bool = False
    glossary: list[str] = Field(default_factory=list)       # glossary term FQNs / names
    classifications: list[str] = Field(default_factory=list)  # e.g. PII.Sensitive


class ForeignKey(BaseModel):
    columns: list[str]
    ref_table: str
    ref_columns: list[str]


class SourceTable(BaseModel):
    name: str                      # physical name used in SQL (schema-qualified when needed)
    fqn: str = ""
    description: str = ""
    columns: list[SourceColumn] = Field(default_factory=list)
    primary_key: list[str] = Field(default_factory=list)
    foreign_keys: list[ForeignKey] = Field(default_factory=list)
    glossary: list[str] = Field(default_factory=list)
    classifications: list[str] = Field(default_factory=list)
    owners: list[str] = Field(default_factory=list)


class SchemaSnapshot(BaseModel):
    source: str                    # "openmetadata" | "database"
    location: str                  # redacted URL / FQN (never contains secrets)
    tables: list[SourceTable] = Field(default_factory=list)


# ── OpenMetadata ─────────────────────────────────────────────────────────────

def _tags(tags: list[dict[str, Any]] | None) -> tuple[list[str], list[str]]:
    glossary, classes = [], []
    for t in tags or []:
        fqn = t.get("tagFQN") or t.get("name") or ""
        (glossary if t.get("source") == "Glossary" else classes).append(fqn)
    return glossary, classes


def from_openmetadata(base_url: str, token: str, *, database_schema: str = "", database: str = "",
                      tables: list[str] | None = None, client: httpx.Client | None = None,
                      max_tables: int = 500) -> SchemaSnapshot:
    """Read tables of an OpenMetadata databaseSchema (or database) FQN, e.g. 'mysql_prod.bank.core'."""
    if not (database_schema or database):
        raise ValueError("give an OpenMetadata databaseSchema or database FQN, e.g. service.database.schema")
    http = client or httpx.Client(base_url=base_url.rstrip("/"), timeout=60,
                                  headers={"Authorization": f"Bearer {token}"} if token else {})
    params: dict[str, Any] = {"fields": "columns,tableConstraints,tags,owners", "limit": 100}
    params["databaseSchema" if database_schema else "database"] = database_schema or database
    raw: list[dict[str, Any]] = []
    while True:
        r = http.get("/api/v1/tables", params=params)
        if r.status_code == 401:
            raise ValueError("OpenMetadata rejected the token (use a bot JWT with read access)")
        r.raise_for_status()
        body = r.json()
        raw += body.get("data", [])
        after = (body.get("paging") or {}).get("after")
        if not after or len(raw) >= max_tables:
            break
        params["after"] = after
    wanted = {t.lower() for t in tables or []}
    by_fqn = {t.get("fullyQualifiedName", ""): t for t in raw}
    out: list[SourceTable] = []
    for t in raw:
        if wanted and t["name"].lower() not in wanted:
            continue
        g, c = _tags(t.get("tags"))
        cols = []
        for col in t.get("columns", []):
            cg, cc = _tags(col.get("tags"))
            cols.append(SourceColumn(
                name=col["name"], data_type=col.get("dataType") or "STRING", description=col.get("description") or "",
                nullable=col.get("constraint") not in ("NOT_NULL", "PRIMARY_KEY"),
                primary_key=col.get("constraint") == "PRIMARY_KEY", glossary=cg, classifications=cc))
        pk = [c.name for c in cols if c.primary_key]
        fks: list[ForeignKey] = []
        for con in t.get("tableConstraints") or []:
            if con.get("constraintType") == "PRIMARY_KEY" and con.get("columns"):
                pk = con["columns"]
            if con.get("constraintType") == "FOREIGN_KEY" and con.get("referredColumns"):
                # referredColumns are column FQNs: service.database.schema.table.column
                ref = con["referredColumns"]
                ref_table_fqn = ref[0].rsplit(".", 1)[0]
                ref_name = by_fqn.get(ref_table_fqn, {}).get("name") or ref_table_fqn.rsplit(".", 1)[-1]
                fks.append(ForeignKey(columns=con.get("columns") or [], ref_table=ref_name,
                                      ref_columns=[x.rsplit(".", 1)[-1] for x in ref]))
        for c_ in cols:
            c_.primary_key = c_.name in pk
        out.append(SourceTable(
            name=t["name"], fqn=t.get("fullyQualifiedName", ""), description=t.get("description") or "",
            columns=cols, primary_key=pk, foreign_keys=fks, glossary=g, classifications=c,
            owners=[o.get("name", "") for o in t.get("owners") or []]))
    return SchemaSnapshot(source="openmetadata", location=f"{base_url.rstrip('/')} :: {database_schema or database}",
                          tables=out)


# ── direct database (SQLAlchemy inspector) ──────────────────────────────────

def redact_url(url: str) -> str:
    from sqlalchemy.engine import make_url

    try:
        return make_url(url).render_as_string(hide_password=True)
    except Exception:
        return url.split("@")[-1]


def from_database(url: str, *, schema: str | None = None, tables: list[str] | None = None) -> SchemaSnapshot:
    """Introspect any SQLAlchemy-supported database (PostgreSQL, MySQL, SQL Server, Oracle, SQLite …)."""
    from sqlalchemy import create_engine, inspect

    eng = create_engine(url)
    try:
        insp = inspect(eng)
        names = insp.get_table_names(schema=schema)
        wanted = {t.lower() for t in tables or []}
        out: list[SourceTable] = []
        for name in names:
            if wanted and name.lower() not in wanted:
                continue
            pk = (insp.get_pk_constraint(name, schema=schema) or {}).get("constrained_columns") or []
            cols = [SourceColumn(name=c["name"], data_type=str(c["type"]).split("(")[0].upper(),
                                 description=c.get("comment") or "", nullable=bool(c.get("nullable", True)),
                                 primary_key=c["name"] in pk)
                    for c in insp.get_columns(name, schema=schema)]
            fks = [ForeignKey(columns=f["constrained_columns"], ref_table=f["referred_table"],
                              ref_columns=f["referred_columns"])
                   for f in insp.get_foreign_keys(name, schema=schema) if f.get("referred_table")]
            try:
                comment = (insp.get_table_comment(name, schema=schema) or {}).get("text") or ""
            except NotImplementedError:
                comment = ""
            out.append(SourceTable(name=f"{schema}.{name}" if schema else name, fqn=name, description=comment,
                                   columns=cols, primary_key=pk, foreign_keys=fks))
        return SchemaSnapshot(source="database", location=redact_url(url) + (f" :: {schema}" if schema else ""),
                              tables=out)
    finally:
        eng.dispose()
