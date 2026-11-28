# Reasoning: axioms, derived facts, conflicts, ontology packs

The ontology can now say more than "this relation links these classes". It can say that a relation is transitive,
symmetric, the inverse of another, a special case of another, or allows only one target; and that two classes share no
members. From these **axioms** the module can

1. **derive** facts that follow from the approved facts (off by default),
2. **find conflicts** between facts, and between the facts and the ontology,
3. ship five **standard ontologies built in** (no download), and
4. **count unknown terms** the extraction keeps meeting, so a reviewer can add them to the ontology.

Code: `backend/graphbuilder/reasoning/` (`rules.py` engine, `conflicts.py` detection, `service.py`, `api.py`,
`models.py`). Axiom fields and the self-consistency check live in `ontology/model.py`.

## 1. Axioms

All fields are optional and default to off, so every existing ontology loads unchanged.

| On | Field | Meaning | Rule it compiles to | OWL export |
|---|---|---|---|---|
| relation | `transitive: true` | A r B, B r C ⇒ A r C | `transitive:r` | `owl:TransitiveProperty` |
| relation | `symmetric: true` | A r B ⇒ B r A | `symmetric:r` | `owl:SymmetricProperty` |
| relation | `inverse_of: "q"` | A r B ⇔ B q A (declare it on one side; it works both ways) | `inverse:r:q`, `inverse:q:r` | `owl:inverseOf` |
| relation | `sub_relation_of: "p"` | A r B ⇒ A p B | `sub:r:p` | `rdfs:subPropertyOf` |
| relation | `chain: [["r1","r2"]]` | A r1 B, B r2 C ⇒ A *this* C (2 to 4 relations per chain) | `chain:this:r1.r2` | `owl:propertyChainAxiom` |
| relation | `functional: true` | one target per source at a time | conflict check only | `owl:FunctionalProperty` |
| relation | `inverse_functional: true` | one source per target at a time | conflict check only | `owl:InverseFunctionalProperty` |
| relation | `asymmetric: true` | A r B forbids B r A | conflict check only | `owl:AsymmetricProperty` |
| relation | `irreflexive: true` | A r A is forbidden | conflict check only | `owl:IrreflexiveProperty` |
| class | `disjoint_with: ["Other"]` | no entity is both (subclasses inherit it) | conflict check only | `owl:disjointWith` |

SHACL export: `functional` adds `sh:maxCount 1`, `inverse_functional` adds a `sh:inversePath` shape with
`sh:maxCount 1`, `disjoint_with` adds `sh:not [ sh:class Other ]`.

The OWL/RDF importer maps the same constructs back onto these fields (plus `owl:AllDisjointClasses` and
`schema:inverseOf`), so an exported ontology round-trips. An imported axiom that would make the ontology inconsistent
is dropped; the import report lists it under `warnings` and counts it in `skipped.inconsistent_axiom`.

### Ontology self-consistency

Checked whenever an ontology is saved or loaded (`Ontology.consistency()` returns the findings).

| Code | Severity | Finding |
|---|---|---|
| `unknown_relation`, `unknown_class` | error | an axiom names a relation / class that does not exist |
| `sub_relation_cycle` | error | `sub_relation_of` loops back to itself |
| `symmetric_and_asymmetric` | error | both flags on one relation |
| `disjoint_with_ancestor` | error | a class disjoint with itself, an ancestor or a subclass |
| `bad_chain` | error | a chain with fewer than 2 or more than 4 relations |
| `inverse_mismatch` | warning | domain / range of a relation and its inverse are not mirrored |
| `sub_relation_mismatch` | warning | a sub-relation's domain / range does not fit its parent relation |
| `symmetric_domain_range`, `transitive_domain_range` | warning | domain and range are unrelated classes |

Errors make the ontology invalid: `PUT /api/workspaces/{ws}/ontology` answers 422 with the message. Warnings load, and
show up in `GET .../reasoning/rules` (`findings`) and as conflicts of kind `ontology`.

## 2. Derivation

Off by default. A run reads the workspace's edges from the graph store, forward-chains the rules to a fixpoint
(semi-naive: each round only joins the facts that are new), and brings the graph in line with the result.

- **Asserted facts take precedence.** An edge that has any provenance other than the reasoner is asserted. It is never
  overwritten or deleted. A fact that is already asserted is not derived again.
- **A derived fact that contradicts an asserted fact is not written** (`blocked` in the result) and, if it was written
  by an earlier run, is retracted. Checked: asymmetric (the reverse is asserted), functional / inverse-functional
  (another target / source is asserted), endpoint class disjoint with the relation's domain / range.
- **Truth maintenance.** Every run recomputes everything and diffs: new facts are added, facts that no longer follow
  are retracted (edge deleted, row kept with `status: retracted` and the reason). A derived fact that has since been
  asserted is marked retracted but its edge stays.
- **Caps.** `max_derived` and `max_rounds` stop a run; the result then has `capped` and a `warning`. A capped run is
  incomplete, so it only retracts what is provably stale (now asserted, contradicted, or resting on a fact that is
  gone); it does not retract facts it merely did not reach.
- Self-loops (A r A) are never derived.
- A derived edge has confidence = the lowest confidence of its supporting edges, the relation's view, and one source:
  `candidate_id: "derived:<run id>"`, `approved_by: "reasoner:<rule id>"`, `evidence: "Derived: <explanation>"`.
  The full record (rule, supporting edge ids, time) is in table `reasoning_derived`.

### Settings

| Variable | Default | Meaning |
|---|---|---|
| `GB_REASONING` | `off` | `on` lets runs start without `"enable": true` and makes `service.run_if_enabled` queue runs |
| `GB_REASONING_MAX_DERIVED` | `50000` | most derived facts per run |
| `GB_REASONING_MAX_ROUNDS` | `50` | most forward-chaining rounds per run |
| `GB_REASONING_MAX_NODES` | `200000` | most nodes read from the graph per run / scan (`truncated: true` when hit) |

Fixed limits: 10 supporting facts stored per derived fact, 20 conflicts per (source, functional relation) group,
5 example snippets per unknown term.

## 3. API

All routes are under `/api`. Roles: viewer < reviewer < editor < admin. Jobs are polled with
`GET /api/workspaces/{ws}/jobs/{job_id}` (`status`, `result`).

| Method and path | Role | Purpose |
|---|---|---|
| `GET /reasoning/packs` | viewer | built-in ontology packs |
| `GET /workspaces/{ws}/reasoning/status` | viewer | settings, counts, last run and last scan |
| `GET /workspaces/{ws}/reasoning/rules` | viewer | compiled rules in plain language + ontology findings |
| `POST /workspaces/{ws}/reasoning/run` | editor | start a derivation run (job `reasoning_run`) |
| `GET /workspaces/{ws}/reasoning/derived?rule=&status=&limit=` | viewer | derived facts with explanations |
| `DELETE /workspaces/{ws}/reasoning/derived` | admin | retract all derived facts |
| `POST /workspaces/{ws}/reasoning/conflicts/scan` | editor | start a conflict scan (job `conflict_scan`) |
| `GET /workspaces/{ws}/reasoning/conflicts?kind=&status=&limit=` | viewer | conflicts |
| `POST /workspaces/{ws}/reasoning/conflicts/{id}/resolve` | reviewer | record a decision |
| `GET /workspaces/{ws}/reasoning/unknown-terms?status=&kind=&limit=` | viewer | unknown terms, most frequent first |
| `POST /workspaces/{ws}/reasoning/unknown-terms/{id}/promote` | reviewer | add the term to the ontology (new version) |
| `POST /workspaces/{ws}/reasoning/unknown-terms/{id}/ignore` | reviewer | stop showing the term |

### Rules

`GET /workspaces/{ws}/reasoning/rules`

```json
{"enabled": false, "ontology_version": 3,
 "rules": [{"id": "transitive:partOf", "kind": "transitive", "relation": "partOf", "body": ["partOf", "partOf"],
            "head": "partOf", "text": "if A partOf B and B partOf C then A partOf C"},
           {"id": "inverse:partOf:hasPart", "kind": "inverse", "relation": "hasPart", "body": ["partOf"],
            "head": "hasPart", "text": "if A partOf B then B hasPart A"}],
 "findings": [{"severity": "warning", "code": "inverse_mismatch", "message": "relation 'owns' (...)",
               "term": "owns", "field": "inverse_of", "kind": "relation"}]}
```

`kind` is one of `transitive | symmetric | inverse | sub_relation | chain`.

### Run

`POST /workspaces/{ws}/reasoning/run` with `{"dry_run": false, "enable": false}` (both optional) → `202`
`{"job_id": "...", "dry_run": false}`.

- `409` when `GB_REASONING` is off and neither `enable` nor `dry_run` is true.
- `enable: true` runs this once although the setting is off. `dry_run: true` computes everything and writes nothing
  (always allowed).

Job result:

```json
{"run_id": "…", "dry_run": false, "ontology_version": 3, "rules": 6, "asserted_facts": 6,
 "derived_total": 7, "added": 7, "retracted": 0, "unchanged": 0, "blocked": 0, "rounds": 3,
 "capped": null, "truncated": false, "self_loops_skipped": 0, "write_errors": 0,
 "by_rule": {"transitive:partOf": 1, "inverse:partOf:hasPart": 3},
 "sample": [{"edge_id": "e_…", "source": "n_…", "source_name": "Wheel", "relation": "partOf", "target": "n_…",
             "target_name": "Fleet", "derived": true, "rule": "transitive:partOf",
             "support": [{"edge_id": "e_…", "source": "n_…", "source_name": "Wheel", "relation": "partOf",
                          "target": "n_…", "target_name": "Car", "derived": false}, {"…": "…"}],
             "explanation": {"rule": "transitive:partOf",
                             "rule_text": "if A partOf B and B partOf C then A partOf C",
                             "because": ["Wheel partOf Car", "Car partOf Fleet"],
                             "text": "Wheel partOf Fleet because Wheel partOf Car and Car partOf Fleet (rule: if A partOf B and B partOf C then A partOf C)"}}],
 "retract_sample": [{"edge_id": "e_…", "fact": "A partOf C", "reason": "its supporting facts no longer hold"}],
 "blocked_sample": [{"fact": "France hasCapital Lyon", "rule": "inverse:capitalOf:hasCapital",
                     "reason": "'hasCapital' is functional and 'France hasCapital Paris' is asserted"}]}
```

`sample`, `retract_sample` and `blocked_sample` hold at most 10 entries. `capped` is `null`, `"max_derived"` or
`"max_rounds"`; when set there is also a `warning` string. Retract reasons: `its supporting facts no longer hold`,
`now an asserted fact`, `contradicts an asserted fact: …`.

### Derived facts

`GET /workspaces/{ws}/reasoning/derived?rule=transitive:partOf&status=active&limit=100`
(`status`: `active` (default), `retracted`, or empty for both; `limit` 1 to 1000)

```json
{"items": [{"id": "…", "edge_id": "e_…", "source": "n_…", "source_name": "Wheel", "relation": "partOf",
            "target": "n_…", "target_name": "Fleet", "rule": "transitive:partOf", "support": [{"…": "…"}],
            "run_id": "…", "status": "active", "retract_reason": "", "derived_at": "2026-11-28T10:00:00Z",
            "updated_at": "…", "explanation": {"rule": "…", "rule_text": "…", "because": ["…"], "text": "…"}}],
 "truncated": false}
```

`DELETE /workspaces/{ws}/reasoning/derived` → `{"retracted": 12, "edges_deleted": 12}`. Asserted edges stay.

### Conflicts

`POST /workspaces/{ws}/reasoning/conflicts/scan` → `202 {"job_id": "…"}`. Job result:

```json
{"scan_id": "…", "found": 3, "new": 2, "cleared": 0, "temporal": false, "truncated": false,
 "by_kind": {"functional": 2, "ontology": 1}}
```

| Kind | Found when | Choices |
|---|---|---|
| `functional` | two different targets for a functional relation (or two sources for an inverse-functional one). With the temporal module: only when their valid periods overlap; a fact without a period counts as always valid | `keep_a`, `keep_b`, `keep_both`, `ignore` |
| `temporal_overlap` | (temporal module only) one fact has validity periods that overlap each other, or a period that ends before it starts | `keep_both`, `ignore` |
| `disjoint_classes` | an entity approved as two disjoint classes (two facts of `type: "typing"`) | `keep_a`, `keep_b`, `ignore` |
| `disjoint_classes` | an edge whose source / target class is no longer within the relation's domain / range (`violates`: `domain` or `range`) | `remove`, `ignore` |
| `asymmetric` | A r B and B r A (pair), or A r A for an asymmetric relation | pair choices, or `remove`, `ignore` |
| `irreflexive` | A r A | `remove`, `ignore` |
| `derived_vs_asserted` | any pair above where one fact is derived and one asserted; A is the asserted fact | `keep_a`, `ignore` |
| `ontology` | a self-consistency finding of the ontology | `ignore` |

`GET /workspaces/{ws}/reasoning/conflicts?kind=functional&status=open`
(`status`: `open | resolved | ignored | cleared`; unknown `kind` → 422)

```json
{"items": [{"id": "…", "kind": "functional", "status": "open",
  "summary": "'Ann bornIn Pune' and 'Ann bornIn Agra' cannot both hold ('bornIn' allows one target per source at a time)",
  "facts": [{"label": "A", "type": "edge", "edge_id": "e_…", "relation": "bornIn", "source": "n_…",
             "source_name": "Ann", "source_class": "Person", "target": "n_…", "target_name": "Pune",
             "target_class": "Place", "derived": false, "derived_by": "", "confidence": 0.9,
             "candidate_ids": ["c1"],
             "evidence": [{"candidate_id": "c1", "document_id": "d1", "chunk_id": "k1", "evidence": "born in Pune"}],
             "periods": [{"valid_from": "2020-01-01T00:00:00+00:00", "valid_to": null}]},
            {"label": "B", "…": "…"}],
  "choices": ["keep_a", "keep_b", "keep_both", "ignore"],
  "resolution": "", "action": {}, "note": "", "resolved_by": "", "resolved_at": null,
  "created_at": "…", "last_seen_at": "…"}],
 "truncated": false}
```

Other fact shapes: `{"label", "type": "typing", "entity_id", "name", "class_name", "current", "derived": false,
"candidate_ids", "evidence"}` and `{"label", "type": "ontology", "term", "term_kind", "field", "code", "severity"}`.

A conflict that is found again keeps its row and its decision. An open conflict that a later scan no longer finds
becomes `cleared`; it reopens if it comes back.

`POST /workspaces/{ws}/reasoning/conflicts/{id}/resolve`

```json
{"choice": "keep_a", "note": "birth certificate",
 "periods": {"A": {"valid_from": "2020-01-01", "valid_to": "2021-01-01"}}}
```

`choice` must be one of the conflict's `choices` (else 422); `periods` is only used with `keep_both`. Answers the
conflict with `status` `resolved` (or `ignored` for `ignore`) and

```json
"action": {"retracted_edges": [], "reject_candidates": ["c2"], "asserted_edges": ["e_…"],
           "todo": ["Reject the candidates behind the asserted fact 'Ann bornIn Agra' in review; asserted facts are not deleted automatically."],
           "recorded_in": "audit"}
```

**What a decision changes.** If the losing fact is derived, it is retracted (edge deleted, listed in
`retracted_edges`). If it is asserted, nothing in the graph changes: `reject_candidates` and `todo` tell the reviewer
what to do in review. `keep_both` returns the periods to apply (`action.periods`); it does not write them.
`404` unknown conflict, `409` already decided.

The decision is written to the temporal module's decision ledger when that module is present
(`recorded_in: "ledger"`; ledger action `retract` if a derived fact was retracted, else `correct`, with
`after.decision = "reasoning.conflict_resolved"`), otherwise to the audit log (`reasoning.conflict_resolved`).

### Built-in ontology packs

`GET /reasoning/packs`

```json
[{"id": "builtin-w3c-org", "name": "W3C Organization Ontology (ORG)", "domain": "Organizations",
  "publisher": "W3C", "license": "W3C Software and Document License", "license_note": "…",
  "homepage": "https://www.w3.org/TR/vocab-org/", "source_iri": "http://www.w3.org/ns/org#",
  "description": "…", "builtin": true, "classes": 11, "relations": 27, "axioms": 18}]
```

| Id | Content | Licence |
|---|---|---|
| `builtin-schema-org` | schema.org 28.0 core subset: 30 types (Thing, Person, Organization, Place, Event, CreativeWork, Product …), 55 relations, 52 properties | CC BY-SA 3.0 |
| `builtin-w3c-org` | W3C Org: 11 classes, 27 relations | W3C Software and Document License |
| `builtin-prov-o` | PROV-O starting-point and expanded terms: 11 classes, 21 relations | W3C Software and Document License |
| `builtin-foaf` | FOAF 0.99: 10 classes, 27 relations | CC BY 1.0 |
| `builtin-iof-core` | IOF Core 202603, complete: 102 classes (incl. 11 BFO parents), 83 relations | MIT |

They are files in `ontology/packs/*.json` (header with source IRI, licence note, version; then a normal ontology in
which every class, relation and property keeps its original IRI). They are registered in `ontology/catalog.json` under
`builtin` and import through the existing library route, so the result is a normal new ontology version:

`POST /api/workspaces/{ws}/ontology/library/builtin-w3c-org` with `{"mode": "merge", "dry_run": false}` →
`{"dry_run": false, "version": 4, "report": {"pack": "builtin-w3c-org", "files": 1, "classes": 11, …}}`

CLI: `python -m graphbuilder.cli library import builtin-w3c-org --ws acme`. `GET /api/ontology/library` lists them too
(`builtin: true`). On merge, names that already exist in the workspace ontology win (several packs define `Person`,
`Organization`, `Agent`, `Thing`). Where a pack adds an axiom the source does not state, the pack header lists it
under `axioms_added_by_graphbuilder` (schema.org: `containedInPlace`, `containsPlace`, `parentOrganization`,
`subOrganization` transitive, `spouse`, `sibling` symmetric; W3C Org: the `memberOf` chain over `hasMembership` and `organization`).

### Unknown terms

`service.count_unknown_term(s, ws, term, kind, example="", n=1)` counts one sighting of a class or relation name the
ontology does not have (`kind`: `"class"` or `"relation"`). It is meant to be called by the extraction pipeline where
a fact is dropped for an unknown class / relation. **It is not called yet** (see "Not wired yet").

`GET /workspaces/{ws}/reasoning/unknown-terms?status=seen&kind=class`

```json
[{"id": "…", "term": "supply contract", "kind": "class", "count": 8,
  "examples": ["the supply contract with Acme"], "status": "seen", "promoted_version": null,
  "created_at": "…", "updated_at": "…"}]
```

`POST .../unknown-terms/{id}/promote`

```json
{"name": "", "parent": "Thing", "domain": null, "range": null, "description": "", "view": "entity"}
```

All fields optional, except that a relation needs `domain` and `range`. `name` defaults to the term in PascalCase
(class) or camelCase (relation). Saves a new ontology version through the ontology service and answers the term plus
`"name": "SupplyContract", "version": 5`. `409` already promoted or name exists, `422` bad name / unknown class /
missing domain or range, `404` unknown id.

`POST .../unknown-terms/{id}/ignore` → the term with `status: "ignored"`. Ignored terms keep counting quietly.

## Tables

| Table | Holds |
|---|---|
| `reasoning_derived` | workspace_id, edge_id (unique per workspace), source, relation, target, names, rule, support (JSON), run_id, status `active|retracted`, retract_reason, created_at, updated_at |
| `reasoning_conflicts` | workspace_id, kind, fingerprint (unique per workspace), status `open|resolved|ignored|cleared`, summary, facts, choices, resolution, action, note, resolved_by, resolved_at, scan_id, created_at, last_seen_at |
| `reasoning_unknown_terms` | workspace_id, term, kind (unique together), count, examples, status `seen|promoted|ignored`, promoted_version |

Audit actions: `reasoning.run`, `reasoning.retract_all`, `reasoning.conflict_scan`, `reasoning.conflict_resolved`,
`reasoning.unknown_term_promoted`, `reasoning.unknown_term_ignored`.

## Not wired yet

- Derivation does not start by itself. `service.run_if_enabled(s, ws, actor)` queues a run when `GB_REASONING=on`;
  nothing in the pipeline calls it yet.
- `service.count_unknown_term` is not called by the extraction pipeline yet, so the unknown-terms list stays empty
  until it is.
- Graph edges have no free-form properties (`GraphEdge` has none), so `derived`, `derived_by`, `derived_from` and
  `derived_at` live in `reasoning_derived` and in the edge's source entry, not as edge properties. The service already
  sends them as `properties` as soon as `GraphEdge` has that field.
- `keep_both` does not write validity periods; it returns them for the reviewer (or the temporal module's correction
  API) to apply.
- The packs are not listed in `pyproject.toml` package data yet (`ontology/packs/*.json`); they load from a source
  checkout or editable install, not from a built wheel.

## Limits

- A run or scan reads the whole workspace graph through `GraphStore.export` (up to `GB_REASONING_MAX_NODES` nodes) and
  works in memory.
- Validity periods play no part in derivation: a fact derived from a fact that has ended is still derived.
- Each relation has one domain and one range; the schema.org pack uses `Thing` where schema.org allows several
  unrelated types.
- W3C Org, PROV-O and FOAF packs are compact transcriptions written from the specifications (the build environment
  could not download them); schema.org and IOF Core were generated from the published files.
