# Entity resolution (`resolution`)

Finds entities that are the same real-world thing under different names, merges them, and lets every merge be
undone. Three stages, cheapest first:

| Stage | `stage` value | How pairs are found | Result |
|---|---|---|---|
| 1 | `name` | Same name after normalising: case, punctuation, word order (`CFR 21 Part 11` = `21 CFR Part 11`), roman numerals and leading zeros (`Annex II` = `Annex 2`), corporate / unit suffixes (`Acme Holdings` = `ACME`, `Risk Dept.` = `Risk Department`), spacing (`Team Center` = `Teamcenter`); or the name of one is an alias of the other (aliases from the node, the entity index, and node properties `alias`, `aliases`, `aka`, `synonyms`, `abbreviation`, `acronym`, `short_name`) | score 1.0, merged automatically |
| 2 | `embedding` | Cosine similarity of embeddings (name + aliases + class + properties, the same text the entity index embeds; stored embeddings are reused, missing ones are computed with `llm.embed` and saved in the index) | `>= GB_RESOLUTION_AUTO` merged automatically, `>= GB_RESOLUTION_REVIEW` doubtful |
| 3 | `model` | Each doubtful pair goes to the LLM with both names, classes, properties and up to 3 evidence snippets each; it answers `{same, confidence, reason}` | sure "same": model-approved proposal for a person (merged automatically only with `GB_RESOLUTION_MODEL_AUTOMERGE=true`); sure "different": recorded, never proposed again; unsure: stays in the queue |

Rules that always hold:

- Pairs are never formed across workspaces, and only between entities of the same class or of a class and its
  ancestor (`is_a`). Manual merges follow the same class rule.
- Stage 2 is not quadratic: entities are compared only inside blocks (class root + shared word, 4-letter prefix, or
  acronym). A block larger than `GB_RESOLUTION_MAX_BLOCK` is sorted by name and each entity is compared with its 10
  neighbours only.
- Names whose number-bearing words differ (`Part 11` / `Part 12`, `v2` / `v3`) are never merged automatically on
  embedding similarity; they go to the model or a person.
- Two entities that only share an alias are not paired by stage 1.
- Without an embedding model stage 2 and 3 are skipped (the job result carries a note); stage 1 still works. If the
  model call fails, the doubtful pairs stay in the human queue.

## What a merge does

1. Survivor: the entity with more mentions, then the longer name, then the smaller id. The caller may name it.
2. Survivor node: the merged name and aliases become aliases; properties are united (survivor wins; differing
   values are listed in `conflicts`); provenance is united.
3. Every edge of the merged node is written again under its new id (edge ids derive from the endpoint ids) with its
   view, confidence and provenance. If the survivor already has that edge, there is one edge with the union of the
   provenance and the higher confidence. An edge between the two entities is dropped (it would point at itself); a
   self-loop of the merged node becomes a self-loop of the survivor.
4. Database, one transaction: the merged entity's index row is removed and the survivor's aliases / search text
   updated; `element_mentions` of the entity and of every re-keyed edge move to the new ids; `candidates` move too
   (entity candidates, approved relation candidates, and pending relation candidates that name the merged entity),
   so pending approvals and "rebuild graph" land on the survivor. Open proposals about the merged entity now concern
   the survivor.
5. The merged node is deleted. A snapshot of all of the above is stored in `resolution_merges`.

Graph first, database second. If a graph write fails the touched nodes and edges are put back and the database is
not changed (HTTP 502, "nothing was changed"). If saving fails after the graph write, the graph is put back too.

## Undo

Undo restores the node, its edges, the index row, mentions and candidates from the snapshot. If nothing else
changed in between, the graph and the tables are exactly as before the merge.

- Any order is allowed. Later merges that touch the same entities are taken back first and applied again after the
  undo (their ids are returned in `reapplied`). At most 25 such merges; beyond that the answer is 409 and names the
  merge to undo first.
- One case is refused: the survivor was itself merged into another entity later. Answer 409:
  `'A' was itself merged into 'D' later; undo that merge first (merge <id>)`.
- Facts added to the survivor after the merge (new properties, aliases, evidence, relations) stay on the survivor;
  `notes` in the answer says what was kept or could not be restored (for example a relation whose other entity was
  deleted).
- An undone pair gets status `different`, so scans do not merge it again. A person can still merge it by hand.

If the `temporal` module is installed, every merge and undo is written to its decision ledger
(`merge` / `unmerge`, subject `entity` = survivor id).

## API

All routes are under `/api/workspaces/{ws}/resolution`. Roles: viewer < reviewer < editor < admin.

| Method and path | Role | Purpose |
|---|---|---|
| `POST /scan` | editor | Queue a scan job (`resolution_scan`) |
| `GET /pairs` | viewer | List pairs with both entities, evidence, score, reason |
| `POST /pairs/{id}/merge` | reviewer | Merge a proposed pair |
| `POST /pairs/{id}/reject` | reviewer | Mark a pair as different (never proposed again) |
| `POST /merge` | reviewer | Merge two entities by hand |
| `GET /merges` | viewer | Merge history |
| `GET /merges/{id}` | viewer | One merge with its full snapshot |
| `POST /merges/{id}/undo` | reviewer | Undo a merge |
| `GET /summary` | viewer | Counts for the dashboard |

Errors are `{"detail": "<plain message>"}` with 400 (bad request), 403 (role), 404 (workspace / pair / merge /
entity not found), 409 (not allowed in the current state), 422 (bad parameter), 502 (graph store failed).

### `POST /scan`

Body (all optional):

```json
{"stages": [1, 2, 3], "class_name": "Organization", "limit": 5000, "auto_merge": true}
```

`stages`: any of 1, 2, 3 (stage 3 needs stage 2 in the same scan). `class_name`: only this class and its
subclasses (404 if not in the ontology). `limit`: most entities to look at (capped by
`GB_RESOLUTION_SCAN_LIMIT`). `auto_merge: false`: propose only, merge nothing.

Response: `{"job_id": "5f0c..."}`. Poll `GET /api/workspaces/{ws}/jobs/{job_id}`; when `status` is `done`,
`result` is:

```json
{"entities": 152, "stages": [1, 2, 3], "found": {"name": 2, "embedding": 4}, "proposed": 3, "auto_merged": 3,
 "model_same": 1, "different": 1, "already_decided": 0, "embedded": 12, "comparisons": 431, "blocks": 240,
 "model_calls": 2, "notes": ["stage 2 skipped: no embedding model configured (set GB_EMBEDDING_MODEL)"]}
```

`proposed` is the number of pairs now waiting for a person. `embedded`, `comparisons`, `blocks`,
`oversized_blocks`, `model_calls` appear only when the stage ran.

### `GET /pairs?status=&stage=&class_name=&limit=`

`status`: `proposed` (default), `merged`, `different`, `rejected`, `all`. `stage`: `1`/`name`, `2`/`embedding`,
`3`/`model`, `manual`. `class_name`: pairs where either entity is of that class or a subclass. `limit`: 1 to 500,
default 50. Sorted by score, highest first.

```json
{"pairs": [{
  "id": "9a1c...",
  "a": {"id": "n_12ab...", "name": "Deutsche Bundesbank", "class_name": "Organization", "mentions": 2, "exists": true,
        "evidence": ["…Deutsche Bundesbank appears in sentence 0 of the document."]},
  "b": {"id": "n_98fe...", "name": "Bundesbank Germany", "class_name": "Organization", "mentions": 2, "exists": true,
        "evidence": ["…"]},
  "stage": "model", "stage_number": 3, "score": 0.9, "status": "proposed",
  "reason": "model: same bank (embedding similarity 0.900)",
  "model_verdict": "same", "model_confidence": 0.93, "model_approved": true,
  "merge_id": null, "decided_by": "", "decided_at": null, "created_at": "2026-11-28T10:00:00+00:00"
}]}
```

`exists` is false for an entity that is no longer in the index (already merged away). `model_verdict`: `""`,
`same`, `different`, `unsure`. Pair statuses: `proposed` (waiting), `merged`, `different` (decided by a person, the
model, or an undo; final), `rejected` (closed by the system because one side was merged elsewhere and an equal
proposal already exists; a later scan may reopen it).

### `POST /pairs/{id}/merge`

Body optional: `{"survivor_id": "n_12ab..."}` (must be one of the two). 409 if the pair is already merged or
closed. Response: a merge (see below).

### `POST /pairs/{id}/reject`

Body optional: `{"reason": "a museum is not the bank"}`. Response: the pair (same shape as in the list, without
evidence) with `"status": "different"`. 409 if the pair is merged (undo the merge instead).

### `POST /merge`

```json
{"a_id": "n_12ab...", "b_id": "n_98fe...", "survivor_id": null}
```

Response (also returned by `POST /pairs/{id}/merge`, and the items of `GET /merges`):

```json
{"id": "c41d...", "seq": 7, "survivor_id": "n_12ab...", "survivor_name": "HDFC Bank Limited",
 "merged_id": "n_98fe...", "merged_name": "HDFC Bk", "pair_id": "9a1c...", "stage": "manual", "status": "active",
 "actor": "asha", "at": "2026-11-28T10:05:00+00:00", "undone_by": "", "undone_at": null,
 "edges_moved": 4, "edges_dropped": 1, "aliases_added": ["HDFC Bk", "HDFC"],
 "conflicts": {"hq": {"survivor": "Mumbai", "merged": "Bombay"}}, "mentions_moved": 4}
```

400: same entity twice, or `survivor_id` is not one of the two. 404: an entity is not in this workspace's graph.
409: classes are not related, or an entity has 100,000 or more relations.

### `GET /merges?status=&entity_id=&limit=`

`status`: `active` or `undone`. `entity_id`: merges where the entity is the survivor or the merged one. Newest
first. Response: `{"merges": [ ...merge... ]}`. `GET /merges/{id}` adds `"snapshot"`: `survivor_before`,
`survivor_after`, `merged_node`, `edges` (`old`, `kind` created | changed | dropped, `new_id`, `before`, `after`),
`properties_added`, `conflicts`, `aliases_added`, `sources_added`, and `db` (`index_merged`,
`index_survivor_before/after`, `mentions`, `candidates`, `pairs`).

### `POST /merges/{id}/undo`

No body. Response:

```json
{"merge_id": "c41d...", "status": "undone", "survivor_id": "n_12ab...", "restored_id": "n_98fe...",
 "reapplied": [], "notes": []}
```

409: already undone; the survivor was merged away later (the message names the merge to undo first); the survivor is
no longer in the graph; more than 25 later merges depend on this one. 502: the graph store failed, nothing changed.

### `GET /summary`

```json
{"pairs": {"proposed": 3, "merged": 5, "rejected": 0, "different": 2},
 "proposed_by_stage": {"name": 0, "embedding": 2, "model": 1, "manual": 0},
 "merges": {"active": 4, "undone": 1}, "model_approved_waiting": 1,
 "last_scan": {"job_id": "5f0c...", "status": "done", "at": "2026-11-28T10:00:00+00:00", "result": {}},
 "settings": {"auto": 0.97, "review": 0.85, "model_automerge": false, "model_confidence": 0.8}}
```

`last_scan` is `null` before the first scan.

## Settings (environment)

| Variable | Default | Meaning |
|---|---|---|
| `GB_RESOLUTION_AUTO` | `0.97` | Embedding similarity that merges without a person |
| `GB_RESOLUTION_REVIEW` | `0.85` | Lowest similarity kept as a doubtful pair |
| `GB_RESOLUTION_MODEL_AUTOMERGE` | `false` | Merge automatically when the model is sure the pair is the same |
| `GB_RESOLUTION_MODEL_CONFIDENCE` | `0.8` | Confidence at which a model answer counts as sure |
| `GB_RESOLUTION_MODEL_MAX_PAIRS` | `200` | Model calls per scan (most similar pairs first) |
| `GB_RESOLUTION_SCAN_LIMIT` | `20000` | Entities per scan |
| `GB_RESOLUTION_MAX_BLOCK` | `200` | Largest block compared pair by pair |

Model routing: stage 3 calls the LLM with purpose `resolution` (usable in `GB_LLM_MODEL_ROUTES`).

## Tables

- `resolution_pairs`: `id`, `workspace_id`, `a_id` < `b_id` (unique per workspace), `a_name`, `b_name`, `a_class`,
  `b_class`, `stage`, `score`, `status`, `reason`, `model_verdict`, `model_confidence`, `merge_id`, `decided_by`,
  `decided_at`, `created_at`.
- `resolution_merges`: `id`, `workspace_id`, `seq`, `survivor_id`, `merged_id`, `survivor_name`, `merged_name`,
  `pair_id`, `stage`, `snapshot` (JSON), `status` (`active` | `undone`), `actor`, `at`, `undone_by`, `undone_at`.

Graph store: three methods were added to the abstract `GraphStore` (built from existing primitives, so they work on
every store): `edges_of(ws, id)`, `replace_node(ws, node)`, `replace_edge(ws, edge)`.

## Limits

- Stage 2 only compares entities that share a block. Two names with no word, prefix or acronym in common (for
  example a translation) are not found; merge those by hand.
- Word-order matching treats names made of the same words as equal (`A to B` = `B to A`). Run a scan with
  `auto_merge: false` first on data where order matters.
- The graph stores have no transactions. A failed merge is repaired by rewriting the touched nodes and edges; if the
  store is down at that moment too, the error says the graph may be inconsistent and "rebuild graph" repairs it.
- Two merges of the same entities started at the same moment are not locked against each other.
- An entity with 100,000 or more relations is not merged.
- Provenance is capped at 25 entries per node / edge (existing store rule); after a merge that exceeds it, an
  out-of-order undo restores the survivor's own entries but not beyond the cap.
- Embeddings are compared in Python; one scan handles up to `GB_RESOLUTION_SCAN_LIMIT` entities. Scan class by class
  on larger workspaces.
- Relation candidates between the two merged entities are left untouched (the relation itself is dropped).
