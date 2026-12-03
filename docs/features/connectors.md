# Connectors and the push API

Connectors bring documents from other systems into a workspace on a schedule; the push API lets other systems send
observations themselves. Everything ends up as ordinary documents: it goes through the same ingest path as an
upload (`pipeline.documents.ingest_bytes`: parsing, PII redaction, chunking, de-duplication, optional extraction),
so any file format uploads understand works here too, and facts still reach the graph only through review.

| Kind | Reads | Change marker used to skip downloads |
|---|---|---|
| `web` | listed pages and/or a sitemap, optional same-host crawl, robots.txt respected | none (text is compared) |
| `rss` | RSS 2.0 / RSS 1.0 / Atom entries, follows `rel="next"` pages | none (text is compared) |
| `github` | repository files matching globs; optionally issues with comments | blob sha / issue `updated_at` |
| `jira` | issues found by JQL: summary + description + comments | issue `updated` |
| `notion` | database rows and pages, blocks rendered as Markdown | `last_edited_time` |
| `webdav` | files of a folder and its sub-folders (PROPFIND depth 1, walked) | ETag, else last-modified + size |
| `s3` | objects under a bucket prefix (ListObjectsV2, SigV4 without boto3) | ETag |
| `push` | observations sent to the push API (created automatically, one per `source`) | content hash |

## How a sync works

1. The connector lists every item the source has now.
2. Per item: same change marker as last time → **unchanged** (not downloaded). Otherwise the content is downloaded
   and its SHA-256 compared: same → **unchanged**; different → **changed** (ingested as a new document); never seen
   → **new**.
3. Items that were seen before but are missing from a *complete* listing become **gone**. Nothing is marked gone
   when the listing failed or was cut short by the item limit (`truncated`).
4. An item that cannot be downloaded or parsed counts as **failed**, is reported in `errors`, and is tried again on
   the next run. The run continues.
5. The connector's `last_status` becomes `ok`, `partial` (some items failed, or the listing was truncated) or
   `failed` (the listing itself failed; `last_error` says why and what to try). An audit event `connector.run`
   records the counts, the documents of gone items and the old → new document ids of changed items.

Runs are jobs of kind `connector_sync` (see `GET /api/workspaces/{ws}/jobs/{job_id}`); the job result is the stats
object below. A failed listing fails the job without retries (the schedule will try again).

**Documents of changed and gone items are kept.** OntologyBuilder has no document delete or supersede operation, and
facts already approved cite those documents, so the module only marks the item (`status: "gone"`) and reports the
document ids in the audit event. A changed item points at its newest document; the older one stays in the list.

## Secrets

`config` never contains secrets. Fields flagged `secret_env` hold the **name** of an environment variable; the
value is read on the API / worker at run time. Names must start with `GB_CONN_` (setting
`GB_CONNECTORS_ENV_PREFIX`), so a connector can never be pointed at the application's own secrets, and a pasted
token is rejected with HTTP 422. Addresses may not contain `user:password@`.

## Settings (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `GB_CONNECTORS_ALLOW_PRIVATE` | `false` | Allow private / loopback / link-local targets (on-prem Jira, MinIO, WebDAV). Also needed where the server has no DNS of its own and reaches the internet only through a forward proxy. |
| `GB_CONNECTORS_MAX_BYTES` | `20971520` | Largest response body (20 MB). Larger items fail with a clear message. |
| `GB_CONNECTORS_MAX_ITEMS` | `2000` | Upper bound for any connector's `limit`. |
| `GB_CONNECTORS_TIMEOUT_S` | `30` | HTTP timeout per request. |
| `GB_CONNECTORS_USER_AGENT` | `OntologyBuilderBot/1.0` | User agent sent, and matched against robots.txt. |
| `GB_CONNECTORS_ENV_PREFIX` | `GB_CONN_` | Required prefix of secret variable names. |
| `GB_MAX_UPLOAD_MB` (existing) | `25` | Ingest size limit, as for uploads. |

## Safety limits

* Only `http://` and `https://`. Unless `GB_CONNECTORS_ALLOW_PRIVATE=true`, hosts that are or resolve to private,
  loopback, link-local (cloud metadata), carrier-NAT, multicast or reserved addresses are refused, on the first
  request and on every redirect hop (at most 5). Credentials are not forwarded to another host on redirect.
* Requests retry on 429 / 408 / 5xx / network errors (4 attempts, exponential backoff, `Retry-After` honoured).
* XML (feeds, sitemaps, WebDAV, S3) containing `DOCTYPE` or `ENTITY` is refused.
* Web: robots.txt `Disallow` for the user agent is respected (401/403/5xx on robots.txt = stay out; 404 = allowed),
  `Crawl-delay` is honoured up to 5 s, `rel="nofollow"` links and `<meta name="robots" content="nofollow">` pages
  are not followed, crawling stays on the hosts of the listed addresses, depth ≤ 5.
* Per run: `limit` items (default 500, capped by `GB_CONNECTORS_MAX_ITEMS`); sitemaps: 20 files; feeds: 20 pages
  each; WebDAV: 2000 folders; Notion block nesting: 6 levels. Push: 500 observations per request.

## API

Roles: **editor** may list, read, test and run connectors and push observations; **admin** creates, updates and
deletes them and may call the tick endpoint. Errors are `{"detail": "plain-language message"}`.

| Method | Path | Role | Purpose |
|---|---|---|---|
| GET | `/api/connectors/kinds` | editor | Config form schema of every kind |
| GET | `/api/workspaces/{ws}/connectors` | editor | List connectors (including push sources) |
| POST | `/api/workspaces/{ws}/connectors` | admin | Create → 201 |
| GET | `/api/workspaces/{ws}/connectors/{id}` | editor | One connector |
| PUT | `/api/workspaces/{ws}/connectors/{id}` | admin | Partial update |
| DELETE | `/api/workspaces/{ws}/connectors/{id}` | admin | Delete connector + its item bookkeeping (documents stay) |
| POST | `/api/workspaces/{ws}/connectors/{id}/test` | editor | List up to 3 items, ingest nothing |
| POST | `/api/workspaces/{ws}/connectors/{id}/run` | editor | Queue a sync → 202 |
| GET | `/api/workspaces/{ws}/connectors/{id}/items` | editor | Items seen by the connector |
| POST | `/api/workspaces/{ws}/observations` | editor | Push API |
| POST | `/api/connectors/tick` | admin | Queue every connector whose schedule is due |

### Kinds: `GET /api/connectors/kinds`

```json
[{"kind": "github", "label": "GitHub repository", "description": "Files of a repository ...",
  "fields": [
    {"name": "repo", "label": "Repository", "type": "string", "required": true, "secret_env": false,
     "help": "owner/name, for example octocat/hello-world.", "default": null},
    {"name": "issue_state", "label": "Issue state", "type": "choice", "required": false, "secret_env": false,
     "help": "", "default": "all", "choices": ["open", "closed", "all"]},
    {"name": "token_env", "label": "Token variable", "type": "string", "required": false, "secret_env": true,
     "help": "Environment variable holding a GitHub token. ...", "default": null}
  ]}]
```

Field `type` is one of `string`, `text` (multi-line), `url`, `number` (whole, ≥ 0), `boolean`, `list` (array of
strings; a string split on commas / new lines is accepted too) and `choice` (then `choices` is present). For
`secret_env: true` render a plain text input for a variable *name*, never a password box. Every kind ends with the
two common fields `limit` (number, default 500) and `extract` (boolean, default true: queue fact extraction for
every new or changed document, exactly like an upload; false stores the text with document status `ingested`).
`push` is not listed: push sources cannot be created by hand.

### Connector object

```json
{"id": "5f0c...", "workspace_id": "plant", "kind": "github", "name": "Platform docs",
 "config": {"repo": "acme/platform", "paths": ["**/*.md"], "include_issues": false, "issue_state": "all",
            "token_env": "GB_CONN_GITHUB", "api_url": "https://api.github.com", "limit": 500, "extract": true},
 "schedule_minutes": 60, "enabled": true,
 "last_run_at": "2026-11-28T09:00:03.120000Z", "last_status": "ok", "last_error": "",
 "last_stats": {"listed": 42, "new": 1, "changed": 2, "unchanged": 39, "gone": 0, "failed": 0, "duplicates": 0,
                "truncated": false, "errors": [], "error": "", "hint": "", "seconds": 3.4},
 "created_by": "asha", "created_at": "2026-11-20T08:00:00Z",
 "running_job_id": null, "items": 42}
```

`last_status`: `""` (never ran) | `ok` | `partial` | `failed`. `running_job_id` is the queued or running sync job,
if any. `items` (count of active items) is present on list and get, not on create / update responses.
`last_stats.errors` holds up to 20 `"<item id>: <reason>"` strings; `duplicates` counts items whose content already
existed as a document in the workspace (they are linked, not stored twice). For push sources `last_stats` is
`{"created", "updated", "unchanged", "failed"}` of the last request.

### Create: `POST /api/workspaces/{ws}/connectors`

```json
{"kind": "github", "name": "Platform docs", "schedule_minutes": 60, "enabled": true,
 "config": {"repo": "acme/platform", "token_env": "GB_CONN_GITHUB"}}
```

→ `201` with the connector object (config normalized, defaults filled in). `schedule_minutes`: 0 = manual only,
maximum 44640 (31 days). `422` for an unknown kind, unknown or missing settings, wrong types, a secret field that is
not an allowed variable name, e.g.
`{"detail": "'Token variable' must be the NAME of an environment variable starting with GB_CONN_ (for example GB_CONN_TOKEN), never the secret itself. Set the variable on the API and worker containers, then enter its name here."}`

### Update: `PUT /api/workspaces/{ws}/connectors/{id}`

Any subset of `{"name", "config", "schedule_minutes", "enabled"}`; `config` replaces the whole config and is
validated again. `kind` cannot change. Push sources accept only `enabled`. → `200` connector object.

### Delete: `DELETE /api/workspaces/{ws}/connectors/{id}`

→ `200 {"deleted": "<id>", "items": 42}`; `409` while a sync is queued or running.

### Test: `POST /api/workspaces/{ws}/connectors/{id}/test`

Always `200` for real connectors; `ok` tells the outcome:

```json
{"ok": true, "error": "", "hint": "",
 "items": [{"external_id": "file:README.md", "title": "README.md", "filename": "README.md",
            "url": "https://github.com/acme/platform/blob/main/README.md", "updated_at": null, "bytes": 1834}]}
```
```json
{"ok": false, "items": [], "error": "GitHub (acme/platform) rejected the credentials (HTTP 401)",
 "hint": "Check that the token / password environment variable is set and has not expired."}
```

An item that lists but cannot be downloaded carries `"error"` instead of `"bytes"`. `ok: true` with no items sets
`hint` ("nothing matched ..."). `422` for push sources.

### Run: `POST /api/workspaces/{ws}/connectors/{id}/run`

→ `202 {"job_id": "9a1b...", "reused": false, "status": "queued"}`. If a sync of this connector is already queued
or running, that job is returned with `"reused": true` and nothing new is queued. `409` when the connector is
disabled, `422` for push sources. Poll `GET /api/workspaces/{ws}/jobs/{job_id}`; `result` is the stats object, or
`error` holds message and hint when the listing failed.

### Items: `GET /api/workspaces/{ws}/connectors/{id}/items?status=all|active|gone&limit=100&offset=0`

`limit` 1 to 1000. Newest sync first.

```json
{"total": 42, "items": [{"external_id": "file:docs/guide.md", "title": "docs/guide.md",
  "url": "https://github.com/acme/platform/blob/main/docs/guide.md", "status": "active",
  "document_id": "c41d...", "content_sha": "9f2b...", "updated_at": null, "synced_at": "2026-11-28T09:00:03Z"}]}
```

`updated_at` is the source's own modification time when it reports one.

### Push API: `POST /api/workspaces/{ws}/observations[?extract=true]`

For monitoring, robotics and other applications. One observation:

```json
{"source": "line-monitor", "external_id": "press-7/2026-11-28T10:00", "title": "Press 7 vibration",
 "text": "Vibration on press 7 exceeded the limit for 4 minutes.", "url": "https://monitor.example/e/1",
 "observed_at": "2026-11-28T10:00:00Z", "metadata": {"line": "L2", "severity": 3}}
```

or a batch `{"items": [ ...up to 500... ]}`. Only `source` (1 to 200 characters) and `text` are required.
`external_id` defaults to a hash of the content; `observed_at` is ISO 8601; `metadata` is a flat-ish JSON object
written into the document header. → `200`:

```json
{"created": 1, "updated": 0, "unchanged": 0, "failed": 0,
 "results": [{"source": "line-monitor", "external_id": "press-7/2026-11-28T10:00", "status": "created",
              "document_id": "c41d..."}]}
```

* Each observation is upserted by `(source, external_id)`: first time `created`; same title, text, url and
  metadata again `unchanged` (no new document, whatever `observed_at` says, so re-sending is safe); different
  content `updated` (a new document; the previous one is kept, see above).
* `failed` results carry `"error"` (for example empty text); the other observations of the batch are still stored.
* `422` when the body is malformed (`"observation 2: source: String should have at least 1 character"`); `413`
  for more than 500 observations. In both cases nothing is stored.
* `extract=false` stores the text without queuing fact extraction.
* Every `source` appears in the connector list as a connector of kind `push` (name = source), with its items.
  Disabling it does not block pushes.

### Tick: `POST /api/connectors/tick`

→ `200 {"enqueued": 2}`. Queues a `connector_sync` job (created by `system:connectors`) for every enabled
connector with `schedule_minutes > 0` whose last run is at least that long ago (or that never ran) and that has no
queued / running sync. This is what `connectors.service.enqueue_due(session)` does; until the worker calls it
every minute (see below), call this endpoint from cron.

## Configuration of each kind

### `web`: Web pages

Fetch a list of pages and/or a sitemap; optionally follow links on the same site.

| Field | Label | Type | Required | Default | Help |
|---|---|---|---|---|---|
| `urls` | Page addresses | list |  |  | One address per line. At least one address or a sitemap. |
| `sitemap_url` | Sitemap address | url |  |  | A sitemap.xml (or sitemap index); every page in it is fetched. |
| `depth` | Link depth | number |  | `0` | 0 = only the listed pages; 1 = also pages they link to on the same site; and so on (max 5). |

### `rss`: RSS / Atom feed

Read the entries of one or more feeds (title, text, link).

| Field | Label | Type | Required | Default | Help |
|---|---|---|---|---|---|
| `urls` | Feed addresses | list | yes |  | One feed address per line. |

### `github`: GitHub repository

Files of a repository that match path patterns (default: all Markdown), and optionally its issues.

| Field | Label | Type | Required | Default | Help |
|---|---|---|---|---|---|
| `repo` | Repository | string | yes |  | owner/name, for example octocat/hello-world. |
| `branch` | Branch | string |  |  | Leave empty for the repository's default branch. |
| `paths` | Path patterns | list |  | `['**/*.md']` | Globs, one per line: **/*.md, docs/**, README.md. * stays in one folder, ** crosses folders. |
| `include_issues` | Include issues | boolean |  | `False` | Each issue (title, text, comments) becomes one document. Pull requests are skipped. |
| `issue_state` | Issue state | choice: open / closed / all |  | `all` |  |
| `token_env` | Token variable | string (secret env) |  |  | Environment variable holding a GitHub token. Needed for private repositories; raises rate limits. |
| `api_url` | API address | url |  | `https://api.github.com` | Only change for GitHub Enterprise Server: https://HOST/api/v3. |

### `jira`: Jira

Issues matching a JQL query (summary, description and comments as one document each).

| Field | Label | Type | Required | Default | Help |
|---|---|---|---|---|---|
| `base_url` | Jira address | url | yes |  | For example https://yourcompany.atlassian.net |
| `jql` | JQL query | text | yes |  | For example: project = OPS AND updated >= -90d ORDER BY updated DESC |
| `email_env` | Account e-mail variable | string (secret env) |  |  | Jira Cloud: variable holding the account's e-mail address. Leave empty to send the token as a Bearer token (Jira Data Center personal access tokens). |
| `token_env` | API token variable | string (secret env) | yes |  | Variable holding the API token (Cloud) or personal access token (Data Center). |
| `api` | Search API | choice: cloud / server |  | `cloud` | cloud = /rest/api/3/search/jql (page tokens). server = /rest/api/2/search (Jira Server / Data Center). |
| `include_comments` | Include comments | boolean |  | `True` |  |

### `notion`: Notion

Pages of Notion databases, or individual pages, converted to Markdown.

| Field | Label | Type | Required | Default | Help |
|---|---|---|---|---|---|
| `database_ids` | Database ids | list |  |  | Ids or addresses of databases; every row (page) is ingested. |
| `page_ids` | Page ids | list |  |  | Ids or addresses of individual pages. |
| `token_env` | Integration token variable | string (secret env) | yes |  | Variable holding the internal integration secret. Share each page / database with the integration. |

### `webdav`: WebDAV folder

Every file in a WebDAV folder and its sub-folders (Nextcloud, ownCloud and others).

| Field | Label | Type | Required | Default | Help |
|---|---|---|---|---|---|
| `url` | Folder address | url | yes |  | For Nextcloud: https://HOST/remote.php/dav/files/USER/Folder/ |
| `include` | File patterns | list |  |  | Globs relative to the folder, e.g. **/*.pdf. Empty = every file. |
| `max_depth` | Folder depth | number |  | `10` | How many levels of sub-folders to walk. |
| `user_env` | User name variable | string (secret env) |  |  | Variable holding the user name. |
| `password_env` | Password variable | string (secret env) |  |  | Variable holding the password or app password. |

### `s3`: S3 bucket

Objects under a prefix of an S3-compatible bucket (AWS S3, MinIO, Ceph, R2).

| Field | Label | Type | Required | Default | Help |
|---|---|---|---|---|---|
| `bucket` | Bucket | string | yes |  |  |
| `prefix` | Prefix | string |  |  | Only objects whose key starts with this, e.g. manuals/2025/. |
| `include` | Key patterns | list |  |  | Globs relative to the prefix, e.g. **/*.pdf. Empty = every object. |
| `region` | Region | string |  | `us-east-1` |  |
| `endpoint_url` | Endpoint address | url |  |  | Leave empty for AWS. For MinIO and others: https://minio.example.com (path-style addressing is used). |
| `access_key_env` | Access key variable | string (secret env) | yes |  |  |
| `secret_key_env` | Secret key variable | string (secret env) | yes |  |  |
| `session_token_env` | Session token variable | string (secret env) |  |  | Only for temporary credentials. |

## Notes per kind

* **web**: HTML is converted to text with the upload parser and stored as `<title>.md` with the address on top, so
  markup noise does not cause re-ingestion. Other content types (PDF, text, CSV ...) are ingested as files. A page
  answering 404 / 410 becomes gone; other errors count as failed. The item id is the final address after redirects.
* **rss**: only what the feed carries is ingested (the longest of content / description / summary); linked pages
  are not fetched. An entry that drops out of the feed becomes gone (its document stays).
* **github**: needs one tree request per run (plus one for the default branch when `branch` is empty); file
  contents are downloaded only for new or changed blobs. Very large repositories whose recursive tree is truncated
  are walked folder by folder. Rate limit exhaustion (403 / 429) is reported with the reset time.
* **jira**: `api: cloud` uses `GET /rest/api/3/search/jql` with page tokens (the endpoint that replaced the removed
  `/rest/api/3/search` on Jira Cloud); `api: server` uses `GET /rest/api/2/search` with `startAt` for Server / Data
  Center. Basic auth when `email_env` is set, otherwise Bearer. Rich text (ADF) is flattened to text; comments
  beyond those embedded in the search result are fetched per issue.
* **notion**: API version `2022-06-28`. Pages must be shared with the integration (a 404 says so). Child pages are
  mentioned, not followed: list them as separate page ids. `last_edited_time` has minute precision, so an edit made
  in the same minute as the previous sync is picked up one edit later.
* **webdav**: hrefs outside the configured folder or on another host are ignored.
* **s3**: virtual-hosted addressing for AWS (`https://{bucket}.s3.{region}.amazonaws.com`), path-style when
  `endpoint_url` is set. Zero-byte objects and folder markers are skipped.

## Wiring still needed

`graphbuilder/jobs.py`, `_worker_tick`: call `connectors.service.enqueue_due` once a minute (next to
`requeue_stale`), guarded so that a failure never stops the worker:

```python
if time.monotonic() - last_sweep > 60:
    requeue_stale()
    try:
        from .connectors.service import enqueue_due
        with session_scope() as s:
            enqueue_due(s)
    except Exception:
        log.exception("connector scheduling failed")
    last_sweep = time.monotonic()
```

## Known gaps

* No document removal: see "Documents of changed and gone items are kept".
* The SSRF check resolves the host name before the request; it does not pin the resolved address for the connection
  (a DNS-rebinding window remains). Run workers with egress restrictions where that matters.
* The connectors are tested against mocked HTTP only (pagination, credentials, 401 / 403 / 404 / 429, incremental
  runs); the S3 signer is additionally checked against the two GET examples published by AWS.
* Not covered: OAuth flows (tokens only), GitHub pull requests / wikis / discussions, Jira attachments, Notion
  child pages and files, WebDAV / S3 change notifications, conditional web requests (ETag).
