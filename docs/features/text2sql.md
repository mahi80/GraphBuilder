# Text-to-SQL over mapped databases (ontology-guided)

Ask a business question about a database that has a **mapping project** (Structured data → ontology). The language
model never writes SQL: it writes a **plan** that references a reviewed **semantic layer**; OntologyBuilder verifies the
plan, compiles it to SQL itself, checks the SQL in a safety gate and runs it read-only. If the layer does not cover
the question the answer is `answerable: "no"` with what is missing. It does not guess.

```
question → retrieve terms/measures/examples → LLM plan → verify (layer + data) → compile (sqlglot)
         → safety gate → execute read-only → rows + plan + SQL + steps      (one repair round on a SQL error)
```

Code: `backend/graphbuilder/structured/text2sql.py` (logic), `text2sql_api.py` (routes), `text2sql_models.py`
(tables, plan schema). Connections and mappings are the existing ones (`GB_SOURCES`, `MappingProject`).

## Semantic layer

| Object | Table | What it is |
|---|---|---|
| Term | `t2s_terms` | Business name + synonyms + description for an **entity** (class → table, key `customers`) or an **attribute** (property → column, key `customers.segment`). One term per table / column. |
| Measure | `t2s_measures` | A named SQL aggregate, e.g. `SUM(loans.principal)`, with optional filters, grain, and status `draft` or `certified` (`certified_by`, `certified_at`). Key = slug of the name (`total_principal`). |
| Join path | derived, not stored | From foreign keys in the snapshot and included relations of the mapping. Id: `accounts.customer_id->customers`. |
| Run | `t2s_runs` | Every question / posted plan: plan, SQL, outcome, timing, feedback. |

Only tables with `include: true` and columns that are included in the mapping (plus key and join columns) exist in
the layer. Columns excluded as PII never become terms and cannot be used in measures.

Measure rules (checked on create, edit, certify and again at query time): one SQL expression; must aggregate; columns
written `table.column` on mapped tables; no sub-queries, window functions or denied functions. `COUNT(*)` needs
`table`. Filters are SQL predicates folded into the aggregate (`SUM(CASE WHEN filter THEN x END)`), so differently
filtered measures can share a query. Changing expression / filters / table returns a certified measure to `draft`.

## API

All routes are under `/api/workspaces/{ws}/text2sql`. Errors: `404` unknown project / object, `422` invalid body or
definition (`detail` is a plain sentence), `400` no usable database connection, `403` role too low.

| Method & path | Role | Purpose |
|---|---|---|
| `POST /bootstrap` | editor | Create missing terms from mapping + column comments; draft `<class>_count` measures. Body `{project_id, llm=false}`. Existing terms keep their edits. |
| `GET /semantic?project_id=` | viewer | `{project_id, dialect, tables[], terms[], measures[], joins[]}` |
| `POST /terms` | editor | `{project_id, kind="attribute"|"entity", name, synonyms[], description, table, column}` → 201 term |
| `PUT /terms/{id}` | editor | `{name?, synonyms?, description?}` |
| `DELETE /terms/{id}` | editor | 204 |
| `POST /measures` | editor | `{project_id, name, expression, filters[], table="", grain="", description="", synonyms[]}` → 201, always `draft` |
| `PUT /measures/{id}` | editor | any of `name, synonyms, description, expression, filters, table, grain` (key never changes) |
| `POST /measures/{id}/certify` | reviewer | body optional `{certified: true}`; `false` withdraws the certificate |
| `DELETE /measures/{id}` | editor | 204 |
| `POST /ask` | viewer | `{project_id, question, max_rows=200, dry_run=false}` → answer (below) |
| `POST /plan` | viewer | `{project_id, plan, question="", max_rows=200, dry_run=false}` → answer; no language model involved |
| `GET /runs?project_id=&feedback=up|down&limit=50` | viewer | history, newest first |
| `GET /runs/{id}` | viewer | one run with `plan` and `warnings` |
| `POST /runs/{id}/feedback` | viewer | `{rating: "up"|"down"|"", note=""}` → run + `example: bool` |
| `POST /eval` | admin | `{project_id, items[{question, expected_sql? | expected_rows?}], max_rows=1000}` → scores |

Bootstrap response: `{terms_created, terms_total, measures_drafted, stale_terms[], llm}` where `llm` is `null` or
`{error, synonyms_added, measures_drafted, rejected[{name, reason}]}`. LLM proposals are stored as drafts
(`source: "llm"`); nothing is certified automatically. `stale_terms` are terms whose table/column left the mapping.

Term: `{id, project_id, key, kind, name, synonyms, description, class_name, property, table, column, datatype,
source, created_by, updated_at}`.
Measure: `{id, project_id, key, name, synonyms, description, expression, table, grain, filters, status, certified_by,
certified_at, source, created_by, updated_at}`.
Join: `{id, from_table, columns, to_table, ref_columns, relation}`.

### Plan

A plan references **keys** of the semantic layer only.

```json
{
  "answerable": "yes",                      // "partial" | "no" (with reason, missing)
  "reason": "", "missing": [], "clarification": null,
  "entities": ["customers"],                // tables the question is about (adds joins; a lone entity lists its attributes)
  "columns": ["customers.full_name"],       // attributes to return (row listing)
  "measures": ["total_principal"],
  "aggregates": [{"func": "sum", "term": "payments.amount"}],   // count | count_distinct | sum | avg | min | max
  "filters": [{"term": "loans.status", "op": "in", "value": ["active", "defaulted"]}],
  "group_by": ["customers.segment"],
  "time_range": {"term": "accounts.opened_on", "start": "2024-01-01", "end": "2025-01-01", "grain": "month"},
  "order_by": [{"ref": "total_principal", "direction": "desc"}],
  "limit": 10, "distinct": false,
  "join_hints": ["transfers.to_account_id->accounts"]
}
```

Filter `op`: `= != > >= < <= in | not in | like | between | is null | is not null`. A filter whose `term` is a
measure key becomes `HAVING`. `time_range`: start inclusive, end exclusive, ISO dates; `grain`
(`day|week|month|quarter|year`) adds a `time_bucket` column. `order_by.ref`: a term key, measure key, aggregate alias
(`sum_amount`) or `time_bucket`. Output column names: the column name (prefixed with the table when two collide),
the measure key, `<func>_<column>`.

### Answer (`/ask`, `/plan`)

```json
{
  "answerable": "yes", "reason": "", "clarification": null, "missing": [],
  "plan": {"measures": ["total_principal"], "group_by": ["customers.segment"], "...": "..."},
  "sql": "SELECT \"customers\".\"segment\" AS \"segment\", SUM(\"loans\".\"principal\") AS \"total_principal\" FROM \"loans\" AS \"loans\" INNER JOIN ... GROUP BY \"customers\".\"segment\" LIMIT 201",
  "columns": ["segment", "total_principal"], "rows": [["retail", 53000.0], ["sme", 900.0]],
  "row_count": 2, "truncated": false,
  "warnings": [], "corrections": [], "join_options": [], "uses_draft_measures": false,
  "executed": true, "error": "", "run_id": "…",
  "steps": [{"step": "retrieve", "ok": true, "detail": "34 terms, 6 measures, 0 examples (lexical)", "ms": 3},
            {"step": "plan", "ok": true, "detail": "answerable=yes", "ms": 812},
            {"step": "verify", "ok": true, "detail": "3 table(s), 2 join(s)", "ms": 4},
            {"step": "compile", "ok": true, "detail": "dialect postgres; safety gate passed", "ms": 2},
            {"step": "execute", "ok": true, "detail": "2 row(s)", "ms": 18}]
}
```

Always HTTP 200 once the project and connection are found; read `answerable`:

| Situation | Result |
|---|---|
| Layer does not cover the question (model says so, or the plan names a key that does not exist, or no join path) | `no`, `reason`, `missing[]`, no SQL run |
| Ambiguous (model asks; two foreign keys to the same table; a filter value that is not in the data) | `no` + `clarification` (question for the user); `join_options` / `corrections[].suggestions` carry the choices |
| Uses a draft measure, or the model answered only part | `partial`, `uses_draft_measures`, warning |
| A sum/count/avg would be multiplied by a one-to-many join | `no` ("would be double-counted") |
| Database rejects the SQL | `/ask`: the plan is corrected once with the error and re-run; fails again → `no` + `error`. `/plan`: `no` + `error` |
| No language model / model fails | `no`, reason points to `/plan` |
| More rows than `max_rows` | first `max_rows` rows, `truncated: true` |

Verification of filter values: for text columns with at most `GB_T2S_DISTINCT_LIMIT` distinct values the value must
exist. A difference in case / spacing only is corrected (`corrections[].applied: true`, warning). Anything else is
not corrected: the user is asked, with close matches as suggestions.

`dry_run: true` plans, verifies, compiles and gates but does not run the query (`executed: false`).

### Safety gate and execution

Applied to every statement that reaches the database (compiled plans, value look-ups, `expected_sql` in eval):

- parsed with sqlglot in the source's dialect; exactly one statement; the root must be `SELECT` (no DML/DDL, `UNION`
  roots, `SELECT INTO`, `FOR UPDATE`, `COPY`, `PRAGMA`, …);
- every table must be an included table of the mapping (CTE names allowed); table functions refused;
- functions: denylist (`pg_sleep`, `load_file`, `dblink`, `copy`, `xp_*`, `pg_*`, `utl_*`, `dbms_*`, `read_*`, …),
  schema-qualified calls refused, and functions sqlglot does not know are refused unless allow-listed;
- `LIMIT` is added or lowered to `max_rows + 1`; the SQL that runs is re-generated from the parsed tree;
- session: read-only transaction + statement timeout on PostgreSQL/Redshift and MySQL; `PRAGMA query_only` + timer on
  SQLite; statement timeout on Snowflake/Databricks. Other engines (SQL Server, Oracle, BigQuery): no session guard —
  use a read-only database user. Always rolled back.

Dialect comes from the connection URL: postgres, mysql, tsql, oracle, sqlite, snowflake, databricks, bigquery,
redshift, duckdb, trino, presto, clickhouse (else generic SQL).

### Audit, history, feedback

Each statement sent to the database writes an audit event `text2sql.execute` (actor, question, SQL, row_count, ms,
ok, error, run_id). Layer changes are audited (`text2sql.term.*`, `text2sql.measure.*`, `text2sql.bootstrap`,
`text2sql.feedback`, `text2sql.eval`). A run that was executed and rated `up` becomes a few-shot example (question +
plan) shown to the planner for similar questions; evaluation runs never do.

### Evaluation

```json
POST /eval
{"project_id": "…", "items": [
  {"question": "principal by segment", "expected_sql": "select c.segment, sum(l.principal) from …"},
  {"question": "ibans with balances", "expected_rows": [["DE1", 1200.5]]},
  {"question": "what is the weather"}            // no expectation = should be declined
]}
```

Response: `{total, scored, invalid, answered, correct, silent_errors, declined, declined_correctly, accuracy,
coverage, silent_error_rate, precision, items[{question, status, detail, sql, run_id, answerable}]}`.
`status`: `correct | wrong | declined | declined_correctly | invalid` (`invalid` = `expected_sql` refused by the gate
or failed; excluded from `scored`). Match = same multiset of rows, ignoring row order and column order; numbers
compared to 6 decimals. `accuracy` = (correct + declined_correctly) / scored; `coverage` = answered / scored;
`silent_errors` = answered but wrong.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `GB_T2S_MAX_ROWS` | 5000 | Upper bound for `max_rows` |
| `GB_T2S_TIMEOUT_S` | 30 | Statement timeout |
| `GB_T2S_DISTINCT_LIMIT` | 200 | Columns with more distinct values are not value-checked |
| `GB_T2S_CANDIDATES` | 40 | Terms shown to the planner (all, when the layer is smaller) |
| `GB_T2S_ALLOWED_FUNCTIONS` | – | Extra function names the gate accepts, comma-separated |

LLM purpose name for model routing: `text2sql`. Embeddings are used for retrieval when the provider has them.

## Limits

- Joins are inner joins along foreign keys; no self-joins, no outer joins, no sub-queries or set operations in plans.
- One term per column; a table joined twice (e.g. sender and receiver account) cannot appear in both roles in one plan.
- Week / quarter buckets are not available on SQLite.
- Any viewer can query every included column of the mapping: exclude sensitive columns in the mapping.
- Reviewers certify; an editor may certify their own measure (no four-eyes rule).
- Evaluation runs inline (one model call per item, 500 items max), not as a background job.
- Only SQLite is exercised end to end in tests; other dialects are covered by compile / parse tests.
