# Admin console API (Connections & runs)

Everything a non-developer needs to connect indexes, configure the graph build, run and schedule syncs, evaluate,
and hook up Azure Data Factory, without editing files. All routes need the `admin` role unless noted; every change
is written to the audit log. Secrets are never returned or accepted here: they live in Key Vault (or env).

## Setup checklist

`GET /api/admin/setup`
```json
{"steps": [{"id": "connections", "title": "Connect your search indexes", "status": "done|todo|warn|error",
            "detail": "2 indexes configured", "tab": "connections"}],
 "done": 3, "total": 9}
```
Step ids, in order: `config`, `connections` (test passes for every index), `preflight`, `profile`, `mapping`,
`sync` (every index synced at least once), `graph` (nodes > 0), `judge` (Cohere configured), `eval`,
`schedule`, `sso`. `tab` = the console tab that fixes it.

## Index catalog (stored in the database, versioned)

| Method | Path | Body | Returns |
|---|---|---|---|
| GET | `/api/admin/rag/config` | | `{"source": "db\|file\|none", "version": 3, "updated_at", "updated_by", "config": {SourcesFile}}` |
| PUT | `/api/admin/rag/config` | `{"config": {SourcesFile}, "note": ""}` | `{"version": 4}`; 422 `{"detail": "..."}` if invalid |
| GET | `/api/admin/rag/config/versions` | | `[{"version", "created_at", "created_by", "note", "indexes"}]` newest first |
| POST | `/api/admin/rag/config/restore` | `{"version": 2}` | `{"version": 5}` (a new version with the old content) |
| GET | `/api/admin/rag/config/yaml` | | `text/yaml` download of the active catalog |
| POST | `/api/admin/rag/config/yaml` | `{"yaml": "...", "note": ""}` | `{"version": 6}` |
| PUT | `/api/admin/rag/indexes/{name}` | one index entry (`SourceDef`: `index`, `name`, `product`, `version`, `workspace`, `endpoint`, `filter`, `vector_field`, `semantic_config`, `enabled`) | `{"version": 7}` add or replace |
| DELETE | `/api/admin/rag/indexes/{name}` | | `{"version": 8}` |

`SourcesFile` (JSON) top-level keys: `endpoint`, `api_key_env`, `fields` (`id`, `text`, `parent`, `url`, `title`,
`breadcrumb` (list), `product`, `version`), `order_by`, `metadata` (`entities` [{`field`, `class`, `scope`}], `topic`
{`id`, `name`, `type`}, `relations` [{`from`, `relation`, `to`}], `content` {`when`, ...} or null, `skip_if`,
`review`), `seed_tiers` (list of lists), `aliases` ({product: [names]}), `query_filter`, `indexes` (list of
`SourceDef`).

## Connection test and mapping

`POST /api/admin/rag/test-connection` `{"index": "techdocs-alm-2612", "endpoint": ""}` (endpoint defaults to the
catalog's)
```json
{"ok": true, "auth": "managed identity|api key", "count": 482113,
 "fields": [{"name": "chunk_id", "type": "Edm.String", "key": false, "retrievable": true, "filterable": true,
             "sortable": false, "facetable": false, "searchable": true, "dimensions": null}],
 "vector_fields": ["embedding"], "semantic_configs": ["default"], "warnings": ["chunk_id is not sortable: ..."],
 "error": "", "hint": ""}
```
On failure `ok: false` with `error` and a plain-language `hint` (e.g. "give the app identity Search Index Data
Reader on the search service"). `fields` may be empty when the identity can't read the index definition; `count`
still comes from a query.

`POST /api/admin/rag/mapping-preview` `{"source": "techdocs-alm-2612", "sample": 200, "config": {optional
unsaved SourcesFile}}`
```json
{"sampled": 200, "fill": {"title": 1.0, "application": 0.0},
 "entities": [{"class": "Chapter", "name": "Sign Documents", "count": 12}],
 "relations": [{"source": "Regulatory compliance", "relation": "inChapter", "target": "Sign Documents", "count": 1}],
 "content": [{"class": "Standard", "name": "21 CFR Part 11", "count": 9}],
 "xrefs": [{"text": "Document workflow configuration", "count": 3}], "warnings": ["application is empty ..."]}
```

## Checks, runs, history

Existing routes reused by the console: `GET /api/rag/sources`, `GET /api/rag/preflight?source=`,
`GET /api/rag/profile?workspace=&source=&sample=`, `POST /api/rag/sync` (`{"source"}` or `{"workspace"}`; returns
`jobs` with `reused`), `GET /api/rag/jobs/summary?ids=`, `POST /api/rag/retrieve`.

| Method | Path | Returns |
|---|---|---|
| GET | `/api/admin/jobs?kind=rag_sync&status=&limit=50` | `[{"id", "kind", "status", "progress", "workspace", "source", "attempts", "error", "created_at", "updated_at", "stats": {"seen", "new_chunks", "changed", "gone", "metadata_entities", "metadata_relations", "content_entities", "xrefs_resolved"}}]` newest first |
| POST | `/api/admin/jobs/{id}/retry` | failed job → queued again: `{"id", "status": "queued"}`; 409 if not failed |
| POST | `/api/admin/jobs/{id}/cancel` | queued job → failed ("cancelled by <user>"); 409 if running/finished |

## Evaluate

`POST /api/admin/rag/eval` `{"items": [{"question", "product", "version", "relevant": ["index:chunk_id"]}], "k": 8,
"compare": true}` (max 200 questions; JSONL upload is parsed in the browser)
```json
{"questions": 40, "k": 8, "runs": [{"mode": "index only", "recall": 0.61, "mrr": 0.52, "ndcg": 0.55,
  "parent_recall": 0.7, "parent_mrr": 0.6}], "best": "fused + cohere"}
```

## Schedule and integrations

`GET /api/admin/integrations`
```json
{"public_url": "https://web.<env>.azurecontainerapps.io", "api_base": "https://.../api",
 "sync": {"nightly_cron": "30 20 * * *", "nightly_job": "gb-sync-nightly", "manual_job": "gb-sync-manual",
          "how_to_change": "Terraform variable sync_cron, then ./deploy/azure.sh"},
 "adf": {"pipeline_download": "/api/admin/integrations/adf-pipeline", "app_id_uri": "api://...",
         "steps": ["..."]},
 "blob": {"enabled": true, "container": "graphbuilder-exports"},
 "retrieval_api": {"url": ".../api/rag/retrieve", "example": {"query": "...", "product": "...", "version": "...",
                   "top_k": 8, "filters": {}}}}
```
`GET /api/admin/integrations/adf-pipeline?workspace=` → the Data Factory pipeline JSON with `graphbuilderUrl`,
`workspace` and the token audience filled in (download, then Import in Data Factory Studio).

## Runtime settings (read only)

`GET /api/admin/settings`
```json
{"groups": [{"name": "Retries and timeouts", "items": [{"key": "cosmos_timeout_s", "label": "Cosmos call timeout",
             "value": "120 s", "how_to_change": "Terraform extra_env GB_..."}]}],
 "secrets": [{"name": "Cohere key", "set": true, "where": "Key Vault"}]}
```

## Generated questions, regression set and gate

| Method | Path | Body / params | Returns |
|---|---|---|---|
| POST | `/api/admin/rag/eval/generate` | `{"source", "n": 30, "unanswerable": 6, "offtopic": true, "save_as_set": false}` | `{"items": [EvalItem + "origin", "source_title"], "answerable", "unanswerable", "chunks_sampled", "dropped", "note"}` |
| GET | `/api/admin/rag/eval/set` | | `{"items", "count", "k", "gate": "off\|warn\|block", "sample", "tolerance", "max_lost"}` |
| PUT | `/api/admin/rag/eval/set` | `{"items", "k"}` | `{"count"}` |
| POST | `/api/admin/rag/config/check` | `{"config": SourcesFile}` | gate result (below), nothing saved |

`EvalItem` = `{"question", "product", "version", "relevant": ["index:chunk_id"], "expect": "answerable|unanswerable"}`
(`relevant` may be empty for unanswerable questions). `POST /api/admin/rag/eval` also takes `save_as_set` and returns
per run `silent_error`, `abstain_accuracy`, `answered`, `false_abstain`.

Every catalog-changing route (`PUT /rag/config`, `PUT|DELETE /rag/indexes/{name}`, `POST /rag/config/restore`,
`POST /rag/config/yaml`) accepts `?force=true` and returns `{"version", "gate"}`:
```json
{"pass": false, "reasons": ["2 question(s) no longer find their chunk"], "questions": 50,
 "before": {"parent_recall": 0.82, "parent_mrr": 0.61, "silent_error": 0.04, "answered": 0.9},
 "after": {"parent_recall": 0.78, "parent_mrr": 0.58, "silent_error": 0.06, "answered": 0.9},
 "lost": [{"question": "...", "rank_before": 2}], "gained": [], "newly_silent": []}
```
`pass: null` with `skipped` or `error` means the check didn't run (no saved set, first version, or an index
unreachable) and never blocks. With `GB_CHANGE_GATE=block` a failing change returns **409**
`{"detail": {"message", "gate"}}` unless `force=true`; forced saves are audited (`admin.gate_failed`).
