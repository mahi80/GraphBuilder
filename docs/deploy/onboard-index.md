# Onboard a new RAG index

Use this checklist every time a new product or version index should feed the graph (e.g. *Teamcenter 2506* goes
live). About 30 minutes of work, plus extraction time, which depends on size (step 6 tells you).

## 1. Check the index has what GraphBuilder needs

Open the index definition (Azure portal → AI Search → *Indexes* → your index → *Fields*; OpenSearch:
`GET <index>/_mapping`).

| Needed | Field type | Required? | Why |
|---|---|---|---|
| **Chunk id** (the key) | string | yes | citations go back to *your* chunk id |
| **Text** | string, retrievable | yes | what facts are extracted from |
| **Sortable id** for paging | string/number, **sortable + filterable** (Azure) / keyword or numeric (OpenSearch) | yes if > 100,000 (Azure) / > 10,000 (OpenSearch) chunks | lets the import page through any size; often the key itself |
| Parent / topic id | string | recommended | groups chunks of one topic |
| URL | string | recommended | clickable citations |
| Title / breadcrumb | string or collection | recommended | gives the extractor context; shown in answers |
| Product / version | string | only if one index mixes products/versions | otherwise set them per index in the YAML |
| Vector field | vector | optional | reused at query time for hybrid search (never copied) |

If the key is **not** sortable, add a sortable copy of it in the indexer/skillset, or ask for one when the index is
rebuilt next.

## 2. Decide which graph (workspace) it feeds

- **Same product, new version** → the existing product graph (e.g. `teamcenter`). Identical text is deduplicated,
  and version becomes a filter. *This is the usual case.*
- **New product** → a new graph:
  1. Azure: add the name to `cosmos_graphs` in `infra/azure/terraform.tfvars` and run `./deploy/azure.sh`.
  2. Create the workspace in the app (home → *New workspace*, same id) and give it the ontology (or rely on
     `ontology_from:`).

## 3. Access

| Platform | Do this once per search service / domain |
|---|---|
| Azure AI Search | Same service as before? Nothing to do. New service: add its resource ID to `ai_search_service_id` (one service), or assign the app identity **Search Index Data Reader** on it: `az role assignment create --assignee <app_identity_client_id> --role "Search Index Data Reader" --scope <search service id>` |
| OpenSearch domain | add the domain ARN to `opensearch_domain_arns`, re-deploy; map the task role in FGAC |
| OpenSearch Serverless | add the collection ARN to `opensearch_collection_arns`, re-deploy; data access policy for the task role |

## 4. Add one entry to `rag-sources.yaml`

```yaml
  - index: tc-2506-docs          # Azure index name   (OpenSearch: opensearch_index: tc-2506-chunks)
    product: Teamcenter
    version: "2506"              # quotes keep "2506" a string
    workspace: teamcenter        # the graph from step 2
    vector_field: contentVector  # optional: reuse the index's embeddings at query time
    # vectorizer: true           # Azure index with an integrated vectorizer (query text is embedded by the service)
    # semantic_config: default   # optional: Azure semantic ranker
    # filter: "language eq 'en'" # optional: only part of the index
    # fields: {id: id, text: chunk, …}   # only if this index's field names differ from the file-level `fields:`
```
Upload the file again:
- Azure: `az storage file upload … --share-name inbox --source rag-sources.yaml --path rag-sources.yaml`
- AWS: `aws s3 cp rag-sources.yaml s3://…`

Check that the new index shows up in the **AI Search** tab.

## 5. Pilot

1. **Sources → Sync** on the new index, or `rag sync tc-2506-docs --limit 2000`. Expect "N chunks read · X new · Y
   deduplicated". With a previous version already imported, most chunks dedup, which is the point.
2. **Sources → Pilot: 200 chunks** → check the facts in **Review**: are the classes right, is the evidence quoted
   correctly? Fix the ontology if needed (**Ontology** tab) before the full run.

## 6. Size and cost

Look at **Sources → Size & cost**, or run `rag estimate --ws teamcenter --workers <n>`: unique chunks, dedup saving,
tokens, hours. Agree on the budget / GPU time **before** the full extraction.

## 7. Full run

1. **Sync** the whole index (no LLM cost).
2. **Extract latest versions**, or `rag extract --ws teamcenter --version 2506 --auto-approve 0.9`. Only the new
   text is extracted; chunks shared with older versions were done before.
3. Watch progress: `status --ws teamcenter`, the **Monitor** tab for alerts, and the review backlog.
4. Azure, large scale: `rag index-entities --ws teamcenter` refreshes the entity index.

## 8. Verify with the chatbot path

**Sources → Chatbot context tester**: ask 5–10 real questions with scope *Teamcenter 2506*. You should see facts
tagged *Teamcenter 2506* and chunks marked **graph** and/or **vector/BM25 hit**. For a measurable check, add the
questions to your eval file and run `rag eval --ws teamcenter --file eval.jsonl`.

## 9. Tell the chatbot

If the chatbot filters by version, it can now send `"version": "2506"` to `/graph/context`. Chunk references come
back as `tc-2506-docs:<chunk id>`, so the chatbot fetches them from the index it already uses.

## Keeping it fresh

Re-run **Sync** (or `rag sync --all` on a schedule) after the index is updated:
- changed text gets new chunks, which the next **Extract** picks up
- unchanged chunks are skipped
- deleted chunks are marked *gone*: their facts stay governed, but stop citing the deleted chunks
