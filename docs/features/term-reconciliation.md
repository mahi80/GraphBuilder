# Term reconciliation in ontology induction

When induction runs over many sources (for example one Azure AI Search index per product, all registered in one
workspace), the same concept comes back under different names: `BOMLine`, `BomLines`, `BillOfMaterialsLine`;
`ECO` and `EngineeringChangeOrder`; `Parts` next to an existing `Part`. Without reconciliation, each spelling becomes
its own class and its own relations. Reconciliation groups the spellings into **term families**. Each family has one
canonical name, and the other spellings become aliases. A reviewer then accepts, renames or splits each family.

It is on by default for `induce` and `autobuild`. Turn it off with `reconcile: false` or `--no-reconcile`, which
brings back the previous name-only merge exactly.

## How families are formed

| Stage | What merges | Reason recorded |
|---|---|---|
| Normalization | Case, spaces, hyphens, underscores, CamelCase and acronyms (`BOMLine` = `bom-line` = `BOM_LINE`), plural to singular (`Parts` = `Part`, `Assemblies` = `Assembly`; `process`, `analysis`, `status`, `series` stay as they are) | `exact-normalized` |
| Glossary | Abbreviations and synonyms: `{"ECO": "Engineering change order", "BOM": "Bill of materials"}`. Multi-word keys work too (`"BOM item": "BOM line"`). The longest key wins | `glossary` |
| Generic suffix | One name is the other plus a generic word (`CreditCard` / `CreditCardProduct`; generic: product, entity, object, info, information, details) | `generic-suffix` |
| Similarity | Cosine similarity of name + description embeddings (when `GB_EMBEDDING_MODEL` is set), threshold 0.88. Without embeddings, a conservative string similarity is used (fuzzy word Jaccard + difflib ratio, so typos like `Assembley` merge), threshold 0.90 | `similarity` with the score |
| LLM check (optional) | With `adjudicate: N`, up to N borderline pairs (within 0.08 below the threshold) are given to the LLM, which decides whether they are the same concept. Off by default | `llm` |
| Existing ontology | Families are matched against existing class and relation names, labels and aliases with the same rules. A match adds aliases to the existing term instead of a duplicate class | `matches_existing` |

Clustering is greedy and seed-based: a family joins the best earlier family whose representative reaches the
threshold. Merges do not chain (A~B, B~C does not pull C into A unless C itself is similar to A).

Relations are reconciled the same way, after their domain and range have been rewritten to the canonical class
names. Two relation spellings merge only when their domain and range agree (for an existing relation, when they
are the same class or a sub/superclass of it).

**Canonical name.** The canonical name is the spelling seen in the most rounds. Ties go to the spelling seen in more
sources, then to the written-out name over an abbreviation, then to the singular form, then to the shorter name. A family that matches an
existing term always keeps the existing name.

**Support.** Support counts the rounds in which any member of the family was proposed. `min_support` applies to
the whole family, so three spellings seen once each make a family with support 3.

**Sources.** Each proposed term is attributed to the sources of the round's chunks that mention it in any
spelling. If none of them mentions it, the term is attributed to the sources of all the round's chunks. For a
chunk synced from a search index, the source is the index name. Identical text found in several indexes is stored
once, so one chunk can count for several sources. For an uploaded file, the source is the file's top-level inbox
folder, or the file name. Reviewers can then see "seen in 14 sources".

## Glossary

- Per request: `"glossary": {"ECO": "Engineering change order"}` on `induce` / `autobuild` (up to 2000 entries).
- Per deployment: `GB_INDUCE_GLOSSARY_FILE=config/induce-glossary.yaml`, a YAML or JSON file. A flat mapping applies
  to every workspace. `{"*": {...}, "<workspace>": {...}}` adds per-workspace entries on top of the shared ones.
  Request entries win.
- CLI: `--glossary FILE` (YAML or JSON, same format).

Existing aliases in the ontology act as a glossary as well: once `Part` has the alias `Parts`, later runs map
`Parts` to `Part` directly.

## API

`POST /api/workspaces/{ws}/ontology/induce` and `POST /api/workspaces/{ws}/autobuild` accept the following parameters,
all optional:

| Field | Default | Meaning |
|---|---|---|
| `reconcile` | `true` | Build term families |
| `similarity_threshold` | `null` (0.88 embeddings, 0.90 strings) | 0.5 to 1.0 |
| `glossary` | `{}` | Abbreviations / synonyms |
| `adjudicate` | `0` | Maximum LLM calls for borderline pairs (0 to 50) |

The job result keeps every existing field (`proposal`, `support`, `merged`, `rejected_low_support`, `warnings`,
`questions_used`, …). Proposal classes and relations gain `aliases`. These fields are new:

```json
{
  "families": [
    {"id": "class:BOMLine", "kind": "class", "canonical": "BOMLine", "aliases": ["BomLines", "BillOfMaterialsLine"],
     "matches_existing": null, "support": 4, "sources": {"tc-13-plm": 3, "nx-2306": 1}, "source_count": 2,
     "kept": true,
     "members": [
       {"name": "BOMLine", "support": 2, "sources": {"tc-13-plm": 2}, "reason": "canonical", "score": 1.0,
        "definition": {"name": "BOMLine", "description": "…", "parent": null, "properties": []}},
       {"name": "BillOfMaterialsLine", "support": 1, "sources": {"nx-2306": 1}, "reason": "glossary", "score": 1.0,
        "definition": {"…": "…"}}]},
    {"id": "class:Part", "kind": "class", "canonical": "Part", "matches_existing": "Part", "aliases": ["Parts"], "…": "…"},
    {"id": "relation:hasBomLine", "kind": "relation", "canonical": "hasBomLine", "domain": "Assembly", "range": "BOMLine",
     "aliases": ["hasBOMLines"], "…": "…"}
  ],
  "source_support": {"BOMLine": {"tc-13-plm": 3, "nx-2306": 1}, "relation:hasBomLine": {"tc-13-plm": 2}},
  "reconciliation": {"enabled": true, "method": "string", "similarity_threshold": 0.9, "glossary_terms": 2,
                     "llm_adjudications": 0, "candidates": 12, "families": 4, "merged_variants": 6,
                     "matched_existing": 1, "sources": 2}
}
```

`families` lists only families that merged something: two or more spellings, or a match with an existing term.
Single-spelling terms keep their per-source counts in `source_support`. `kept: false` means the family is below
`min_support`, or for a relation, that its domain or range was not kept. A reviewer can still accept it.

### Applying with decisions

`POST /api/workspaces/{ws}/ontology/apply-proposal` accepts an optional `families` list next to `classes` and
`relations`:

```json
{"job_id": "…", "classes": ["BOMLine", "EngineeringChangeOrder"], "relations": ["hasBomLine"],
 "families": [
   {"id": "class:Part"},
   {"id": "class:BOMLine", "action": "rename", "name": "BillOfMaterialsLine"},
   {"id": "class:EngineeringChangeOrder", "action": "split", "members": ["ECO"]}
 ]}
```

| `action` | New family | Family that matches an existing term |
|---|---|---|
| `merge` (default) | Adds the canonical class or relation with its aliases (even when it is not listed in `classes`, or is below min support) | Adds the variants as aliases of the existing term |
| `rename` + `name` | New canonical name. The old canonical name becomes an alias, and parents, domains and ranges are rewritten | Refused (422): rename existing terms in the ontology editor |
| `split` (+ `members`, default all variants) | The listed variants become terms of their own, built from their own definitions. The canonical keeps the rest | The listed variants become new terms; no aliases are added |

Without `families`, the request does what it did before: the named classes and relations are added as proposed,
now with their aliases. `auto_apply` (and `autobuild`) apply every kept family with `merge`.

## Ontology model

`ClassDef` and `RelationDef` have an optional `aliases: list[str]` (default empty, so stored versions without it
still load). Aliases appear in extraction prompts (`(also called: …)`), so the extractor maps product-specific
wording to the canonical class. Ontology search uses them too. They are exported as `skos:altLabel` and imported from
it.
