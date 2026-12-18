# MultiCubeRAG integration: graph-only retrieval

## Purpose

MultiCubeRAG can execute existing product RAG endpoints and GraphBuilder graph retrieval in parallel. It must not call GraphBuilder's combined `/api/rag/retrieve` for the graph branch: that endpoint already performs source-index retrieval and fusion, which would duplicate the independent RAG calls.

This integration adds a graph-only endpoint:

`POST /api/workspaces/{workspace}/graph/retrieve`

It reuses the existing governed graph-context implementation but forcibly disables source document-index search. It still resolves query entities, traverses approved graph elements, applies product/release scope, and returns facts plus their original source-chunk references.

## Request

The request uses the existing `ContextRequest` schema. Example:

```json
{
  "question": "Which NX installation topics refer to the selected release and related applications?",
  "product": "NX",
  "version": "2612",
  "k_entities": 8,
  "hops": 2,
  "max_facts": 40,
  "max_chunks": 30,
  "strict_scope": false,
  "index_search": false,
  "use_graph_chunks": true,
  "rerank": false
}
```

CubeRAG sends `strict_scope: false` with no product/version and enforces routing, release and
include/exclude filters itself when it fetches the returned chunk ids from Azure. It sends
`rerank: false` because Cohere reranks the merged pool once, in CubeRAG.

The server always overrides `index_search` to `false`, even if a caller sends `true`. The endpoint therefore does not perform Azure AI Search document retrieval. It may use GraphBuilder's entity lookup/search infrastructure to resolve graph seed entities.

Use a viewer-authorized identity. Workspace authorization, source scope and the existing graph approval rules remain enforced by GraphBuilder.

## Response contract

The response is the existing `ContextResponse`:

- `entities`: graph entities resolved from the question.
- `facts`: approved graph relationships, including relation, subject/object labels, confidence, product/release applicability and supporting source chunk references.
- `chunks`: source chunk references that support graph facts. These are identifiers and provenance, not a replacement for the original RAG endpoint's chunk payload.
- `prompt`: a human-readable fact block for applications that need it.
- `stats`: includes `retrieval_mode: graph_only` and `index_search: false`.

A chunk reference identifies its source index and original external chunk ID. MultiCubeRAG should use that pair as the stable source identity; it should not treat GraphBuilder's internal chunk ID as the external Azure index key.

## MultiCubeRAG execution pattern

1. Plan the product/release scope and the required RAG endpoint(s).
2. In parallel, call each configured RAG endpoint and this GraphBuilder graph-only endpoint.
3. Normalize document hits and graph facts/paths into separate evidence variants. Do not coerce graph facts into document chunks.
4. Preserve graph approval status, confidence, relation direction, workspace, product/release applicability and every source chunk reference.
5. Hydrate graph-referenced source chunks from the corresponding RAG source when their full text is needed and permitted.
6. Apply rank fusion only to comparable ranked document lists. Keep graph facts and paths as structured evidence; do not compare graph confidence directly with Azure or Cohere relevance scores.
7. Select final context with source coverage, release correctness, provenance and token limits in mind.

## Evidence and trust rules

- A graph edge is eligible only when it is approved and returned by the governed GraphBuilder retrieval path.
- A candidate, rejected, pending or unverified relation must never be promoted to an approved fact by MultiCubeRAG.
- A graph fact is not a substitute for its source text. Preserve and expose its supporting chunk references.
- Do not merge entities solely because their display names match. Respect GraphBuilder canonical IDs and workspace boundaries.
- Apply the caller's document-level authorization and security trimming before returning source text. Graph workspace authorization alone does not prove that every source chunk is visible to every end user.
- A partial GraphBuilder failure must be represented as a graph-source failure, not as evidence that no relationships exist.

## Existing endpoint choices

| Endpoint | Use |
|---|---|
| `POST /api/workspaces/{ws}/graph/retrieve` | Recommended for MultiCubeRAG's independent graph branch |
| `POST /api/workspaces/{ws}/graph/context` | Existing chatbot context API; caller controls whether index search is enabled |
| `POST /api/rag/retrieve` | Complete GraphBuilder index + graph retrieval pipeline; use as one complete retrieval source, not alongside the same underlying RAG indexes |

## Pilot and validation

Start with one representative product workspace and a bounded set of releases. Run `/api/rag/preflight` and `/api/rag/profile` before sync. Then:

1. Sync a small pilot from the existing Azure AI Search index.
2. Inspect metadata-derived entities and relations.
3. Extract content-derived candidates separately and review them before approval.
4. Verify every returned fact has a valid source chunk and correct release applicability.
5. Compare independent Azure RAG against Azure RAG + graph-only retrieval on an SME-labelled question set.

Track relation precision, supporting-citation precision, release-scope accuracy, Recall@K, MRR, latency and graph-source failure rate. Do not scale the full index until the pilot shows useful gains without cross-release leakage.
