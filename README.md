# GraphBuilder

Governed, LLM-assisted **knowledge graph & ontology builder** on **Amazon Neptune (Gremlin)**.
Documents go in, the LLM proposes facts tied to your ontology, people review them, and only approved facts with evidence reach the graph.

```mermaid
flowchart LR
  U[Next.js UI] -->|/api| A[FastAPI]
  A --> PG[(PostgreSQL<br/>staging · review · jobs · audit · search index)]
  A --> N[(Amazon Neptune<br/>Gremlin property graph)]
  W[Worker] --> PG
  W --> LLM[Bedrock / OpenAI / Azure / vLLM-Qwen]
  W --> N
  A --> LLM
```

## What it does

| Stage | How |
|---|---|
| **Ontology** | Start from the BFSI seed (FIBO-inspired), **import your own (FIBO, schema.org, any OWL/RDF/JSON-LD)**, let the LLM propose additions from documents, or edit the JSON. Every change is a version, and you can diff versions. |
| **Ingest** | PDF / TXT / MD / HTML / CSV / JSON. PII (PAN, Aadhaar, card, phone, email) is redacted **before** any LLM call. Paragraph-aware chunks keep page numbers. Duplicate files are detected by hash. |
| **Extract** | The LLM is forced to return output matching a JSON schema (Bedrock tool use / OpenAI `json_schema`); invalid output is retried with the error shown to the model. For large ontologies like FIBO, each prompt gets only the classes relevant to that chunk. |
| **Verify** | Every fact must quote **verbatim evidence**, which is checked against the source text. Unverified facts get half confidence and are never auto-approved. Classes, properties, datatypes and relation domain/range are validated (subclass-aware). |
| **Resolve** | Entity resolution: normalised names (legal suffixes, honorifics), aliases, acronyms (SBI ↔ State Bank of India), fuzzy matching, against both the graph and the pending queue. |
| **Review** | Human review queue with source context and highlighted evidence: edit, approve (cascade approves endpoint entities), reject, bulk-approve clean facts. Optional auto-approve threshold. |
| **Graph** | Neptune property graph with deterministic ids, idempotent upserts, provenance (source excerpts, approver) on every node and edge, workspace isolation (`_ws`). |
| **Retrieve** | GraphRAG chat with `[F#]` citations to approved facts. Questions are routed by relation type: "why" follows causal links, "when" follows temporal ones (MAGMA-style). Natural-language questions become a **validated structured traversal plan**; LLM-written Gremlin is never executed. |
| **Export** | OWL (Turtle), SHACL shapes, instance RDF with PROV-O provenance (original IRIs kept), JSON. |
| **Govern** | OIDC/JWT auth (Cognito / Entra ID), roles viewer < reviewer < editor < admin, append-only audit log, per-purpose LLM token usage. |

## Quick start

```bash
cp .env.example .env          # set GB_LLM_PROVIDER (bedrock | openai) + credentials
docker compose up --build     # gremlin + postgres + api + worker + web
open http://localhost:3000    # API docs: http://localhost:8000/api/docs
```

Dev without Docker:

```bash
cd backend && pip install -e ".[dev]" && uvicorn graphbuilder.main:app --reload   # memory graph + SQLite by default
cd frontend && npm install && npm run dev                                        # http://localhost:3000
```

## Importing FIBO or your own ontology

Go to **Ontology → Import** (or `POST /api/workspaces/{ws}/ontology/import`). Pick one or more files (e.g. the FIBO modules you need) and hit **Preview** before importing.

| OWL / RDF | → GraphBuilder |
|---|---|
| `owl:Class`, `rdfs:Class` | class (name from IRI, label from `rdfs:label` / `skos:prefLabel`, definition from `skos:definition`) |
| `rdfs:subClassOf` (named) | parent. Single inheritance; extra parents are noted in the description; ancestors outside the namespace filter are kept |
| `owl:DatatypeProperty` + domain | typed property (xsd → string / integer / float / boolean / date) |
| `owl:ObjectProperty` + domain/range | relation. `unionOf` or missing domain/range → generic `Thing` |
| `owl:inverseOf` | inverse |

Options: `mode` = merge | replace, `include_namespaces` (IRI prefixes to keep), `max_classes`, `dry_run`. Original IRIs are preserved in all exports.

## Configuration (env `GB_*`)

| Variable | Default | Notes |
|---|---|---|
| `GB_GRAPH_BACKEND` | `memory` | `gremlin` (TinkerPop) or `neptune` (SigV4 IAM auth, auto re-sign on reconnect) |
| `GB_NEPTUNE_ENDPOINT` | | cluster writer endpoint |
| `GB_DATABASE_URL` | `sqlite:///./graphbuilder.db` | PostgreSQL in prod |
| `GB_LLM_PROVIDER` / `GB_LLM_MODEL` | `fake` | `bedrock` or `openai` (also Azure OpenAI, vLLM-served Qwen) |
| `GB_EMBEDDING_MODEL` | | optional; enables hybrid search |
| `GB_AUTO_APPROVE_THRESHOLD` | unset | e.g. `0.95`; unset = every fact needs a human |
| `GB_REDACT_PII` | `true` | |
| `GB_AUTH_MODE` | `none` | `oidc` in prod (`none` is refused when `GB_ENV=prod`) |
| `GB_INLINE_WORKER` | `true` | set `false` and run `python -m graphbuilder.worker` separately |

## Deploy to AWS

`infra/terraform` creates Neptune (serverless v2, IAM auth, encrypted), RDS PostgreSQL, ECR, ECS Fargate (api, worker, web), an ALB (`/api/*` → FastAPI, everything else → Next.js), Secrets Manager and least-privilege IAM (`neptune-db:*` on this cluster, Bedrock invoke).

```bash
cd infra/terraform
terraform init && terraform apply -var vpc_id=... -var 'private_subnet_ids=[...]' -var 'public_subnet_ids=[...]'
# push images to the output ECR repos, then set -var image_tag=<sha>
```

Private subnets need a NAT gateway or VPC endpoints for ECR, Secrets Manager, CloudWatch Logs and Bedrock.

## Quality gate

```bash
GB_LLM_PROVIDER=bedrock python -m graphbuilder.evals evals/gold_bfsi.jsonl --min-f1 0.7
```

This scores entity and relation precision/recall/F1 against a gold set. Grow `evals/` per domain and run it before changing prompts or models.

## Tests

`cd backend && pytest`: unit tests, end-to-end API tests through the full governed pipeline, ontology import (mini FIBO), and graph-store contract tests. CI also runs the contract tests against a live TinkerPop Gremlin Server, plus the Next.js build, `terraform validate` and Docker builds.

## Known limits / next steps

| Area | Next step |
|---|---|
| Migrations | Tables are created with `create_all`; add Alembic before the first prod schema change |
| Search at scale | Swap the JSON embedding column for **pgvector** and fuzzy matching for `pg_trgm`, or use Neptune's OpenSearch full-text integration |
| Graph write + review commit | Not one transaction. Approvals are idempotent, so re-approving repairs a partial failure |
| Very large uploads via Next.js proxy | In prod the ALB routes `/api` directly to FastAPI, so the Next.js proxy isn't in the path |
| UI login | Paste-token for now; add OIDC PKCE login (Cognito Hosted UI / Entra ID) |
| OCR | Scanned PDFs are rejected; add Textract |
