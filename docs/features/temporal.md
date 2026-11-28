# Temporal: bitemporal facts and the decision ledger

Module `graphbuilder.temporal` (`models.py`, `service.py`, `api.py`). The relational database (PostgreSQL / SQLite)
is the system of record for time; the Gremlin graph keeps only the current state.

## What it does

Every approved fact (entity or relation) has **versions** on two independent timelines:

| Timeline | Columns | Meaning |
|---|---|---|
| Valid time | `valid_from` .. `valid_to` | When the fact held in the world. `valid_to: null` = still holds. Interval is `[from, to)`. |
| System time | `recorded_at` .. `retired_at` | When the system believed it. `retired_at: null` = current belief. |

Versions are never overwritten or deleted. Changes are:

| Event | Trigger | Effect |
|---|---|---|
| asserted / derived | First approval of an element (`derived` when the candidate payload has `"derived": true`) | New version. |
| corrected | The same `element_id` approved again with new content, or `POST /temporal/correct` | Old version gets `retired_at` + `superseded_by_id`; new version gets `supersedes_id`. Old `retired_at` = new `recorded_at`. |
| retracted | `POST /temporal/retract` | Old version retired; a marker version with `reason: "retracted"` (`recorded_at` = `retired_at`) closes the chain; the element is removed from the graph through the GraphStore; its approved candidates become `rejected` (so a graph rebuild does not bring it back); the entity index row is deleted. Retracting an entity also retracts the relations attached to it. |

**Valid time of a new version**: a date stated at the top level of the candidate payload (not inside `properties`, where approval rejects properties the ontology does not define) under `valid_from`,
`effective_date`, `effective_from`, `as_of`, `start_date` (any case / `_` / `-` / camelCase); else `document_date`,
`doc_date`, `published_at`, `publication_date` in the payload; else the recording time. `valid_to` likewise from
`valid_to`, `valid_until`, `effective_to`, `end_date`, `expiry_date`, `expiration_date`. Accepted formats: ISO date or
datetime, `YYYY`, `YYYY-MM`. Unparseable values are ignored.

**Re-approval merge**: like the graph stores, a repeated approval keeps the first name and class, adds properties
(new values win) and aliases. If nothing changes, no version is written (the ledger still records the approval).

**Product / version tags**: from `product` / `version` in the payload or its properties; else from the imported RAG
chunk (`external_chunks`) when that chunk belongs to exactly one product / one version; else empty.

**Hooks** (in `pipeline/review.py`): `approve` and `approve_batch` → `record_approvals`; `reject` → `record_reject`
(ledger only: a rejected pending candidate never was a fact); `rebuild_graph` → `record_rebuild` (re-applies manual
corrections after the replay). All run in the caller's transaction.

## API

All routes are under `/api/workspaces/{ws}`. Times in requests: ISO date or datetime (`2025-03-01`,
`2025-03-01T12:00:00Z`); dates mean midnight UTC. Times in responses: ISO 8601 UTC (`2025-03-01T00:00:00+00:00`).
Errors are `{"detail": "plain message"}`; unknown workspace → 404; bad date → 422.

| Method | Path | Role | Purpose |
|---|---|---|---|
| GET | `/temporal/as-of` | viewer | Facts valid at `valid_at` as known at `known_at` |
| GET | `/temporal/history/{element_id}` | viewer | All versions of one fact, oldest first |
| GET | `/temporal/changes` | viewer | Added / corrected / retracted in a period |
| GET | `/temporal/neighborhood` | viewer | Nodes and edges around entities as of a date (from versions, not the live graph) |
| POST | `/temporal/correct` | reviewer | Correct payload and / or valid period |
| POST | `/temporal/retract` | reviewer | Retract a fact |
| POST | `/temporal/backfill` | admin | First versions for facts approved before this module |
| GET | `/ledger` | viewer | Decision ledger, newest first |
| GET | `/ledger/verify` | admin | Recompute the hash chain |

There are no update or delete routes for versions or ledger rows.

### Version object

```json
{
  "id": "5d0c…", "element_id": "n_3fa2…", "kind": "entity",
  "class_name": "FinancialInstitution", "name": "Acme Bank",
  "payload": {"class_name": "FinancialInstitution", "name": "Acme Bank", "aliases": ["Acme"],
              "properties": {"headquarters": "Mumbai"}},
  "valid_from": "2020-01-01T00:00:00+00:00", "valid_to": null,
  "recorded_at": "2024-06-01T09:30:00+00:00", "retired_at": null,
  "supersedes_id": null, "superseded_by_id": null,
  "reason": "asserted", "manual": false, "actor": "priya@example.com",
  "candidate_id": "9a1b…", "product": "", "version": "", "note": "", "current": true
}
```

- `kind`: `entity` | `relation`. For relations `class_name` is the relation name, `name` is
  `"<source name> <relation> <target name>"`, and `payload` is
  `{"relation", "source": {"id","name","class_name"}, "target": {…}, "view", "properties"}`.
- `reason`: `asserted` | `corrected` | `retracted` | `derived`. `manual`: the payload includes a correction made by a
  person. `current`: `retired_at` is null.

### GET `/temporal/as-of`

Query: `valid_at` (default now), `known_at` (default now), `class_name` (entity class or relation name), `q`
(case-insensitive substring of `name`), `kind` (`entity`|`relation`), `product`, `version`, `limit` (1–1000,
default 100), `offset` (default 0).

`GET /api/workspaces/loans/temporal/as-of?valid_at=2022-01-01&known_at=2024-07-01&class_name=FinancialInstitution`

```json
{"valid_at": "2022-01-01T00:00:00+00:00", "known_at": "2024-07-01T00:00:00+00:00", "total": 1,
 "facts": [ { …version object… } ]}
```

A fact is returned when `recorded_at <= known_at < retired_at` and `valid_from <= valid_at < valid_to` (null ends are
open). A fact valid in 2020 but learned in June 2024 is not returned for `known_at=2024-01-01`. Sorted by `name`.

### GET `/temporal/history/{element_id}`

```json
{"element_id": "n_3fa2…", "versions": [ {…"reason": "asserted", "superseded_by_id": "B"…},
                                         {…"id": "B", "supersedes_id": "A", "reason": "corrected"…} ]}
```

404 when the element has no versions. An element approved again after a retraction starts a new chain in the same
list.

### GET `/temporal/changes`

Query: `since` (required), `until` (default now; the period is `[since, until)`), `by` (`recorded` default | `valid`),
`limit` (1–1000, default 200, per list).

| `by` | added | corrected | retracted |
|---|---|---|---|
| `recorded` (what the system learned in the period) | first versions recorded | `corrected` versions recorded | retraction markers recorded |
| `valid` (what changed in the world, per current belief) | believed versions whose `valid_from` is in the period | same, with `reason: corrected` | believed versions whose `valid_to` is in the period (stopped holding) |

`GET /api/workspaces/loans/temporal/changes?since=2024-07-01&until=2024-08-01`

```json
{"since": "2024-07-01T00:00:00+00:00", "until": "2024-08-01T00:00:00+00:00", "by": "recorded", "limit": 200,
 "counts": {"added": 0, "corrected": 1, "retracted": 0},
 "added": [], "retracted": [],
 "corrected": [ { …version object…,
                  "previous": {"id": "A", "payload": {…}, "valid_from": "…", "valid_to": null},
                  "changed": ["properties.headquarters", "valid_from"] } ],
 "truncated": false}
```

`previous` / `changed` are present on corrected and retracted items that supersede a version. `truncated` is true
when any count exceeds its list. For "what changed between two releases", use the two release dates as `since` /
`until`. 422 when `since` is missing or `until <= since`.

### GET `/temporal/neighborhood`

Query: `ids` (required, comma-separated entity ids), `valid_at`, `known_at` (default now), `depth` (0–3, default 1),
`limit` (max nodes, 1–2000, default 300).

```json
{"valid_at": "…", "known_at": "…", "result_ids": ["n_3fa2…"], "truncated": false,
 "nodes": [{"id": "n_3fa2…", "class_name": "FinancialInstitution", "name": "Acme Bank", "properties": {…},
            "aliases": [], "version_id": "…", "valid_from": "…", "valid_to": null, "recorded_at": "…",
            "reason": "asserted"}],
 "edges": [{"id": "e_77c1…", "source": "n_3fa2…", "target": "n_90ab…", "relation": "regulatedBy", "view": "entity",
            "properties": {}, "version_id": "…", "valid_from": "…", "valid_to": "…", "recorded_at": "…",
            "reason": "asserted"}]}
```

`result_ids` are the requested ids that existed on that date. An edge is returned only when both ends existed then.

### POST `/temporal/correct`

```json
{"element_id": "n_3fa2…",
 "payload": {"name": "Acme Bank Ltd", "aliases": ["Acme"], "properties": {"headquarters": "Pune", "oldKey": null}},
 "valid_from": "2019-06-01", "valid_to": "2029-01-01", "reason_note": "per annual report"}
```

- `payload` is a patch. Entities: `name`, `class_name`, `aliases` (replaces the list), `properties` (merged; a `null`
  value removes the key). Relations: `properties` only (to change the type or an endpoint, retract and approve the
  right one). Entity payloads are validated against the active ontology.
- `valid_from` / `valid_to`: omitted = keep; `"valid_to": null` (explicit) = open-ended.
- Response 200: the new version object. The element id does not change when an entity is renamed.
- Errors: 404 no current version; 409 nothing changed; 409 entity has too many relations to rename in place; 422
  unknown patch key, invalid payload, bad date, `valid_to <= valid_from`.
- Entities are updated in the graph and the entity index; relation corrections change only the version.

### POST `/temporal/retract`

Request `{"element_id": "n_3fa2…", "reason_note": "wrong bank"}`. Response 200:

```json
{"retracted": ["n_3fa2…", "e_77c1…"], "versions": [ {…"reason": "retracted"…}, … ]}
```

404 when there is no current version (unknown id or already retracted).

### POST `/temporal/backfill`

Query `background` (default false). Response 200 `{"scanned": 1200, "created": 1180, "skipped": 20}`, or with
`background=true` `{"job_id": "…"}` (job kind `temporal_backfill`; the same object is the job result). Versions are
dated at the candidate's review time with the original reviewer as actor. Idempotent: elements that already have any
version are skipped. Writes one ledger row (`config_change`, subject `temporal/backfill`), not one per fact.

### GET `/ledger`

Query: `subject_id`, `action`, `actor`, `since`, `before_seq` (paging), `limit` (1–1000, default 100).

```json
{"total": 3, "next_before_seq": null,
 "entries": [{"seq": 3, "workspace_id": "loans", "at": "2024-07-10T08:00:00.123456+00:00", "actor": "priya@example.com",
              "action": "correct", "subject_type": "entity", "subject_id": "n_3fa2…",
              "before": {"version_id": "A", "payload": {…}, "valid_from": "…", "valid_to": null},
              "after": {"version_id": "B", "payload": {…}, "valid_from": "…", "valid_to": null},
              "note": "per annual report", "prev_hash": "ab12…", "hash": "cd34…"}]}
```

Newest first. For the next page pass `before_seq=<next_before_seq>`. `total` ignores `before_seq`. 422 for an unknown
`action`.

### GET `/ledger/verify`

```json
{"ok": true, "checked": 600, "head_seq": 600, "head_hash": "cd34…", "first_broken": null}
```

When broken: `"ok": false, "first_broken": {"seq": 3, "problem": "content does not match its hash (the row was
changed)"}`; `checked` / `head_*` describe the intact prefix.

## Decision ledger for other modules

```python
from graphbuilder.temporal import service as temporal

temporal.ledger_append(s, ws, actor, action, subject_type, subject_id, before=None, after=None, note="") -> LedgerEntry
```

- `action`: `approve` | `reject` | `correct` | `retract` | `merge` | `unmerge` | `derive` | `ontology_change` |
  `config_change`. Anything else raises `ValueError`.
- `before` / `after`: small JSON-serialisable dicts or `None`. Runs in the caller's session and transaction.
- `ledger_append_many(s, ws, [ {actor, action, subject_type, subject_id, before?, after?, note?}, … ])` for batches
  (one head lookup).
- Chain: one per workspace, `seq` 1, 2, 3 …; `hash = sha256(prev_hash + canonical JSON of {seq, workspace_id, at,
  actor, action, subject_type, subject_id, before, after, note})` (sorted keys, compact separators, `at` in UTC with
  microseconds); the first row has `prev_hash = ""`.
- Rows cannot be updated or deleted through SQLAlchemy (`before_update` / `before_delete` listeners and a guard on
  bulk statements raise `LedgerImmutableError`).

Also available: `temporal.edge_periods(s, ws, element_ids) -> {id: [(valid_from, valid_to)]}` (current belief),
`current_versions`, `as_of`, `history`, `changes`, `neighborhood_as_of`, `correct`, `retract`, `backfill`.

## Tables

- `temporal_fact_versions`: `id`, `workspace_id`, `element_id`, `kind`, `class_name`, `name`, `source_id`,
  `target_id`, `payload`, `valid_from`, `valid_to`, `recorded_at`, `retired_at`, `supersedes_id`, `superseded_by_id`,
  `reason`, `manual`, `actor`, `candidate_id`, `product`, `version`, `note`. Indexes on `(workspace_id, element_id)`,
  each of the four times, `source_id`, `target_id`, `class_name` (all with `workspace_id`), and `candidate_id`.
- `temporal_ledger`: primary key `(workspace_id, seq)`; `at`, `actor`, `action`, `subject_type`, `subject_id`,
  `before`, `after`, `note`, `prev_hash`, `hash`.

## Settings

None.

## Limits

- The graph holds what is believed now, whatever its valid period: a fact whose `valid_to` has passed stays in the
  live graph. Use the as-of routes for date-correct views.
- Rejecting an approved candidate through the review routes still answers 409; retract approved facts with
  `/temporal/retract`.
- Documents carry no publication date, so the "document date" fallback only applies when the candidate payload has
  one of the document-date keys.
- Renaming an entity, changing its class or removing a property re-creates the node in the graph and re-attaches its
  relations (stores keep the first name on upsert). This is not atomic in the graph store and is refused above
  50,000 neighbours. A rebuild restores the graph from the database.
- A correction does not re-embed the entity unless an LLM is configured (best effort).
- Bulk approvals cost a fixed number of temporal statements per batch (lookups per 500 facts, batched inserts), plus
  one ledger row per fact.
- Verification detects changed, removed or inserted rows. It cannot detect removal of the newest rows; keep
  `head_seq` / `head_hash` from `/ledger/verify` somewhere outside the database to cover that. Someone with direct
  database access can still run raw SQL; verification is what reveals it.
- On PostgreSQL, appends to one workspace's ledger are serialised with a transaction-level advisory lock.
- Backfill keeps the ids of the elements it creates in memory during one run.
