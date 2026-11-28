"""Ontology-guided text-to-SQL over a mapping project's database.

The language model never writes SQL. It writes a *plan* that references the semantic layer (business terms and
reviewed measures built on the table/column -> class/property mapping). The plan is verified against that layer
and against the data, compiled to SQL by this module, checked by a safety gate and only then executed read-only.
When the layer does not cover a question the answer is "no" with what is missing — never a guess.
"""

from __future__ import annotations

import datetime as dt
import difflib
import math
import os
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import sqlglot
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlglot import exp
from sqlglot.errors import SqlglotError

from ..db import MappingProject, audit, now
from ..llm import get_llm
from ..llm.base import LLM
from .mapping import Mapping, datatype_for, table_key
from .service import StructuredError, resolve_connection
from .sources import SchemaSnapshot
from .text2sql_models import (
    MeasureProposal,
    Plan,
    PlanFilter,
    SemanticProposals,
    T2SMeasure,
    T2SRun,
    T2STerm,
)


class T2SError(ValueError):
    """A request that cannot be carried out (bad input, no connection); shown to the user as-is."""


class UnsafeSQL(ValueError):
    """The safety gate refused a statement."""


class SqlExecError(RuntimeError):
    """The database rejected or aborted a statement."""


# ── settings ─────────────────────────────────────────────────────────────────

def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except ValueError:
        return default


def hard_max_rows() -> int:
    return _env_int("GB_T2S_MAX_ROWS", 5000)


def timeout_s() -> int:
    return _env_int("GB_T2S_TIMEOUT_S", 30)


def distinct_limit() -> int:
    return _env_int("GB_T2S_DISTINCT_LIMIT", 200)


def candidate_limit() -> int:
    return _env_int("GB_T2S_CANDIDATES", 40)


DIALECTS = {"postgresql": "postgres", "postgres": "postgres", "mysql": "mysql", "mariadb": "mysql", "mssql": "tsql",
            "oracle": "oracle", "sqlite": "sqlite", "snowflake": "snowflake", "databricks": "databricks",
            "bigquery": "bigquery", "redshift": "redshift", "duckdb": "duckdb", "trino": "trino", "presto": "presto",
            "clickhouse": "clickhouse"}


def dialect_of(url: str) -> str:
    """sqlglot dialect for a SQLAlchemy URL ('' = generic SQL)."""
    scheme = url.split("://", 1)[0].split("+", 1)[0].strip().lower() if "://" in url else ""
    return DIALECTS.get(scheme, "")


# ── the semantic layer in memory ────────────────────────────────────────────

@dataclass
class TableInfo:
    name: str                       # physical name used in SQL
    key: str                        # short unique name used in term keys and measure expressions
    class_name: str
    columns: dict[str, str]         # usable column -> datatype (excluded / PII columns are absent)
    pk: list[str]
    description: str = ""

    @property
    def alias(self) -> str:
        return re.sub(r"\W", "_", self.key)


@dataclass
class JoinEdge:
    id: str
    child: str                      # table holding the foreign key
    columns: list[str]
    parent: str
    ref_columns: list[str]
    relation: str = ""

    def out(self) -> dict[str, Any]:
        return {"id": self.id, "from_table": self.child, "columns": self.columns, "to_table": self.parent,
                "ref_columns": self.ref_columns, "relation": self.relation}


@dataclass
class Layer:
    project: MappingProject
    dialect: str
    tables: dict[str, TableInfo]
    edges: list[JoinEdge]
    terms: dict[str, T2STerm] = field(default_factory=dict)
    measures: dict[str, T2SMeasure] = field(default_factory=dict)

    def table(self, ref: str) -> TableInfo | None:
        r = ref.lower()
        for t in self.tables.values():
            if r in (t.name.lower(), t.key.lower()):
                return t
        return None


def project_dialect(p: MappingProject) -> str:
    try:
        return dialect_of(resolve_connection(p.connection))
    except StructuredError:
        return dialect_of(p.location or "")


def load_layer(s: Session, p: MappingProject) -> Layer:
    m = Mapping(**(p.mapping or {}))
    snap = SchemaSnapshot(**(p.snapshot or {"source": "database", "location": ""}))
    src = {t.name: t for t in snap.tables}
    included = [t for t in m.tables if t.include]
    short = [table_key(t.table) for t in included]
    tables: dict[str, TableInfo] = {}
    for t in included:
        st = src.get(t.table)
        types = {c.name: datatype_for(c.data_type) for c in (st.columns if st else [])}
        cols = {c: types.get(c, "string") for c in t.subject_columns}
        cols |= {c: types.get(c, "string") for r in t.relations if r.include for c in r.columns}
        cols |= {c.column: c.datatype for c in t.columns if c.include}
        k = table_key(t.table)
        tables[t.table] = TableInfo(name=t.table, key=k if short.count(k) == 1 else t.table, class_name=t.class_name,
                                    columns=cols, pk=list(t.subject_columns), description=st.description if st else "")
    by_key = {table_key(n).lower(): n for n in tables}
    edges: dict[tuple, JoinEdge] = {}

    def add(child: str, cols: list[str], ref: str, ref_cols: list[str], relation: str) -> None:
        parent = ref if ref in tables else by_key.get(table_key(ref).lower())
        if not parent or parent == child or len(cols) != len(ref_cols) or not cols:
            return
        sig = (child, tuple(cols), parent, tuple(ref_cols))
        if sig in edges:
            edges[sig].relation = edges[sig].relation or relation
            return
        eid = f"{tables[child].key}.{'+'.join(cols)}->{tables[parent].key}"
        edges[sig] = JoinEdge(eid, child, list(cols), parent, list(ref_cols), relation)

    for t in included:
        for r in t.relations:
            if r.include:
                add(t.table, r.columns, r.ref_table, r.ref_columns, r.relation)
        for fk in (src[t.table].foreign_keys if t.table in src else []):
            add(t.table, fk.columns, fk.ref_table, fk.ref_columns, "")
    layer = Layer(project=p, dialect=project_dialect(p), tables=tables, edges=list(edges.values()))
    layer.terms = {t.key: t for t in s.scalars(select(T2STerm).where(T2STerm.project_id == p.id)
                                               .order_by(T2STerm.key))}
    layer.measures = {x.key: x for x in s.scalars(select(T2SMeasure).where(T2SMeasure.project_id == p.id)
                                                  .order_by(T2SMeasure.key))}
    return layer


# ── safety gate ──────────────────────────────────────────────────────────────

_FORBIDDEN_NAMES = ("Insert", "Update", "Delete", "Merge", "Create", "Drop", "Alter", "AlterTable", "TruncateTable",
                    "Command", "Copy", "Into", "Lock", "Pragma", "Set", "Use", "Grant", "Revoke", "Transaction",
                    "Commit", "Rollback", "LoadData", "Attach", "Detach", "Execute", "Analyze", "Kill", "Refresh",
                    "Export", "Cache", "Uncache", "Describe", "Show")
FORBIDDEN_NODES: tuple[type, ...] = tuple(getattr(exp, n) for n in _FORBIDDEN_NAMES if hasattr(exp, n))
DENIED_FUNCTIONS = {
    "sleep", "benchmark", "load_file", "load_extension", "readfile", "writefile", "copy", "dblink", "dblink_exec",
    "dblink_connect", "lo_import", "lo_export", "openrowset", "opendatasource", "openquery", "query_to_xml",
    "set_config", "current_setting", "system", "shell", "waitfor", "file", "fts3_tokenizer", "edit", "getvariable",
    "http_get", "http_post", "url", "s3", "remote", "mysql", "postgresql", "odbc", "jdbc", "hdfs",
}
DENIED_PREFIXES = ("pg_", "dblink", "lo_", "xp_", "sp_", "utl_", "dbms_", "sys_", "read_", "write_", "file_")
# functions sqlglot has no class for are refused unless listed here (or in GB_T2S_ALLOWED_FUNCTIONS, comma-separated)
ALLOWED_PLAIN_FUNCTIONS = {"strftime", "julianday", "date", "datetime", "time", "ifnull", "nvl", "iif", "instr",
                           "typeof", "printf", "format", "to_char", "date_part", "datepart", "date_format"}


def _allowed_plain() -> set[str]:
    extra = {x.strip().lower() for x in os.environ.get("GB_T2S_ALLOWED_FUNCTIONS", "").split(",") if x.strip()}
    return ALLOWED_PLAIN_FUNCTIONS | extra


def _function_problem(tree: exp.Expression) -> str | None:
    allowed = _allowed_plain()
    for dot in tree.find_all(exp.Dot):
        if dot.find(exp.Func):
            return f"schema-qualified function call is not allowed: {dot.sql()[:80]}"
    for f in tree.find_all(exp.Func):
        plain = isinstance(f, exp.Anonymous)
        name = (f.name if plain else f.sql_name()).lower()
        if name in DENIED_FUNCTIONS or name.startswith(DENIED_PREFIXES):
            return f"function {name}() is not allowed"
        if plain and name not in allowed:
            return f"function {name}() is not on the allowed list"
    return None


def _enforce_limit(tree: exp.Select, cap: int) -> None:
    cur = tree.args.get("limit")
    n: int | None = None
    if cur is not None:
        lit = cur.args.get("expression") if isinstance(cur, exp.Limit) else cur.args.get("count")
        if isinstance(lit, exp.Literal) and not lit.is_string and str(lit.this).isdigit():
            n = int(lit.this)
    tree.set("limit", exp.Limit(expression=exp.Literal.number(min(n, cap) if n is not None else cap)))


def safety_gate(sql: str, dialect: str, allowed_tables: Iterable[str], max_rows: int) -> str:
    """Parse `sql`; allow one read-only SELECT over mapped tables; cap its LIMIT; return the SQL to execute
    (re-generated from the parsed tree, so what runs is exactly what was checked)."""
    try:
        stmts = [x for x in sqlglot.parse(sql, read=dialect or None) if x is not None]
    except SqlglotError as e:
        raise UnsafeSQL(f"the SQL could not be parsed: {str(e).splitlines()[0][:200]}") from e
    if len(stmts) != 1:
        raise UnsafeSQL("exactly one statement is allowed" if stmts else "empty statement")
    tree = stmts[0]
    if not isinstance(tree, exp.Select):
        raise UnsafeSQL(f"only a single SELECT is allowed (got {type(tree).__name__.upper()})")
    bad = next(iter(tree.find_all(*FORBIDDEN_NODES)), None)
    if bad is not None:
        raise UnsafeSQL(f"{type(bad).__name__.upper()} is not allowed in a query")
    problem = _function_problem(tree)
    if problem:
        raise UnsafeSQL(problem)
    names = {t.lower() for t in allowed_tables}
    ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    for t in tree.find_all(exp.Table):
        if not t.name:
            raise UnsafeSQL("table functions are not allowed")
        full = ".".join(x for x in (t.catalog, t.db, t.name) if x).lower()
        if not t.db and full in ctes:
            continue
        if full not in names:
            raise UnsafeSQL(f"table {full} is not part of the mapping")
    _enforce_limit(tree, max_rows)
    return tree.sql(dialect=dialect or None, comments=False)


# ── execution (read-only, time-limited) ─────────────────────────────────────

@dataclass
class QueryResult:
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool
    ms: int


def session_guards(dialect: str, seconds: int) -> list[str]:
    """Statements that make the session read-only and time-limited, where the dialect has them."""
    ms = seconds * 1000
    if dialect in ("postgres", "redshift"):
        return ["SET TRANSACTION READ ONLY", f"SET LOCAL statement_timeout = {ms}"]
    if dialect == "mysql":
        return ["SET SESSION TRANSACTION READ ONLY", f"SET SESSION MAX_EXECUTION_TIME = {ms}"]
    if dialect == "sqlite":
        return ["PRAGMA query_only = ON"]
    if dialect == "snowflake":
        return [f"ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS = {seconds}"]
    if dialect == "databricks":
        return [f"SET statement_timeout = {seconds}"]
    if dialect == "duckdb":
        return ["SET enable_external_access = false"]
    return []


def _json_value(v: Any) -> Any:
    if v is None or isinstance(v, bool | int | str):
        return v
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() and v.as_tuple().exponent >= 0 else float(v)
    if isinstance(v, dt.datetime | dt.date | dt.time):
        return v.isoformat()
    if isinstance(v, bytes | bytearray | memoryview):
        return f"<{len(bytes(v))} bytes>"
    return str(v)


def _db_message(e: Exception) -> str:
    orig = getattr(e, "orig", None) or e
    return (str(orig).strip().splitlines() or ["database error"])[0][:300]


def run_sql(url: str, dialect: str, sql: str, max_rows: int, seconds: int | None = None) -> QueryResult:
    """Run one already-gated SELECT. Fetches at most max_rows + 1 rows to detect truncation; always rolls back."""
    from sqlalchemy import create_engine

    seconds = seconds or timeout_s()
    t0 = time.monotonic()
    eng = create_engine(url)
    try:
        with eng.connect() as conn:
            for stmt in session_guards(dialect, seconds):
                try:
                    conn.exec_driver_sql(stmt)
                except SQLAlchemyError:      # pragma: no cover - driver without that setting; the gate still holds
                    conn.rollback()
            if dialect == "sqlite":
                deadline = time.monotonic() + seconds
                conn.connection.driver_connection.set_progress_handler(
                    lambda: 1 if time.monotonic() > deadline else 0, 2000)
            try:
                # no_parameters: the driver gets the text as-is ('%' and ':' in literals are not placeholders)
                res = conn.execution_options(no_parameters=True).exec_driver_sql(sql)
                cols = [str(c) for c in res.keys()]
                rows = res.fetchmany(max_rows + 1)
            finally:
                conn.rollback()
    except SQLAlchemyError as e:
        raise SqlExecError(_db_message(e)) from e
    finally:
        eng.dispose()
    out = [[_json_value(v) for v in r] for r in rows[:max_rows]]
    return QueryResult(cols, out, len(rows) > max_rows, int((time.monotonic() - t0) * 1000))


# ── small helpers ────────────────────────────────────────────────────────────

_STOP = {"the", "a", "an", "of", "for", "in", "on", "by", "to", "and", "or", "is", "are", "what", "which", "show",
         "me", "list", "all", "how", "many", "much", "with", "per", "each", "that", "have", "has", "do", "does",
         "give", "get", "from", "at", "as", "their", "our", "my", "there", "were", "was", "who", "whose"}


def humanize(name: str) -> str:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    return re.sub(r"[\W_]+", " ", s).strip().lower()


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", humanize(name)).strip("_")


def _stem(w: str) -> str:
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    return w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w


def tokens(text: str) -> set[str]:
    return {_stem(w) for w in humanize(text).split() if w not in _STOP and len(w) > 1}


def _overlap(q: set[str], t: set[str]) -> float:
    """Share of the term's words found in the question (near-spellings count 0.8)."""
    if not q or not t:
        return 0.0
    hit = 0.0
    for w in t:
        if w in q:
            hit += 1
        elif difflib.get_close_matches(w, q, n=1, cutoff=0.86):
            hit += 0.8
    return hit / len(t)


def _cos(a: list[float], b: list[float]) -> float:
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(x * x for x in b))
    return sum(x * y for x, y in zip(a, b, strict=False)) / (na * nb) if na and nb else 0.0


def _embed(llm: LLM | None, texts: list[str]) -> list[list[float]] | None:
    if llm is None or not texts:
        return None
    try:
        vecs = llm.embed(texts)
    except Exception:                 # embeddings are optional: retrieval falls back to words
        return None
    return vecs if vecs and len(vecs) == len(texts) else None


def _clean_synonyms(values: Iterable[str], name: str = "") -> list[str]:
    out: list[str] = []
    seen = {name.strip().lower()}
    for v in values:
        v = str(v).strip()[:100]
        if v and v.lower() not in seen:
            seen.add(v.lower())
            out.append(v)
    return out[:20]


# ── measures: parse, validate, rewrite ──────────────────────────────────────

def _col_table_ref(c: exp.Column) -> str:
    return ".".join(x for x in (c.catalog, c.db, c.table) if x)


def _resolve_columns(layer: Layer, node: exp.Expression, what: str) -> set[str]:
    """Every column must be `table.column` on a mapped table; returns the physical table names used."""
    used: set[str] = set()
    for c in list(node.find_all(exp.Column)):
        ref = _col_table_ref(c)
        if not ref:
            raise T2SError(f"{what}: write columns as table.column (found bare column '{c.name}')")
        t = layer.table(ref)
        if t is None:
            raise T2SError(f"{what}: table '{ref}' is not in the mapping")
        actual = next((n for n in t.columns if n.lower() == c.name.lower()), None)
        if actual is None:
            raise T2SError(f"{what}: column {t.key}.{c.name} is not mapped (or is excluded)")
        c.replace(exp.column(actual, table=t.alias, quoted=True))
        used.add(t.name)
    return used


def _parse_fragment(layer: Layer, sql: str, what: str, *, predicate: bool) -> exp.Expression:
    try:
        stmts = sqlglot.parse(f"SELECT 1 WHERE {sql}" if predicate else f"SELECT {sql}", read=layer.dialect or None)
    except SqlglotError as e:
        raise T2SError(f"{what}: not valid SQL ({str(e).splitlines()[0][:160]})") from e
    if len(stmts) != 1 or not isinstance(stmts[0], exp.Select):
        raise T2SError(f"{what}: must be a single SQL expression")
    tree = stmts[0]
    extra = [k for k in ("from_", "from", "joins", "group", "having", "order", "limit", "with_", "with")
             if tree.args.get(k)] + ([] if predicate else [k for k in ("where",) if tree.args.get(k)])
    if extra or len(tree.expressions) != 1:
        raise T2SError(f"{what}: must be a single SQL expression, not a query")
    node = tree.args["where"].this if predicate else tree.expressions[0]
    if isinstance(node, exp.Alias):
        node = node.this
    if node.find(exp.Select, exp.Subquery, exp.Window, *FORBIDDEN_NODES):
        raise T2SError(f"{what}: sub-queries and window functions are not allowed")
    problem = _function_problem(node)
    if problem:
        raise T2SError(f"{what}: {problem}")
    return node


@dataclass
class ParsedMeasure:
    expr: exp.Expression           # columns already rewritten to quoted alias.column
    tables: set[str]
    fanout_safe: bool              # MIN / MAX / COUNT(DISTINCT ..) are not inflated by one-to-many joins


def parse_measure(layer: Layer, expression: str, filters: list[str], table: str = "") -> ParsedMeasure:
    """Validate a measure against the mapping and return its expression with the filters folded into the
    aggregates (SUM(CASE WHEN filter THEN x END)), so several measures can share one query."""
    node = _parse_fragment(layer, expression, "expression", predicate=False)
    aggs = list(node.find_all(exp.AggFunc))
    if not aggs:
        raise T2SError("expression: a measure must aggregate (SUM, COUNT, AVG, MIN, MAX …)")
    tables = _resolve_columns(layer, node, "expression")
    conds = []
    for f in filters:
        cond = _parse_fragment(layer, f, f"filter '{f[:60]}'", predicate=True)
        if cond.find(exp.AggFunc):
            raise T2SError(f"filter '{f[:60]}': aggregates are not allowed in a filter")
        tables |= _resolve_columns(layer, cond, f"filter '{f[:60]}'")
        conds.append(cond)
    if table:
        t = layer.table(table)
        if t is None:
            raise T2SError(f"table '{table}' is not in the mapping")
        tables.add(t.name)
    if not tables:
        raise T2SError("name the table this measure counts (e.g. COUNT(*) needs a table)")
    if conds:
        cond = exp.and_(*conds) if len(conds) > 1 else conds[0]
        for a in aggs:
            arg = a.this
            if isinstance(arg, exp.Distinct):
                arg.set("expressions", [exp.case().when(cond.copy(), e.copy()) for e in arg.expressions])
            elif arg is None or isinstance(arg, exp.Star):
                a.set("this", exp.case().when(cond.copy(), exp.Literal.number(1)))
            else:
                a.set("this", exp.case().when(cond.copy(), arg.copy()))
    safe = all(isinstance(a, exp.Min | exp.Max) or (isinstance(a, exp.Count) and isinstance(a.this, exp.Distinct))
               for a in aggs)
    return ParsedMeasure(node, tables, safe)


# ── bootstrap the layer from the mapping ────────────────────────────────────

def bootstrap(s: Session, ws: str, p: MappingProject, actor: str, *, use_llm: bool = False,
              llm: LLM | None = None) -> dict[str, Any]:
    """Create missing terms from the mapping (existing terms keep their edits) and draft count measures."""
    layer = load_layer(s, p)
    snap = SchemaSnapshot(**(p.snapshot or {"source": "database", "location": ""}))
    comments = {(t.name, c.name): c.description for t in snap.tables for c in t.columns}
    props = {(t.table, c.column): c.property for t in Mapping(**(p.mapping or {})).tables for c in t.columns}
    created = 0
    wanted: set[str] = set()

    def ensure(key: str, **kw: Any) -> None:
        nonlocal created
        wanted.add(key)
        if key not in layer.terms:
            term = T2STerm(workspace_id=ws, project_id=p.id, key=key, source="bootstrap", created_by=actor, **kw)
            s.add(term)
            layer.terms[key] = term
            created += 1

    for t in layer.tables.values():
        name = humanize(t.class_name)
        ensure(t.key, kind="entity", name=name, class_name=t.class_name, table=t.name,
               synonyms=_clean_synonyms([humanize(table_key(t.name)), name + "s"], name), description=t.description)
        fk_cols = {c for e in layer.edges if e.child == t.name for c in e.columns}
        for col, dtype in t.columns.items():
            if col in fk_cols and col not in t.pk:
                continue                                    # join columns are used through join paths
            prop = props.get((t.name, col), "")
            cname = humanize(col)
            ensure(f"{t.key}.{col}", kind="attribute", name=f"{name} {cname}", class_name=t.class_name, property=prop,
                   table=t.name, column=col, datatype=dtype, description=comments.get((t.name, col), ""),
                   synonyms=_clean_synonyms([cname, humanize(prop)], f"{name} {cname}"))
    measures = 0
    for t in layer.tables.values():
        key = f"{slug(t.class_name)}_count"
        if len(t.pk) == 1 and key not in layer.measures:
            m = T2SMeasure(workspace_id=ws, project_id=p.id, key=key, name=f"{humanize(t.class_name)} count",
                           description=f"Number of distinct {humanize(t.class_name)} records",
                           expression=f"COUNT(DISTINCT {t.key}.{t.pk[0]})", table=t.name,
                           grain=f"one row per {humanize(t.class_name)}", source="bootstrap", created_by=actor)
            s.add(m)
            layer.measures[key] = m
            measures += 1
    stale = sorted(k for k, term in layer.terms.items() if _term_problem(layer, term))
    out: dict[str, Any] = {"terms_created": created, "terms_total": len(layer.terms), "measures_drafted": measures,
                           "stale_terms": stale, "llm": None}
    if use_llm:
        out["llm"] = _llm_proposals(s, ws, layer, actor, llm or get_llm())
    s.flush()
    return out


PROPOSE_SYSTEM = """You improve a semantic layer used for answering business questions over a database.
1. For terms, propose synonyms business users would actually say (not rephrasings of the column name).
2. Propose useful measures as SQL aggregates over table.column references from the list (SUM, COUNT, AVG, MIN, MAX),
   with optional filters written as SQL predicates. Use only the tables and columns listed."""


def _llm_proposals(s: Session, ws: str, layer: Layer, actor: str, llm: LLM) -> dict[str, Any]:
    lines = [f"- {t.key} ({t.kind}, {t.datatype if t.kind == 'attribute' else t.class_name}): {t.name}"
             + (f" — {t.description[:120]}" if t.description else "") for t in layer.terms.values()]
    have = [f"- {m.key}: {m.expression}" for m in layer.measures.values()]
    try:
        prop = llm.structured(PROPOSE_SYSTEM, "TERMS (key = table.column):\n" + "\n".join(lines[:400])
                              + "\n\nEXISTING MEASURES:\n" + ("\n".join(have) or "(none)"),
                              SemanticProposals, purpose="text2sql", workspace_id=ws, max_tokens=3000)
    except Exception as e:            # the layer stays usable without the model
        return {"error": str(e)[:300], "synonyms_added": 0, "measures_drafted": 0, "rejected": []}
    added = 0
    for sp in prop.synonyms:
        term = layer.terms.get(sp.key)
        if term is None:
            continue
        merged = _clean_synonyms([*term.synonyms, *sp.synonyms], term.name)
        added += len(merged) - len(term.synonyms)
        if merged != term.synonyms:
            term.synonyms, term.embedding, term.updated_at = merged, None, now()
    drafted, rejected = 0, []
    for mp in prop.measures:
        try:
            m = _new_measure(layer, ws, actor, mp, source="llm")
        except T2SError as e:
            rejected.append({"name": mp.name, "reason": str(e)})
            continue
        s.add(m)
        layer.measures[m.key] = m
        drafted += 1
    return {"error": "", "synonyms_added": added, "measures_drafted": drafted, "rejected": rejected}


def _new_measure(layer: Layer, ws: str, actor: str, mp: MeasureProposal, *, source: str, table: str = "",
                 synonyms: list[str] | None = None) -> T2SMeasure:
    key = slug(mp.name)
    if not key:
        raise T2SError("measure name must contain letters or digits")
    if key in layer.measures:
        raise T2SError(f"a measure named '{key}' already exists")
    if key in layer.terms:
        raise T2SError(f"'{key}' is already the key of a term; choose another measure name")
    parsed = parse_measure(layer, mp.expression, mp.filters, table)
    home = layer.table(table).name if table else (next(iter(parsed.tables)) if len(parsed.tables) == 1 else "")
    return T2SMeasure(workspace_id=ws, project_id=layer.project.id, key=key, name=mp.name.strip(),
                      synonyms=_clean_synonyms(synonyms or [], mp.name), description=mp.description,
                      expression=mp.expression.strip(), table=home, grain=mp.grain, filters=list(mp.filters),
                      status="draft", source=source, created_by=actor)


def _term_problem(layer: Layer, term: T2STerm) -> str | None:
    t = layer.tables.get(term.table)
    if t is None:
        return f"term '{term.key}' points at table {term.table}, which is no longer in the mapping"
    if term.kind == "attribute" and term.column not in t.columns:
        return f"term '{term.key}' points at column {term.table}.{term.column}, which is no longer mapped"
    return None


def new_term(layer: Layer, ws: str, actor: str, *, kind: str, name: str, synonyms: list[str], description: str,
             table: str, column: str) -> T2STerm:
    t = layer.table(table)
    if t is None:
        raise T2SError(f"table '{table}' is not in the mapping")
    if kind == "entity":
        key, col, dtype = t.key, "", "string"
    else:
        col = next((c for c in t.columns if c.lower() == column.lower()), "")
        if not col:
            raise T2SError(f"column {t.key}.{column} is not mapped (or is excluded from the mapping)")
        key, dtype = f"{t.key}.{col}", t.columns[col]
    if key in layer.terms:
        raise T2SError(f"a term for '{key}' already exists; add synonyms to it instead")
    if key in layer.measures:
        raise T2SError(f"'{key}' is already the key of a measure")
    prop = next((c.property for m in Mapping(**layer.project.mapping).tables if m.table == t.name
                 for c in m.columns if c.column == col), "")
    return T2STerm(workspace_id=ws, project_id=layer.project.id, key=key, kind=kind, name=name.strip(),
                   synonyms=_clean_synonyms(synonyms, name), description=description, class_name=t.class_name,
                   property=prop, table=t.name, column=col, datatype=dtype, source="manual", created_by=actor)


# ── retrieval of candidates ─────────────────────────────────────────────────

@dataclass
class Candidates:
    terms: list[T2STerm]
    measures: list[T2SMeasure]
    examples: list[T2SRun]
    method: str                     # lexical | lexical+embeddings


def _item_text(x: T2STerm | T2SMeasure) -> str:
    return "; ".join(v for v in (x.name, ", ".join(x.synonyms or []), x.description) if v)


def _lexical(q: set[str], x: T2STerm | T2SMeasure) -> float:
    names = [x.name, *(x.synonyms or []), x.key.replace(".", " ")]
    best = max(_overlap(q, tokens(n)) for n in names)
    return best + 0.3 * _overlap(tokens(x.description or ""), q)


def retrieve(s: Session, layer: Layer, question: str, llm: LLM | None = None) -> Candidates:
    """Rank terms, measures and confirmed-good past questions for the question (words + embeddings if available)."""
    q = tokens(question)
    items: list[T2STerm | T2SMeasure] = [*layer.terms.values(), *layer.measures.values()]
    examples = list(s.scalars(select(T2SRun).where(
        T2SRun.project_id == layer.project.id, T2SRun.feedback == "up", T2SRun.executed.is_(True),
        T2SRun.origin != "eval").order_by(T2SRun.created_at.desc()).limit(200)))
    examples = [r for r in examples if r.question.strip()]
    score = {id(x): _lexical(q, x) for x in items}
    ex_score = {r.id: _overlap(q, tokens(r.question)) * _overlap(tokens(r.question), q) for r in examples}
    method = "lexical"
    todo = [x for x in [*items, *examples] if not x.embedding]
    vecs = _embed(llm, [question, *[x.question if isinstance(x, T2SRun) else _item_text(x) for x in todo]])
    if vecs:
        method = "lexical+embeddings"
        for x, v in zip(todo, vecs[1:], strict=True):
            x.embedding = list(v)
        for x in items:
            score[id(x)] += max(0.0, _cos(vecs[0], x.embedding))
        for r in examples:
            ex_score[r.id] = max(ex_score[r.id], _cos(vecs[0], r.embedding))
    k = candidate_limit()
    terms = sorted(layer.terms.values(), key=lambda x: (-score[id(x)], x.key))
    if len(terms) > k:
        terms = terms[:k]
        have = {t.key for t in terms}
        for t in list(terms):                       # keep the entity of every chosen attribute
            ent = next((e for e in layer.terms.values() if e.kind == "entity" and e.table == t.table), None)
            if ent is not None and ent.key not in have:
                have.add(ent.key)
                terms.append(ent)
    measures = sorted(layer.measures.values(), key=lambda x: (-score[id(x)], x.key))[:max(5, k // 2)]
    good = sorted((r for r in examples if ex_score[r.id] >= 0.25), key=lambda r: -ex_score[r.id])[:3]
    return Candidates(terms, measures, good, method)


PLAN_SYSTEM = """You turn a business question into a query PLAN over a semantic layer. You never write SQL.
Rules:
- Reference ONLY the keys listed under ENTITIES, ATTRIBUTES and MEASURES. Never invent a key.
- If the question needs a concept, metric or filter that is not listed, set answerable="no", explain in `reason`
  and list the absent concepts in `missing`. Do not substitute a loosely related term. If only part can be
  answered, set answerable="partial", plan that part and say what is left out.
- If the question can be read in more than one way (which date, which amount, which relationship), put ONE short
  question for the user in `clarification` and leave the rest empty.
- Prefer a listed measure over an ad-hoc aggregate; prefer certified measures over drafts.
- Filters carry the literal value the user gave. Time ranges: ISO dates, start inclusive, end exclusive.
- group_by lists attributes to break measures down by; `columns` lists attributes to show for row listings."""


def _plan_prompt(layer: Layer, question: str, cands: Candidates, repair: tuple[Plan, str] | None) -> str:
    ents = [f"- {t.key}: {t.name}" + (f" (also: {', '.join(t.synonyms)})" if t.synonyms else "")
            + (f" — {t.description[:160]}" if t.description else "") for t in cands.terms if t.kind == "entity"]
    attrs = [f"- {t.key} [{t.datatype}]: {t.name}" + (f" (also: {', '.join(t.synonyms)})" if t.synonyms else "")
             + (f" — {t.description[:160]}" if t.description else "") for t in cands.terms if t.kind == "attribute"]
    meas = [f"- {m.key} [{m.status}]: {m.name}" + (f" — {m.description[:160]}" if m.description else "")
            + (f" (grain: {m.grain})" if m.grain else "") for m in cands.measures]
    shown = {t.table for t in cands.terms}
    joins = [f"- {e.id}" + (f" ({e.relation})" if e.relation else "") for e in layer.edges
             if e.child in shown and e.parent in shown]
    parts = [f"TODAY: {dt.date.today().isoformat()}", "ENTITIES:\n" + ("\n".join(ents) or "(none)"),
             "ATTRIBUTES:\n" + ("\n".join(attrs) or "(none)"), "MEASURES:\n" + ("\n".join(meas) or "(none)"),
             "JOIN PATHS (id):\n" + ("\n".join(joins) or "(none)")]
    if cands.examples:
        parts.append("EXAMPLES (confirmed by users):\n" + "\n".join(
            f"Q: {r.question}\nPLAN: {Plan(**r.plan).model_dump_json(exclude_defaults=True)}" for r in cands.examples))
    if repair:
        parts.append(f"YOUR PREVIOUS PLAN:\n{repair[0].model_dump_json(exclude_defaults=True)}\n"
                     f"It was compiled to SQL and the database rejected it: {repair[1]}\n"
                     "Write a corrected plan, or set answerable=\"no\" if it cannot be fixed.")
    parts.append(f"QUESTION: {question}")
    return "\n\n".join(parts)


# ── verification ─────────────────────────────────────────────────────────────

ValuesFn = Callable[[str, str], list[Any] | None]


@dataclass
class Output:
    alias: str
    ref: str                        # what order_by may name (term key / measure key / alias)
    kind: str                       # column | bucket | measure | aggregate
    term: T2STerm | None = None
    measure: ParsedMeasure | None = None
    func: str = ""


@dataclass
class Verified:
    plan: Plan
    errors: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    clarification: str | None = None
    corrections: list[dict[str, Any]] = field(default_factory=list)
    join_options: list[list[str]] = field(default_factory=list)
    uses_draft: bool = False
    outputs: list[Output] = field(default_factory=list)
    tables: list[str] = field(default_factory=list)
    joins: list[tuple[JoinEdge, str]] = field(default_factory=list)
    having: list[tuple[ParsedMeasure, PlanFilter]] = field(default_factory=list)


def _iso(value: Any) -> dt.datetime:
    if not isinstance(value, str):
        raise ValueError("expected an ISO date")
    v = value.strip()
    return dt.datetime.fromisoformat(v + "T00:00:00" if len(v) == 10 else v.replace("Z", "+00:00"))


def coerce(value: Any, datatype: str) -> Any:
    """Check a literal against the column's type; raises ValueError with a plain message."""
    if value is None or isinstance(value, list | dict):
        raise ValueError("a single value is required")
    if datatype in ("integer", "float"):
        if isinstance(value, bool):
            raise ValueError(f"{value!r} is not a number")
        try:
            f = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{value!r} is not a number") from None
        if not math.isfinite(f):
            raise ValueError(f"{value!r} is not a number")
        return int(f) if f == int(f) and not (isinstance(value, float) and datatype == "float") else f
    if datatype == "boolean":
        if isinstance(value, bool):
            return value
        if str(value).strip().lower() in ("true", "false", "1", "0", "yes", "no"):
            return str(value).strip().lower() in ("true", "1", "yes")
        raise ValueError(f"{value!r} is not true/false")
    if datatype == "date":
        try:
            _iso(value)
        except ValueError:
            raise ValueError(f"{value!r} is not an ISO date (YYYY-MM-DD)") from None
        return value.strip()
    if isinstance(value, bool):
        raise ValueError("expected text")
    return str(value)


def _filter_values(f: PlanFilter) -> list[Any]:
    if f.op in ("is null", "is not null"):
        if f.value is not None:
            raise ValueError(f"'{f.op}' takes no value")
        return []
    if f.op in ("in", "not in"):
        if not isinstance(f.value, list) or not f.value:
            raise ValueError(f"'{f.op}' needs a non-empty list of values")
        return list(f.value)
    if f.op == "between":
        if not isinstance(f.value, list) or len(f.value) != 2:
            raise ValueError("'between' needs [low, high]")
        return list(f.value)
    return [f.value]


def _paths(layer: Layer, sources: set[str], target: str) -> list[list[tuple[JoinEdge, str]]]:
    """All shortest join paths from any table already in the query to `target` (each step: edge, table added)."""
    adj: dict[str, list[tuple[str, JoinEdge]]] = {}
    for e in layer.edges:
        adj.setdefault(e.child, []).append((e.parent, e))
        adj.setdefault(e.parent, []).append((e.child, e))
    dist = dict.fromkeys(sources, 0)
    queue = sorted(sources)
    while queue:
        cur = queue.pop(0)
        for nb, _ in adj.get(cur, []):
            if nb not in dist:
                dist[nb] = dist[cur] + 1
                queue.append(nb)
    if target not in dist:
        return []

    def back(node: str) -> list[list[tuple[JoinEdge, str]]]:
        if dist[node] == 0:
            return [[]]
        out = []
        for nb, e in adj.get(node, []):
            if dist.get(nb) == dist[node] - 1:
                out += [[*p, (e, node)] for p in back(nb)]
        return out[:20]

    return sorted(back(target), key=lambda p: [e.id for e, _ in p])


def _join_tree(layer: Layer, required: list[str], hints: set[str], v: Verified) -> None:
    v.tables = [required[0]]
    for target in required[1:]:
        if target in v.tables:
            continue
        paths = _paths(layer, set(v.tables), target)
        if not paths:
            a, b = layer.tables[required[0]].key, layer.tables[target].key
            v.errors.append(f"no join path between {a} and {b} in the mapping")
            v.missing.append(f"relation between {a} and {b}")
            return
        if len(paths) > 1:
            hits = [sum(1 for e, _ in p if e.id in hints) for p in paths]
            best = [p for p, h in zip(paths, hits, strict=True) if h == max(hits) and h > 0]
            if len(best) != 1:
                v.join_options = [[e.id for e, _ in p] for p in paths]
                opts = "; ".join(" then ".join(f"{e.id}" + (f" ({e.relation})" if e.relation else "") for e, _ in p)
                                 for p in paths)
                v.clarification = (f"{layer.tables[target].key} can be related to the rest of the question in "
                                   f"{len(paths)} ways: {opts}. Which one do you mean?")
                return
            paths = best
        for e, added in paths[0]:
            if added not in v.tables:
                v.tables.append(added)
                v.joins.append((e, added))


def _fans_out(v: Verified, home: set[str]) -> str | None:
    """A table reached from the measure's own table by going from the 'one' side to the 'many' side."""
    seen, stack = set(home), list(home)
    while stack:
        cur = stack.pop()
        for e, _ in v.joins:
            for a, b in ((e.child, e.parent), (e.parent, e.child)):
                if a == cur and b not in seen:
                    if a == e.parent and b == e.child:
                        return b
                    seen.add(b)
                    stack.append(b)
    return None


def _check_values(layer: Layer, v: Verified, values_fn: ValuesFn | None) -> None:
    for f in v.plan.filters:
        term = layer.terms.get(f.term)
        if term is None or term.datatype != "string" or f.op not in ("=", "!=", "in", "not in"):
            continue
        if values_fn is None:
            v.warnings.append(f"filter values for {f.term} were not checked against the database")
            continue
        known = values_fn(term.table, term.column)
        if known is None:
            continue                                     # too many distinct values (or the lookup failed)
        texts = [str(x) for x in known]
        vals = list(f.value) if isinstance(f.value, list) else [f.value]
        fixed = []
        for val in vals:
            sval = str(val)
            if sval in texts:
                fixed.append(sval)
                continue
            same = [t for t in texts if t.strip().lower() == sval.strip().lower()]
            if len(same) == 1:
                fixed.append(same[0])
                v.corrections.append({"term": f.term, "given": sval, "used": same[0], "applied": True})
                v.warnings.append(f"{f.term}: '{sval}' was matched to the stored value '{same[0]}'")
                continue
            close = difflib.get_close_matches(sval.lower(), [t.lower() for t in texts], n=3, cutoff=0.6)
            sugg = [t for t in texts if t.lower() in close]
            v.corrections.append({"term": f.term, "given": sval, "suggestions": sugg, "applied": False})
            if sugg:
                v.clarification = v.clarification or (
                    f"'{sval}' is not a value of {term.name}. Did you mean {' or '.join(repr(x) for x in sugg)}?")
            else:
                v.clarification = v.clarification or (
                    f"'{sval}' is not a value of {term.name}. Known values: "
                    f"{', '.join(repr(x) for x in sorted(texts)[:12])}{' …' if len(texts) > 12 else ''}.")
            fixed.append(sval)
        f.value = fixed if isinstance(f.value, list) else fixed[0]


def verify(layer: Layer, plan: Plan, values_fn: ValuesFn | None = None) -> Verified:
    """Check a plan against the semantic layer (and filter values against the data). Nothing is executed
    unless `errors` is empty and `clarification` is None."""
    v = Verified(plan=plan.model_copy(deep=True))
    p = v.plan
    needed: list[str] = []

    def need(table: str) -> None:
        if table not in needed:
            needed.append(table)

    def attr(key: str, role: str) -> T2STerm | None:
        term = layer.terms.get(key)
        if term is None:
            what = "a measure" if key in layer.measures else "not in the semantic layer"
            v.errors.append(f"{role} '{key}' is {what}")
            if key not in layer.measures:
                v.missing.append(key)
            return None
        problem = _term_problem(layer, term)
        if problem:
            v.errors.append(problem)
            return None
        if term.kind != "attribute":
            v.errors.append(f"{role} '{key}' is an entity, not an attribute")
            return None
        need(term.table)
        return term

    for key in p.entities:
        term = layer.terms.get(key)
        if term is None or term.kind != "entity":
            v.errors.append(f"entity '{key}' is not in the semantic layer")
            v.missing.append(key)
        elif _term_problem(layer, term):
            v.errors.append(_term_problem(layer, term) or "")
        else:
            need(term.table)

    measures: list[tuple[str, ParsedMeasure]] = []
    for key in dict.fromkeys(p.measures):
        m = layer.measures.get(key)
        if m is None:
            v.errors.append(f"measure '{key}' is not in the semantic layer")
            v.missing.append(key)
            continue
        try:
            pm = parse_measure(layer, m.expression, list(m.filters or []), m.table)
        except T2SError as e:
            v.errors.append(f"measure '{key}' no longer fits the mapping: {e}")
            continue
        if m.status != "certified":
            v.uses_draft = True
            v.warnings.append(f"measure '{key}' is a draft that has not been certified; treat the result as provisional")
        for t in ([layer.table(m.table).name] if m.table else sorted(pm.tables)):
            need(t)
        for t in sorted(pm.tables):
            need(t)
        measures.append((key, pm))

    aggregated = bool(measures or p.aggregates)
    group_keys = list(dict.fromkeys([*p.group_by, *(p.columns if aggregated else [])]))
    col_keys = group_keys if aggregated else list(dict.fromkeys(p.columns))
    col_terms = [t for t in (attr(k, "group-by" if aggregated else "column") for k in col_keys) if t is not None]
    if not aggregated and p.group_by:
        v.errors.append("group_by needs at least one measure or aggregate")
    names = [t.column for t in col_terms]
    for t in col_terms:
        tk = layer.tables[t.table].alias
        v.outputs.append(Output(t.column if names.count(t.column) == 1 else f"{tk}_{t.column}", t.key, "column", term=t))

    if p.time_range is not None:
        tr = p.time_range
        term = attr(tr.term, "time range")
        if term is not None:
            if term.datatype != "date":
                v.errors.append(f"time range '{tr.term}' is not a date attribute")
            try:
                start, end = (_iso(tr.start) if tr.start else None), (_iso(tr.end) if tr.end else None)
                if start and end and start.replace(tzinfo=None) >= end.replace(tzinfo=None):
                    v.errors.append("time range: start must be before end")
            except ValueError:
                v.errors.append("time range: start and end must be ISO dates (YYYY-MM-DD)")
            if tr.grain:
                if layer.dialect == "sqlite" and tr.grain in ("week", "quarter"):
                    v.errors.append(f"grouping by {tr.grain} is not supported on SQLite")
                elif not aggregated:
                    v.errors.append("a time grain needs at least one measure or aggregate")
                else:
                    v.outputs.append(Output("time_bucket", "time_bucket", "bucket", term=term))

    for key, pm in measures:
        v.outputs.append(Output(key, key, "measure", measure=pm))
    for a in p.aggregates:
        term = attr(a.term, "aggregate")
        if term is None:
            continue
        if a.func in ("sum", "avg") and term.datatype not in ("integer", "float"):
            v.errors.append(f"cannot {a.func} '{a.term}': it is not numeric")
        alias = f"{a.func}_{term.column}"
        if any(o.alias == alias for o in v.outputs):
            alias = f"{a.func}_{layer.tables[term.table].alias}_{term.column}"
        v.outputs.append(Output(alias, alias, "aggregate", term=term, func=a.func))

    for f in p.filters:
        if f.term in layer.measures:
            pm = next((x for k, x in measures if k == f.term), None)
            if pm is None:
                v.errors.append(f"filter on measure '{f.term}': add the measure to the plan's measures")
                continue
            try:
                if f.op in ("in", "not in", "like", "is null", "is not null"):
                    raise ValueError(f"'{f.op}' cannot be used on a measure")
                f.value = [coerce(x, "float") for x in _filter_values(f)] if f.op == "between" else coerce(f.value, "float")
            except ValueError as e:
                v.errors.append(f"filter on measure '{f.term}': {e}")
                continue
            v.having.append((pm, f))
            continue
        term = attr(f.term, "filter")
        if term is None:
            continue
        try:
            vals = _filter_values(f)
            if f.op == "like":
                if term.datatype != "string" or not isinstance(f.value, str):
                    raise ValueError("'like' needs a text attribute and a text pattern")
            else:
                vals = [coerce(x, term.datatype) for x in vals]
                if f.op in ("in", "not in", "between"):
                    f.value = vals
                elif vals:
                    f.value = vals[0]
        except ValueError as e:
            v.errors.append(f"filter on '{f.term}': {e}")

    if not v.outputs and not v.errors:
        # a bare entity: list its attributes
        for key in p.entities:
            ent = layer.terms[key]
            for t in layer.terms.values():
                if t.kind == "attribute" and t.table == ent.table and not _term_problem(layer, t):
                    v.outputs.append(Output(t.column, t.key, "column", term=t))
        if len(p.entities) != 1 or not v.outputs:
            v.outputs = []
            v.errors.append("the plan selects nothing: name columns, measures or aggregates")

    refs = {o.ref for o in v.outputs} | {o.alias for o in v.outputs}
    for o in p.order_by:
        if o.ref not in refs:
            v.errors.append(f"order by '{o.ref}' is not part of the result")
    if v.errors:
        return v

    _join_tree(layer, needed, set(p.join_hints), v)
    if v.errors or v.clarification:
        return v
    for o in v.outputs:
        home, safe = None, True
        if o.kind == "measure" and o.measure is not None:
            home, safe = o.measure.tables, o.measure.fanout_safe
        elif o.kind == "aggregate" and o.term is not None:
            home, safe = {o.term.table}, o.func in ("count_distinct", "min", "max")
        if home and not safe:
            many = _fans_out(v, home)
            if many:
                v.errors.append(
                    f"'{o.ref}' would be double-counted: joining {layer.tables[many].key} repeats each "
                    f"{'/'.join(sorted(layer.tables[h].key for h in home))} row. Ask for it without "
                    f"{layer.tables[many].key} attributes, or define a measure at that level")
    if not v.errors:
        _check_values(layer, v, values_fn)
    return v


# ── deterministic compilation ───────────────────────────────────────────────

def _col(layer: Layer, term: T2STerm) -> exp.Column:
    return exp.column(term.column, table=layer.tables[term.table].alias, quoted=True)


def _table_expr(t: TableInfo) -> exp.Table:
    parts = t.name.split(".")
    return exp.Table(this=exp.to_identifier(parts[-1], quoted=True),
                     db=exp.to_identifier(parts[-2], quoted=True) if len(parts) > 1 else None,
                     catalog=exp.to_identifier(parts[-3], quoted=True) if len(parts) > 2 else None,
                     alias=exp.TableAlias(this=exp.to_identifier(t.alias, quoted=True)))


def _literal(value: Any, datatype: str, dialect: str) -> exp.Expression:
    if datatype == "date":
        lit = exp.Literal.string(str(value))
        if dialect == "sqlite":
            return lit                                # SQLite stores ISO text; CAST(.. AS DATE) would break it
        return exp.cast(lit, "date" if len(str(value)) == 10 else "timestamp")
    if datatype == "boolean":
        return exp.Boolean(this=bool(value))
    if datatype in ("integer", "float"):
        return exp.convert(value)
    return exp.Literal.string(str(value))


def _bucket(layer: Layer, term: T2STerm, grain: str, dialect: str) -> exp.Expression:
    col = _col(layer, term)
    if dialect == "sqlite":
        fmt = {"day": "%Y-%m-%d", "month": "%Y-%m-01", "year": "%Y-01-01"}[grain]
        return exp.Anonymous(this="strftime", expressions=[exp.Literal.string(fmt), col])
    return exp.TimestampTrunc(this=col, unit=exp.var(grain.upper()))


def _compare(left: exp.Expression, op: str, values: list[exp.Expression]) -> exp.Expression:
    if op == "is null":
        return left.is_(exp.null())
    if op == "is not null":
        return left.is_(exp.null()).not_()
    if op == "in":
        return left.isin(*values)
    if op == "not in":
        return left.isin(*values).not_()
    if op == "between":
        return left.between(values[0], values[1])
    if op == "like":
        return left.like(values[0])
    cls = {"=": exp.EQ, "!=": exp.NEQ, ">": exp.GT, ">=": exp.GTE, "<": exp.LT, "<=": exp.LTE}[op]
    return cls(this=left, expression=values[0])


_AGG = {"count": exp.Count, "sum": exp.Sum, "avg": exp.Avg, "min": exp.Min, "max": exp.Max}


def compile_plan(layer: Layer, v: Verified, max_rows: int, dialect: str | None = None) -> str:
    """Build the SELECT for a verified plan. Pure function of (layer, plan): the same plan always gives the same SQL."""
    d = layer.dialect if dialect is None else dialect
    p = v.plan
    aggregated = any(o.kind in ("measure", "aggregate") for o in v.outputs)
    projections, groups = [], []
    for o in v.outputs:
        if o.kind == "column" and o.term is not None:
            e: exp.Expression = _col(layer, o.term)
            groups.append(e.copy())
        elif o.kind == "bucket" and o.term is not None and p.time_range is not None:
            e = _bucket(layer, o.term, p.time_range.grain or "day", d)
            groups.append(e.copy())
        elif o.kind == "measure" and o.measure is not None:
            e = o.measure.expr.copy()
        else:
            assert o.term is not None
            col = _col(layer, o.term)
            e = exp.Count(this=exp.Distinct(expressions=[col])) if o.func == "count_distinct" else _AGG[o.func](this=col)
        projections.append(exp.alias_(e, o.alias, quoted=True))
    q = exp.select(*projections).from_(_table_expr(layer.tables[v.tables[0]]))
    for edge, added in v.joins:
        child, parent = layer.tables[edge.child], layer.tables[edge.parent]
        on = exp.and_(*[exp.column(c, table=child.alias, quoted=True).eq(exp.column(r, table=parent.alias, quoted=True))
                        for c, r in zip(edge.columns, edge.ref_columns, strict=True)])
        q = q.join(_table_expr(layer.tables[added]), on=on, join_type="inner")
    conds: list[exp.Expression] = []
    for f in p.filters:
        if f.term in layer.measures:
            continue
        term = layer.terms[f.term]
        dtype = "string" if f.op == "like" else term.datatype
        vals = [_literal(x, dtype, d) for x in _filter_values(f)]
        conds.append(_compare(_col(layer, term), f.op, vals))
    if p.time_range is not None:
        term = layer.terms[p.time_range.term]
        if p.time_range.start:
            conds.append(exp.GTE(this=_col(layer, term), expression=_literal(p.time_range.start, "date", d)))
        if p.time_range.end:
            conds.append(exp.LT(this=_col(layer, term), expression=_literal(p.time_range.end, "date", d)))
    if conds:
        q = q.where(*conds)
    if aggregated and groups:
        q = q.group_by(*groups)
    if v.having:
        q = q.having(*[_compare(pm.expr.copy(), f.op, [_literal(x, "float", d) for x in _filter_values(f)])
                       for pm, f in v.having])
    if p.distinct and not aggregated:
        q = q.distinct()
    by_ref = {o.ref: o.alias for o in v.outputs} | {o.alias: o.alias for o in v.outputs}
    for o in p.order_by:
        q = q.order_by(exp.Ordered(this=exp.to_identifier(by_ref[o.ref], quoted=True), desc=o.direction == "desc"))
    q = q.limit(p.limit if p.limit and p.limit <= max_rows else max_rows + 1)
    return q.sql(dialect=d or None)


# ── answering ────────────────────────────────────────────────────────────────

def _values_fn(layer: Layer, url: str, steps: list[dict[str, Any]]) -> ValuesFn:
    cache: dict[tuple[str, str], list[Any] | None] = {}
    cap = distinct_limit()

    def fn(table: str, column: str) -> list[Any] | None:
        if (table, column) not in cache:
            t = layer.tables[table]
            col = exp.column(column, table=t.alias, quoted=True)
            q = exp.select(col).distinct().from_(_table_expr(t)).where(col.is_(exp.null()).not_()).limit(cap + 1)
            try:
                sql = safety_gate(q.sql(dialect=layer.dialect or None), layer.dialect, layer.tables, cap + 1)
                res = run_sql(url, layer.dialect, sql, cap + 1)
                vals = [r[0] for r in res.rows]
                cache[(table, column)] = vals if len(vals) <= cap else None
                steps.append({"step": "values", "ok": True, "ms": res.ms,
                              "detail": f"{t.key}.{column}: {len(vals)}{'+' if len(vals) > cap else ''} distinct values"})
            except (SqlExecError, UnsafeSQL) as e:
                cache[(table, column)] = None
                steps.append({"step": "values", "ok": False, "ms": 0, "detail": f"{t.key}.{column}: {e}"})
        return cache[(table, column)]

    return fn


def answer(s: Session, ws: str, p: MappingProject, actor: str, *, question: str = "", plan: Plan | None = None,
           max_rows: int = 200, dry_run: bool = False, origin: str = "ask", llm: LLM | None = None) -> dict[str, Any]:
    """Plan (LLM, unless `plan` is given) -> verify -> compile -> gate -> execute. Returns the API response."""
    t_start = time.monotonic()
    steps: list[dict[str, Any]] = []
    warnings: list[str] = []
    out: dict[str, Any] = {"answerable": "no", "reason": "", "clarification": None, "missing": [], "plan": None,
                           "sql": "", "columns": [], "rows": [], "row_count": 0, "truncated": False,
                           "warnings": warnings, "corrections": [], "join_options": [], "uses_draft_measures": False,
                           "executed": False, "error": "", "steps": steps}
    if max_rows > hard_max_rows():
        max_rows = hard_max_rows()
        warnings.append(f"max_rows was reduced to the configured limit of {max_rows}")

    def step(name: str, ok: bool, detail: str, t0: float) -> None:
        steps.append({"step": name, "ok": ok, "detail": detail[:500], "ms": int((time.monotonic() - t0) * 1000)})

    def finish(answerable: str, reason: str = "", used: Plan | None = None, ms: int = 0) -> dict[str, Any]:
        out["answerable"], out["reason"] = answerable, reason
        out["missing"] = list(dict.fromkeys(out["missing"]))
        if used is not None:
            out["plan"] = used.model_dump()
        run = T2SRun(workspace_id=ws, project_id=p.id, actor=actor, origin=origin, question=question,
                     plan=out["plan"] or {}, sql=out["sql"], answerable=answerable, reason=reason[:2000],
                     executed=out["executed"], row_count=out["row_count"], truncated=out["truncated"],
                     ms=ms or int((time.monotonic() - t_start) * 1000), warnings=list(warnings), error=out["error"])
        s.add(run)
        s.flush()
        out["run_id"] = run.id
        if out["executed"] or out["error"]:
            audit(s, ws, actor, "text2sql.execute", "mapping", p.id, run_id=run.id, origin=origin,
                  question=question[:500], sql=out["sql"][:4000], row_count=out["row_count"], ms=run.ms,
                  ok=out["executed"], error=out["error"][:300])
        return out

    layer = load_layer(s, p)
    if not layer.terms:
        return finish("no", "the semantic layer of this mapping project is empty; run the bootstrap first")
    url = ""
    try:
        url = resolve_connection(p.connection)
    except StructuredError as e:
        if not dry_run:
            raise T2SError(str(e)) from e
        warnings.append(f"no database connection: {e}")
    values_fn = _values_fn(layer, url, steps) if url else None

    repair: tuple[Plan, str] | None = None
    for attempt in (0, 1):
        current = plan
        if current is None:
            t0 = time.monotonic()
            model = llm or get_llm()
            cands = retrieve(s, layer, question, model)
            step("retrieve", True, f"{len(cands.terms)} terms, {len(cands.measures)} measures, "
                 f"{len(cands.examples)} examples ({cands.method})", t0)
            t0 = time.monotonic()
            try:
                current = model.structured(PLAN_SYSTEM, _plan_prompt(layer, question, cands, repair), Plan,
                                           purpose="text2sql", workspace_id=ws, max_tokens=2000)
            except Exception as e:
                step("plan", False, str(e), t0)
                return finish("no", "no plan could be produced by the language model; post a plan to "
                                    "/text2sql/plan to use the deterministic part")
            step("repair" if repair else "plan", True, f"answerable={current.answerable}", t0)
        if current.answerable == "no":
            out["missing"] = list(current.missing)
            return finish("no", current.reason or "the semantic layer does not cover this question", current)
        if current.clarification:
            out["clarification"] = current.clarification
            return finish("no", current.reason or "the question is ambiguous", current)

        t0 = time.monotonic()
        v = verify(layer, current, values_fn)
        warnings.extend(w for w in v.warnings if w not in warnings)
        out["corrections"], out["join_options"], out["uses_draft_measures"] = v.corrections, v.join_options, v.uses_draft
        if v.errors:
            step("verify", False, "; ".join(v.errors), t0)
            out["missing"] = [*current.missing, *v.missing]
            return finish("no", "; ".join(v.errors), v.plan)
        if v.clarification:
            step("verify", False, v.clarification, t0)
            out["clarification"] = v.clarification
            return finish("no", "the plan needs a clarification before it can run", v.plan)
        step("verify", True, f"{len(v.tables)} table(s), {len(v.joins)} join(s)", t0)

        t0 = time.monotonic()
        try:
            out["sql"] = safety_gate(compile_plan(layer, v, max_rows), layer.dialect, layer.tables, max_rows + 1)
        except UnsafeSQL as e:      # pragma: no cover - compiled SQL is built from validated parts
            step("gate", False, str(e), t0)
            return finish("no", f"blocked by the safety gate: {e}", v.plan)
        step("compile", True, f"dialect {layer.dialect or 'generic'}; safety gate passed", t0)
        answerable = "partial" if current.answerable == "partial" or v.uses_draft else "yes"
        reason = current.reason or ("uses a measure that is not certified" if v.uses_draft else "")
        out["missing"] = list(current.missing)
        if dry_run:
            return finish(answerable, reason, v.plan)

        t0 = time.monotonic()
        try:
            res = run_sql(url, layer.dialect, out["sql"], max_rows)
        except SqlExecError as e:
            step("execute", False, str(e), t0)
            out["error"] = str(e)
            if attempt == 0 and plan is None:
                repair = (current, str(e))
                continue
            return finish("no", "the database rejected the query" + (" twice" if attempt else "")
                          + f": {e}", v.plan)
        step("execute", True, f"{len(res.rows)} row(s){' (truncated)' if res.truncated else ''}", t0)
        out.update(columns=res.columns, rows=res.rows, row_count=len(res.rows), truncated=res.truncated,
                   executed=True, error="")
        if attempt:
            warnings.append("the first query failed; the plan was corrected once and re-run")
        if res.truncated:
            warnings.append(f"only the first {max_rows} rows are returned")
        return finish(answerable, reason, v.plan, res.ms)
    raise AssertionError("unreachable")  # pragma: no cover


# ── evaluation ───────────────────────────────────────────────────────────────

def _norm(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, bool):
        return float(v)
    if isinstance(v, int | float | Decimal):
        return round(float(v), 6)
    return str(v)


def same_rows(a: list[list[Any]], b: list[list[Any]]) -> bool:
    """Execution match: the same multiset of rows, ignoring row order and column order."""
    def key(rows: list[list[Any]]) -> list[tuple]:
        return sorted((tuple(sorted((_norm(x) for x in r), key=repr)) for r in rows), key=repr)

    return key(a) == key(b)


def evaluate(s: Session, ws: str, p: MappingProject, items: list[dict[str, Any]], actor: str, *,
             max_rows: int = 1000, llm: LLM | None = None) -> dict[str, Any]:
    """Score answers by executing them. An item has `question` and `expected_sql` or `expected_rows`; with
    neither, the right behaviour is to decline. Silent errors (answered but wrong) are the number to watch."""
    layer = load_layer(s, p)
    max_rows = min(max_rows, hard_max_rows())
    url = ""
    try:
        url = resolve_connection(p.connection)
    except StructuredError as e:
        raise T2SError(str(e)) from e
    results = []
    n = {"correct": 0, "wrong": 0, "declined": 0, "declined_correctly": 0, "invalid": 0}
    for it in items:
        row: dict[str, Any] = {"question": it["question"], "status": "", "detail": "", "sql": "", "run_id": None}
        expected: list[list[Any]] | None = it.get("expected_rows")
        if expected is None and it.get("expected_sql"):
            try:
                gated = safety_gate(it["expected_sql"], layer.dialect, layer.tables, max_rows)
                expected = run_sql(url, layer.dialect, gated, max_rows).rows
            except (UnsafeSQL, SqlExecError) as e:
                row.update(status="invalid", detail=f"expected_sql could not be run: {e}")
                n["invalid"] += 1
                results.append(row)
                continue
        res = answer(s, ws, p, actor, question=it["question"], max_rows=max_rows, origin="eval", llm=llm)
        row.update(sql=res["sql"], run_id=res.get("run_id"), answerable=res["answerable"])
        if not res["executed"]:
            row["detail"] = res["clarification"] or res["reason"]
            if expected is None:
                row["status"] = "declined_correctly"
                n["declined_correctly"] += 1
            else:
                row["status"] = "declined"
                n["declined"] += 1
        elif expected is not None and same_rows(res["rows"], expected):
            row["status"] = "correct"
            n["correct"] += 1
        else:
            row["status"] = "wrong"
            row["detail"] = ("answered a question that should have been declined" if expected is None else
                             f"rows differ: got {res['row_count']}, expected {len(expected)}")
            n["wrong"] += 1
        results.append(row)
    total = len(items) - n["invalid"]
    answered = n["correct"] + n["wrong"]
    return {"total": len(items), "scored": total, "invalid": n["invalid"], "answered": answered,
            "correct": n["correct"], "silent_errors": n["wrong"], "declined": n["declined"],
            "declined_correctly": n["declined_correctly"],
            "accuracy": round((n["correct"] + n["declined_correctly"]) / total, 4) if total else 0.0,
            "coverage": round(answered / total, 4) if total else 0.0,
            "silent_error_rate": round(n["wrong"] / total, 4) if total else 0.0,
            "precision": round(n["correct"] / answered, 4) if answered else 0.0,
            "items": results}


# ── serialisation ────────────────────────────────────────────────────────────

def term_out(t: T2STerm) -> dict[str, Any]:
    return {"id": t.id, "project_id": t.project_id, "key": t.key, "kind": t.kind, "name": t.name,
            "synonyms": t.synonyms or [], "description": t.description, "class_name": t.class_name,
            "property": t.property, "table": t.table, "column": t.column, "datatype": t.datatype, "source": t.source,
            "created_by": t.created_by, "updated_at": t.updated_at}


def measure_out(m: T2SMeasure) -> dict[str, Any]:
    return {"id": m.id, "project_id": m.project_id, "key": m.key, "name": m.name, "synonyms": m.synonyms or [],
            "description": m.description, "expression": m.expression, "table": m.table, "grain": m.grain,
            "filters": m.filters or [], "status": m.status, "certified_by": m.certified_by,
            "certified_at": m.certified_at, "source": m.source, "created_by": m.created_by, "updated_at": m.updated_at}


def run_out(r: T2SRun, *, full: bool = False) -> dict[str, Any]:
    d = {"id": r.id, "project_id": r.project_id, "actor": r.actor, "origin": r.origin, "question": r.question,
         "sql": r.sql, "answerable": r.answerable, "reason": r.reason, "executed": r.executed,
         "row_count": r.row_count, "truncated": r.truncated, "ms": r.ms, "error": r.error, "feedback": r.feedback,
         "feedback_by": r.feedback_by, "feedback_note": r.feedback_note, "created_at": r.created_at}
    if full:
        d |= {"plan": r.plan, "warnings": r.warnings or []}
    return d
