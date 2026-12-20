# OntologyBuilder

**Governed knowledge graphs for regulated pharma.** Every fact is quoted from its source document, checked word for word,
approved by a subject-matter expert and kept with a full audit trail, so every AI answer traces back to an approved source.

[![CI](https://github.com/mahi80/GraphBuilder/actions/workflows/ci.yml/badge.svg)](https://github.com/mahi80/GraphBuilder/actions/workflows/ci.yml)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

https://github.com/user-attachments/assets/ab55452b-3d14-4d9b-be04-b329982dd26c

<p align="center"><sub>▶ <b>OntologyBuilder for pharma in 2 minutes</b>: a GMP deviation, SOPs and a pharmacovigilance case become reviewed facts, a graph and cited answers (fictional data) ·
<a href="docs/demo/graphbuilder-reel.mp4">general 90-second reel</a> ·
<a href="docs/demo/tour.html">interactive tour</a> (chapters, step-by-step) ·
<a href="docs/demo/graphbuilder-walkthrough.mp4">full 6½-minute walkthrough</a> · <a href="docs/demo/README.md">chapters</a> · sign in with <b>demo / demo</b></sub></p>

<details>
<summary><b>Quick preview (silent GIF, 20 s)</b></summary>
<p align="center"><img src="docs/demo/preview.gif" alt="OntologyBuilder preview" width="820"></p>
</details>

## Why pharma quality, regulatory and safety teams use it

| The problem | What OntologyBuilder does |
|---|---|
| **AI answers can't be trusted in GxP.** A chatbot that paraphrases SOPs is a data-integrity risk | The model only *proposes*. Each fact must quote its source verbatim; unverifiable facts are flagged and can never be auto-approved. An expert approves, and every answer cites approved facts `[F#]` |
| **Inspection readiness** (USFDA 483s and warning letters, CDSCO, revised Schedule M, EU GMP) | Regulations, SOPs, deviations, CAPAs, equipment and sites in one graph: "which SOPs implement 21 CFR Part 11?", "what else involved this filling line?" |
| **Data integrity (ALCOA+)** | Source quote, document, reviewer and timestamp on every node and edge; audit log, tamper-evident decision ledger, and "as of" / "what changed" history |
| **Repeat deviations across plants** | Entity resolution joins the same equipment, material, vendor or root cause named differently in each site's records, so patterns show up before an inspector finds them |
| **Pharmacovigilance at scale** | Safety cases, adverse events, listed reactions, products, batches and PSURs linked, with each link traceable to the case narrative |
| **Data can't leave the company** | Runs on-premises with local models (Ollama / vLLM), or in your own Azure / AWS tenant with SSO and Key Vault |

**How it works:** documents and databases → LLM proposes facts against *your* ontology → evidence check →
expert review → governed graph → cited answers, APIs, an MCP server for agents, and OWL / SHACL / RDF export.
[Pharma details and examples ↓](#how-ontologybuilder-helps-the-pharma--life-sciences-industry)

### Under the hood

Turn documents into a **governed knowledge graph**. An LLM proposes facts that fit your ontology, a person reviews them with the source evidence alongside, and only approved facts reach the graph (Amazon Neptune in production, Gremlin Server locally). You can then explore the graph or ask it questions and get answers that cite their sources.

Runs fully local with **Ollama** (llama / mistral / qwen), or with **Azure AI Foundry**, **Claude**, **Gemini**, Bedrock or OpenAI, and can mix them per task. Ingests PDF, HTML, text and **DITA** (maps, topics, conref/keyref). A **build monitor agent** watches every build and flags or fixes problems.

Already running a RAG chatbot? OntologyBuilder reads its **Azure AI Search / OpenSearch indexes** directly (chunk ids, URLs, breadcrumbs, product and version), builds one governed graph per product line (**Azure Cosmos DB for Gremlin** in production), and hands the chatbot verified facts plus better chunks. Graphs export as **OWL / SHACL / RDF** or as an **[OKF bundle](#export-as-an-okf-bundle-open-knowledge-format)** of Markdown pages, and big graphs get a class overview and a **WebGL view for up to 100k nodes**.

---

## What it can do

| Area | Capability | Guide |
|---|---|---|
| **Bring data in** | Upload PDF, Word, PowerPoint, Excel / ODS, CSV, Markdown, HTML, JSON, e-mail, DITA; scans, images and audio through optional OCR / transcription services | [formats](docs/features/formats.md) |
| | Scheduled connectors: web pages and sitemaps, RSS, GitHub, Jira, Notion, WebDAV, S3-compatible buckets; a push API for other systems | [connectors](docs/features/connectors.md) |
| | Existing RAG indexes (Azure AI Search, OpenSearch) read in place: no re-chunking, no vector copies | [section 6](#6-connect-an-existing-rag-chatbot-azure-ai-search--opensearch-at-scale) |
| | Databases through OpenMetadata → ontology + R2RML | [section 5](#5-structured-databases--openmetadata--ontology--r2rml) |
| **Govern** | LLM proposes, people approve with the evidence alongside; versioned ontology; audit log | [section 3](#3-using-the-app) |
| | Time-aware facts: when a fact was true and when the system learned it; corrections keep history; "as of" and "what changed" queries; tamper-evident decision ledger | [temporal](docs/features/temporal.md) |
| | Duplicate entities found in three stages (names, embeddings, model check); every merge can be undone | [resolution](docs/features/resolution.md) |
| | Ontology learning across many sources reconciles term variants (plurals, abbreviations, synonyms) into reviewable families with aliases | [term reconciliation](docs/features/term-reconciliation.md) |
| | Ontology rules (transitive, symmetric, inverse, sub-relations, chains) derive facts, off by default; conflict detection; built-in packs (schema.org, W3C Org, PROV-O, FOAF, IOF Core) | [reasoning](docs/features/reasoning.md) |
| **Use** | Retrieval API: index + graph, judged by a reranker, with a "not covered by the docs" verdict | [section 6](#6-connect-an-existing-rag-chatbot-azure-ai-search--opensearch-at-scale) |
| | Ask your databases: questions planned against the ontology, verified, compiled to read-only SQL, declined when not answerable | [text-to-SQL](docs/features/text2sql.md) |
| | Read-only MCP server for agents (`graphbuilder-mcp`) | [admin API](docs/admin-api.md) |
| **Operate** | Admin console: connect, map, check, run, evaluate, schedule without editing files; generated test questions, silent-error metrics, regression gate on changes | [admin console](docs/admin-console.md) |
| | Azure and AWS Terraform, managed identity, Key Vault, OIDC / SAML sign-in | [section 10](#10-deploy-to-the-cloud-azure-or-aws) |

**Status of the newer modules.** Formats, connectors, temporal, resolution, reasoning and text-to-SQL are covered by
automated tests (535 backend tests, 95 % coverage) but have not run against production systems yet: connectors are
tested against simulated services, text-to-SQL executes on SQLite only (other dialects are compiled and parsed), entity
merging is exercised on the in-memory graph store, and the W3C Org, PROV-O and FOAF packs need checking against the
published vocabularies. Each guide lists its known gaps.

---

## How OntologyBuilder helps the pharma & life-sciences industry

Pharma runs on documents that must be traceable: SOPs, batch records, validation protocols, deviation and CAPA reports,
regulatory submissions, labels and quality manuals. The knowledge in them is scattered across PDFs, Word files,
DMS/QMS exports and databases, and every answer has to point back to an approved source. OntologyBuilder turns that
material into a reviewed knowledge graph where every fact carries its source quote, its approver and its history.

| Pharma need | How OntologyBuilder addresses it |
|---|---|
| **Find answers across thousands of SOPs, protocols and specs** | Bulk-ingest PDF, Word, Excel, DITA and e-mail; ask questions and get answers that cite the exact page or topic (`[F#]`) instead of an uncited summary |
| **Audit trail and data integrity (ALCOA+ style)** | Every fact records the source quote, document, reviewer and time; an audit log of every action; a tamper-evident decision ledger; corrections keep history rather than overwrite |
| **"What did we know, and when?"** | Time-aware facts answer "as of" and "what changed" questions — useful for change control, deviation investigations and inspection preparation |
| **No hallucinated facts in regulated content** | The LLM only proposes; each fact must quote its evidence word for word and is checked against the source; a person approves before anything enters the graph |
| **Regulatory references stay linked** | Standards such as **21 CFR Part 11** and **ISO 13485** are recognised and normalised into one node each, so every SOP or topic that cites them is connected |
| **One view of products, sites, materials and suppliers** | Entity resolution merges name variants ("Paracetamol 500 mg Tab" / "Paracetamol Tablets 500mg"); databases (LIMS, ERP, MES via OpenMetadata) map to the same ontology through R2RML |
| **Manufacturing and supply-chain ontologies** | Built-in **IOF Biopharma Manufacturing**, IOF Supply Chain, Maintenance, Production Planning, GS1 and SOSA/SSN (sensor data) packs; or import your own OWL model |
| **Better answers from an existing RAG/chatbot** | Connect the Azure AI Search / OpenSearch index you already have; the graph adds verified facts and related chunks scoped to product and version |
| **Data stays inside your tenant** | Run fully local with Ollama, or on Azure AI Foundry / Bedrock in your own cloud account; SSO via OIDC/SAML; secrets in Key Vault |
| **Agents with governed context** | A read-only MCP server lets AI agents query approved facts only |

**Example uses**

- **Deviation / CAPA investigation:** link a deviation to the equipment, batch, SOP version and earlier CAPAs that mention the same root cause.
- **Inspection readiness:** ask "which SOPs implement 21 CFR Part 11 electronic-signature controls?" and get the list with quotes.
- **Change control impact:** when a supplier or material changes, see every product, specification and procedure connected to it.
- **Tech transfer and onboarding:** give new sites and staff a navigable map of processes, equipment and parameters, with sources.
- **Regulatory intelligence:** ingest guidance documents through RSS/web connectors and track what changed between versions.

**For large multi-site pharma manufacturers (India and global)**

Large drugmakers run many plants that supply India, the US, Europe and WHO-prequalified markets at the same
time, so one product family may sit under several rule books and many document systems. OntologyBuilder is built for
that shape of problem:

| Situation | Where OntologyBuilder fits |
|---|---|
| **Revised Schedule M (WHO-GMP aligned)** — PQS, quality risk management, product quality review, stronger documentation; CDSCO and state regulators now inspect against it | Map each Schedule M clause to the SOPs, PQRs and risk assessments that cover it; ask "which clauses have no linked procedure at plant X?" |
| **USFDA, EU GMP, WHO-PQ and CDSCO at once** | Tag every fact with the market and site it applies to (the same product / version scoping used for documentation); compare requirements across regulators for one product |
| **USFDA Form 483 observations and warning letters** | Ingest past observations (yours and public ones via web/RSS connectors) and link each to the process, equipment and SOP it concerns, so repeat issues show up across sites before an inspection |
| **Many plants, one portfolio** (e.g. formulation, API, injectables, biologics and vaccine units) | One ontology across sites; entity resolution joins the same molecule, material or vendor named differently in each plant's documents |
| **Pharmacovigilance and labelling** | Link product labels, PSURs and safety updates to the products and markets they affect, with "what changed" history |
| **Mixed IT estate** (SAP, LIMS, Veeva/TrackWise-style QMS exports, SharePoint) | Database mapping via OpenMetadata + R2RML, document connectors, and push API bring them into one governed graph |
| **Data residency** | Runs on-prem with local models or in the company's own Azure / AWS region, so formulations and batch data never leave its tenant |

**Pharmacovigilance, medical affairs and market access**

| Process | What OntologyBuilder does |
|---|---|
| **Case intake and signal review** | Extract drug, event, patient-population and outcome facts from ICSRs, literature and call-centre notes; each fact quotes its source, so a reviewer can confirm a drug–event pair before it counts toward a signal |
| **Aggregate reports (PSUR / PBRER, DSUR, RMP)** | Pull approved facts for a product and period with "as of" queries; show what changed since the last report |
| **Literature surveillance** | Scheduled web / RSS connectors bring new publications in; extraction proposes adverse-event facts for review |
| **Label and safety-variation tracking** | Link each label section to the safety finding and market it came from; time-aware facts keep the history of every change |
| **Medical information and MSL Q&A** | Answers cite approved facts (`[F#]`) and their documents; "not covered by the docs" when the graph has no support |
| **Clinical, HEOR, epidemiology, HTA and RWE evidence** | One ontology across these domains; review gaps between them; link study, endpoint, population, comparator and outcome to the dossier claims that use them |

**Ontology governance, as in a large ontology SME review**

| Practice | How it is supported |
|---|---|
| Review and gap analysis of an existing OWL/RDF model | Import the OWL with a preview; **Learn from documents** proposes classes and relations the model is missing; the build monitor reports facts blocked by missing classes |
| SHACL quality gates | Every ontology exports SHACL shapes; extracted facts are checked against classes, properties, datatypes and relation directions before approval |
| Ontology as code, versioned | Each change is a new ontology version with diff and one-click restore; export as Turtle / OKF Markdown to keep in Git |
| Closed-loop SME approval | The LLM proposes, an SME approves or edits with the evidence alongside; every decision is in the audit log and decision ledger |
| Provenance | Quote, document, approver and time on every node and edge; the PROV-O pack is built in |

**Reference architecture:** source systems → ETL / R2RML → knowledge graph → APIs (and SPARQL over databases through
Ontop with the generated R2RML) → RAG with fact citations and hallucination checks → audit-ready answers.

**Standards.** PROV-O, schema.org and the IOF packs ship with OntologyBuilder. Clinical vocabularies such as
SNOMED CT, RxNorm, MedDRA, CDISC and MeSH are not bundled (several need a licence): import the OWL/RDF releases you
are licensed for, or map their codes as entity properties. The graph store is Gremlin (Neptune / Cosmos DB); SPARQL
is available through Ontop on mapped databases or on an RDF export, not on the live graph.

**Before using it on GxP data.** OntologyBuilder is not a validated system. It has no pharma ontology seed of its own yet
(start from the IOF Biopharma pack or import one), and the built-in PII redaction targets Indian identifiers, cards,
phones and e-mails — it does not mask patient or clinical-trial identifiers. Validate it under your CSV/CSA process,
add redaction rules for your data, and keep a person in the review loop for anything used in a GxP decision.

---

## Contents
1. [How it works](#1-how-it-works)
2. [Install with Docker (recommended)](#2-install-with-docker-recommended)
3. [Using the app](#3-using-the-app)
4. [Build automatically from thousands of PDFs](#4-build-automatically-from-thousands-of-pdfs)
5. [Structured databases & OpenMetadata → ontology + R2RML](#5-structured-databases--openmetadata--ontology--r2rml)
6. [Connect an existing RAG chatbot (Azure AI Search / OpenSearch) at scale](#6-connect-an-existing-rag-chatbot-azure-ai-search--opensearch-at-scale)
7. [Run without Docker (developers)](#7-run-without-docker-developers)
8. [Configuration](#8-configuration)
9. [Open ontology library (FIBO, manufacturing …) & your own OWL](#9-open-ontology-library--your-own-owl)
10. [Deploy to the cloud (Azure or AWS)](#10-deploy-to-the-cloud-azure-or-aws)
11. [Troubleshooting](#11-troubleshooting)
12. [Development & tests](#12-development--tests)
13. [License](#13-license)

---

## 1. How it works

```mermaid
flowchart LR
  subgraph You
    UI[Next.js UI :3000]
  end
  UI -->|/api| API[FastAPI :8000]
  API --> PG[(PostgreSQL<br/>documents · review queue · jobs · audit · search)]
  API --> G[(Graph<br/>Gremlin Server / Amazon Neptune)]
  W[Worker] --> PG
  W --> LLM[LLM<br/>Ollama · Bedrock · OpenAI]
  W --> G
  API --> LLM
```

### The pipeline

| # | Step | What happens | Why it matters |
|---|---|---|---|
| 1 | **Ontology** | Pick the classes and relations you care about: start from the BFSI seed, import FIBO or your own OWL model, or let the LLM propose additions from your documents | The LLM extracts only what fits this schema, so the graph stays consistent |
| 2 | **Upload** | PDF, TXT, MD, HTML, CSV, JSON, **DITA** (topics, ditamaps, bookmaps) or a **.zip** documentation package. Text is split into chunks; page numbers or DITA breadcrumbs are kept | Every fact can be traced to a page or topic |
| 3 | **Redact** | PAN, Aadhaar, card numbers, phone numbers and emails are masked **before** the LLM sees anything | Safe to use on regulated data |
| 4 | **Extract** | A background worker asks the LLM for entities and relationships, and the LLM must return JSON that matches the schema | Reliable output, even from 7B local models |
| 5 | **Verify** | Each fact has to quote its evidence word for word, and the quote is checked against the source. Classes, properties, dates, numbers and relation directions are validated against the ontology | Made-up facts are flagged; invalid ones can't be approved |
| 6 | **Resolve** | "HDFC Bank Ltd" = "HDFC Bank Limited" = "HDFC Bank"; "SBI" = "State Bank of India" | One node per real-world thing |
| 7 | **Review** | You see each proposed fact next to its highlighted source text, then approve, edit or reject it. Bulk-approve the clean ones | A person stays in control |
| 8 | **Graph** | Approved facts are written to Neptune, Azure Cosmos DB for Gremlin or Gremlin Server, with provenance (quote, document, approver) on every node and edge | Auditable knowledge |
| 9 | **Use** | Explore the graph visually, ask questions (answers cite facts like `[F3]`), run structured queries, export OWL / SHACL / RDF or an [OKF bundle](#export-as-an-okf-bundle-open-knowledge-format) | Answers you can check |

Every action is written to an **audit log**, and LLM token usage is tracked per task. The **build monitor agent** ([section 3](#build-monitor-agent)) checks every build in the background.

---

## 2. Install with Docker (recommended)

### Prerequisites

| Need | Notes |
|---|---|
| **Docker** | Docker Desktop (Windows / Mac) or Docker Engine + Compose v2 (Linux / WSL) |
| **An LLM** | One of: Ollama on your machine (free, local), Ollama in Docker (NVIDIA GPU), or a Bedrock / OpenAI key |
| ~8 GB RAM | plus a GPU with 8 GB or more of VRAM for good local-model speed (CPU works, slowly) |

### Step 1: get the code
```bash
git clone https://github.com/mahi80/GraphBuilder.git
cd GraphBuilder
cp .env.example .env
```

### Step 2: choose your LLM

**Option A: Ollama already on your machine or in WSL** (the default in `.env.example`)

`ollama serve` keeps running in the foreground, so give it its own terminal and start it **before** any `ollama pull` or `ollama list`. Pasting all the commands at once fails with `could not connect to ollama server`.

```bash
# terminal 1: leave this running
OLLAMA_HOST=0.0.0.0 ollama serve        # 0.0.0.0 so Docker containers can reach it

# terminal 2
ollama list                             # what you already have
ollama pull qwen2.5:7b && ollama pull llama3.1:8b && ollama pull nomic-embed-text
```
If Ollama already runs as a systemd service (`systemctl status ollama`), don't start a second copy. Instead run `sudo systemctl edit ollama`, add `[Service]` and `Environment="OLLAMA_HOST=0.0.0.0"`, then `sudo systemctl restart ollama`.

Keep `GB_OLLAMA_BASE_URL=http://host.docker.internal:11434` in `.env`.

**Option B: Ollama inside Docker** (NVIDIA GPU + NVIDIA Container Toolkit)
```bash
# in .env:  GB_OLLAMA_BASE_URL=http://ollama:11434
docker compose --profile ollama up -d ollama
./scripts/pull-models.sh docker
```

**Option C: Cloud LLM.** In `.env`, comment out block A and fill in block C (Bedrock) or D (OpenAI / Azure).

**The model names in `.env` must match `ollama list` exactly.** A model in `GB_LLM_MODEL_ROUTES` that you haven't pulled (e.g. `llama3.1:8b`) shows up under `missing_models` at `/api/llm`. If you already have other models, use those, for example:
```env
GB_LLM_MODEL_ROUTES=extract=qwen2.5:14b,schema=qwen2.5:14b,nlquery=qwen2.5:7b,chat=mistral:latest
```

### Step 3: start
```bash
docker compose up -d --build              # add --profile ollama if you chose Option B
docker compose ps                         # all services should be "running" / "healthy"
```

| Open | URL |
|---|---|
| App | http://localhost:3000 (sign in: **demo / demo**) |
| API docs (Swagger) | http://localhost:8000/api/docs |
| LLM status (after signing in) | http://localhost:3000/api/llm (`"reachable": true`, `"missing_models": []`) |
| Health (no login needed) | http://localhost:3000/api/health |

Port already in use (`address already in use`)? Pick other host ports: `API_PORT=8010 WEB_PORT=3001 docker compose up -d`, or put them in `.env`. The UI reaches the API inside Docker, so nothing else needs changing.

Everything except `/api/health` needs a login. Sign in with **demo / demo**, and change it in `.env` (`GB_LOCAL_USERS`, `GB_SECRET_KEY`) before sharing the app with anyone.

### Everyday commands
| Task | Command |
|---|---|
| Stop (keeps data) | `docker compose down` |
| Start again | `docker compose up -d` |
| Logs | `docker compose logs -f api worker` |
| Update to the latest code | `git pull && docker compose up -d --build` |
| Wipe all data | `docker compose down -v` |

Data lives in Docker volumes: `pgdata` (Postgres) and `graphdata` (graph). The local Gremlin graph is saved to disk on a clean `docker compose down/stop`. For production durability use Amazon Neptune ([section 10](#10-deploy-to-the-cloud-azure-or-aws)).

---

## 3. Using the app

| Screen | What you do |
|---|---|
| **Login** | Sign in (demo / demo by default). Sessions use an httpOnly cookie; **Sign out** is top right |
| **Step tracker** | The bar under the header lights up as you go: Ontology → Documents → Review → Graph → Ask, and highlights the next step |
| **Home** | Create a workspace (for example `kyc-pilot`) and choose **seed: bfsi** or an empty ontology. Workspaces are isolated from each other |
| **Ingest** | Drop files or paste text, then **Extract**. Watch the job progress. The LLM box shows which model handles each task and warns if one isn't pulled |
| **AI Search** | Turn existing Azure AI Search / OpenSearch indexes into a graph in four steps: connect, sync (live progress: chunks read, speed, time left), build (size, dedup savings and LLM hours first, then pilot / latest / all versions) and push & test (chatbot context tester). See [section 6](#6-connect-an-existing-rag-chatbot-azure-ai-search--opensearch-at-scale) |
| **Data** | Connect a database or OpenMetadata catalogue, map tables to classes, generate W3C R2RML and load the rows. See [section 5](#5-structured-databases--openmetadata--ontology--r2rml) |
| **Review** | Proposed facts with confidence bars. ✓ verified = the quote was found in the source. Click a row (or move with `j`/`k`) to see the highlighted source text. Approve with ✓ or `a`, reject with ✗ or `r`, select with `x`, edit with `e`. **Select clean** picks every verified, error-free fact for bulk approval. Notifications confirm each action |
| **Ontology** | View classes and relations; **Import** FIBO / OWL / JSON-LD (preview first); **Learn from documents** to get suggested additions; edit the JSON; export OWL, SHACL or an OKF bundle (optionally for one product/version); version history |
| **Graph** | Three modes. **Explore**: search, toggle classes, hover to highlight neighbours, double-click to expand, click a node or edge for its provenance, ask structured questions ("Which regulator regulates HDFC Bank?"). **Overview**: one dot per class and one line per relation type, with counts; instant at any graph size. **Large view**: WebGL (sigma.js) for up to 100k nodes; only names and classes load, properties and provenance load when you click a node |
| **Ask** | Click a suggested question (built from your graph) or type your own. Every claim cites `[F#]`; hover a citation for the source quote. The subgraph used for the answer is drawn on the right |
| **Monitor** | Problems the build monitor found, newest and most severe first: what went wrong, the likely cause (written by the LLM), the suggested fix, and any automatic fix already applied. One-click actions (restore ontology version, resume auto-approve). The tab shows a red badge, and new problems pop up wherever you are in the app |
| **Audit** | Who did what and when, plus LLM calls and tokens per task |

### Export as an OKF bundle (Open Knowledge Format)

[OKF v0.2](https://github.com/GoogleCloudPlatform/knowledge-catalog/blob/main/okf/SPEC.md) is a plain-Markdown format agents can read with no graph database: a folder of
`.md` files with YAML frontmatter. OntologyBuilder writes one page per class, per relation type and per reviewed entity:

```
index.md                      okf_version: "0.2"
log.md                        review history (audit trail), newest first
ontology/classes/Part.md      type: Ontology Class   — parent, schema table, allowed relations, entity count
ontology/relations/usedBy.md  type: Ontology Relation — domain, range, inverse
entities/Part/graphics-loader.md   type: Part — properties, relations, evidence quotes with footnotes
```

- **Typed relations.** OKF links carry no type, so each entity also lists
  `relations: [{relation, direction, target, confidence}]` in its frontmatter. The edge type is kept, and the body
  still has ordinary links for people and link-graph tools.
- **Provenance.** `sources:` points at the chatbot's own chunk URL (title = breadcrumb). Each evidence quote has a
  `[^source-id]` footnote. `verified:` shows who approved the fact (`human:<reviewer>`).
- **Scope.** `applies_to:` lists every product/version the fact was found in. Pass a product and/or version to
  export only that slice; sources outside it are left out.

```bash
# UI: Ontology → Export → OKF bundle: pick a product / version (or all), check the summary, Download .zip
curl -o plm-4-2-okf.zip "$GB/api/workspaces/plm/export/okf?product=Acme%20PLM&version=4.2"
python -m graphbuilder.cli export --ws plm --format okf --product "Acme PLM" --version 4.2 -o plm-okf/   # or -o x.zip
```

The CLI checks the bundle against OKF §11 conformance (every page has a `type`) and reports any `/link` that doesn't resolve.

### Build monitor agent

The monitor runs inside the worker every minute (`GB_MONITOR_INTERVAL_S`) and on demand (**Monitor → Run checks now**). Each cycle it **observes** jobs, documents, facts, LLM calls and ontology versions, **detects** problems, **diagnoses** new ones with the LLM, **fixes** what is safe to fix, and **notifies** you (UI, plus an optional Slack/Teams webhook). Alerts are de-duplicated and close themselves once the problem clears. Every action is audited as `agent:monitor`.

| It detects | Example | What it does |
|---|---|---|
| Failed jobs | "extract_document failed: cannot reach Ollama" | Explains the cause (endpoint down, model not pulled, bad key, rate limit, invalid JSON, timeout, scanned PDF); **retries once automatically** if the error is transient |
| Stalled jobs | No progress for 15+ minutes | **Requeues** the job |
| LLM outages | 60% of calls failed in 30 min; Ollama unreachable; routed model not pulled | Critical alert naming the failing task and model |
| Hallucination spike | 40% of new facts quote evidence that isn't in the source | **Pauses auto-approve** for the workspace until you resume it |
| Ontology gaps | "unknown class 'Handler' (23 facts blocked)"; "'offers' domain is FinancialInstitution but documents use Regulator" | Tells you exactly which class or relation to add or widen |
| Accidental ontology replace | "v7 has 13 classes, down from 995 in v6" | One-click **Restore v6** |
| Zero-yield documents | "12 documents produced no facts" | Suggests a library pack or Learn from documents |
| No consensus in ontology learning | All proposals below min support | Suggests more rounds, lower min support, or a stronger `schema` model |
| Review backlog, slow extraction | 2,000 facts pending; 95 s per chunk | Practical tuning advice |

**Try it:** create a workspace with seed `bfsi`, then paste this in Ingest:
```
HDFC Bank Ltd is a private sector bank headquartered in Mumbai. HDFC Bank is regulated by the Reserve Bank of India (RBI). HDFC Bank offers the Regalia Credit Card. The RBI issued the Master Direction on Credit Cards on 2022-04-21, which applies to HDFC Bank.
```
Then Review → Select clean → Approve, and in Ask: *"Who regulates HDFC Bank?"*

---

## 4. Build automatically from thousands of PDFs

OntologyBuilder can turn a large document collection into a FIBO-style ontology and a populated graph with no clicking per document. People only review the uncertain facts.

```mermaid
flowchart LR
  F[Folder of PDFs] --> I[1 · Ingest<br/>parse · redact · chunk]
  I --> L[2 · Learn ontology<br/>N rounds over stratified samples<br/>→ consensus classes & relations]
  L --> X[3 · Extract<br/>all documents, parallel workers]
  X --> A{4 · Verified evidence<br/>+ valid + conf ≥ threshold?}
  A -->|yes| G[(Graph)]
  A -->|no| R[Review queue] --> G
```

**How the ontology is learned (like FIBO, but from your own documents):**

| Step | What happens |
|---|---|
| Stratified sampling | Chunks are picked from as many different documents as possible, not just the first few |
| Independent rounds | Each round (default 10) shows the LLM a different sample plus the current ontology and asks for the *minimal* new classes and relations |
| Consolidation | Near-duplicate names are merged ("CreditCard" / "CreditCardProduct") |
| Term reconciliation | Across sources (e.g. one index per product), spelling variants of one concept form a *term family*: case / separators / plurals ("BOMLine" = "BomLines"), a glossary ("ECO" = "Engineering change order"), embedding or string similarity, optional LLM check. One canonical name, the rest become aliases; a variant of an existing class adds an alias instead of a duplicate. Each merge shows its reason, score and the sources it was seen in; reviewers accept, rename or split families. See [term reconciliation](docs/features/term-reconciliation.md) |
| Consensus | Only classes and relations proposed in at least `min_support` rounds survive. Relation domain and range are decided by majority vote; one-off ideas are dropped |
| Result | A new ontology version, applied automatically or kept for review. You can diff it against the previous version |

Start from the `bfsi` seed (or an imported FIBO module) so the learned classes extend a solid base. Leave out the seed to learn from scratch.

### Step by step (Docker)

```bash
# 1. put your documents in the inbox (sub-folders are fine; DITA maps + topics are detected automatically)
mkdir -p data/inbox/loans && cp /path/to/pdfs/*.pdf data/inbox/loans/

# 2. start the stack with several workers
docker compose up -d --build --scale worker=2

# 3. pilot first: 50 documents, to tune the ontology and threshold
mkdir -p data/inbox/pilot && ls data/inbox/loans/*.pdf | head -50 | xargs -I{} cp {} data/inbox/pilot/
docker compose exec api python -m graphbuilder.cli autobuild /data/inbox/pilot --ws pilot --seed bfsi --rounds 10 --auto-approve 0.9
docker compose exec api python -m graphbuilder.cli status --ws pilot --watch

# 4. check the pilot in the UI: Ontology (learned classes), Review (what was NOT auto-approved),
#    and spot-check auto-approved facts:
#    GET /api/workspaces/pilot/candidates?status=approved&reviewer=system:auto&sample=true&limit=50

# 5. full run (the ontology is learned again over the whole corpus; or use --no-induce to reuse it)
docker compose exec api python -m graphbuilder.cli autobuild /data/inbox/loans --ws loans --seed bfsi --rounds 15 --min-support 3 --auto-approve 0.9

# 6. follow progress, review the leftovers in the UI, then export
docker compose exec api python -m graphbuilder.cli status --ws loans --watch
docker compose exec -T api python -m graphbuilder.cli export --ws loans --format ttl > loans.ttl
```

You can do the same from the UI: **Ingest → Bulk auto-build**, pick the inbox folder, then **Start**. The panel shows progress, the review backlog and an ETA.

Without Docker, use the same commands with a normal path: `python -m graphbuilder.cli autobuild ./pdfs --ws loans --seed bfsi`.

### CLI reference

| Command | Purpose |
|---|---|
| `autobuild <folder> --ws X [--seed bfsi] [--rounds 10] [--min-support 2] [--auto-approve 0.9] [--no-induce]` | Everything in one go |
| `ingest <folder> --ws X [--extract]` | Parse and store only (duplicates are skipped by file hash; corrupt files are reported) |
| `induce --ws X --rounds 12 --min-support 3 [--apply]` | Learn ontology additions; without `--apply` it prints them for review |
| `induce … [--glossary FILE] [--similarity-threshold 0.9] [--no-reconcile]` | Term reconciliation options (also on `autobuild`); prints the term families |
| `extract --ws X [--auto-approve 0.9]` | Queue extraction for every ingested, not-yet-extracted document |
| `status --ws X [--watch]` | Documents, review backlog, measured seconds per chunk, ETA |
| `export --ws X --format ttl\|json -o file` | Export the graph with provenance |

### Choosing the auto-approve threshold

| Threshold | Effect |
|---|---|
| empty / off | A person reviews every fact. Safest; fine for under ~50 documents |
| `0.95` | Only very clear, verified facts are committed. A good start for regulated data |
| `0.9` | Most clean facts are committed automatically; a person handles the rest |
| below `0.85` | Not recommended with 7–8B local models |

Facts are never auto-approved if their evidence wasn't found word for word in the source or if they break the ontology. Spot-check a random sample of auto-approved facts (`sample=true`) for every batch.

### How long will it take?

These are rough figures; `status` reports the real measured speed. Assumes about 25 chunks per 20-page PDF at `GB_CHUNK_SIZE=1500`.

| Setup | Time per chunk | 1,000 PDFs (~25k chunks) |
|---|---|---|
| RTX 4080 12 GB, qwen2.5:7b | ~8–12 s | ~2.5–3.5 days |
| RTX 4080 12 GB, qwen2.5:14b | ~20–30 s | ~6–9 days |
| Bedrock / OpenAI, 4–8 workers | ~4–8 s each, in parallel | ~4–10 hours |

Ways to speed it up:
- Use qwen2.5:7b for `extract`.
- Raise `GB_CHUNK_SIZE` to 3000 (with `GB_OLLAMA_NUM_CTX=12288`), which halves the number of calls.
- Set `OLLAMA_NUM_PARALLEL=2` with `--scale worker=2`.
- Drop irrelevant documents before ingesting.
- Use a cloud LLM for the big run and local models for day-to-day work.

---

### DITA documentation (structured product documentation)

Upload a **.zip** of a documentation set on the Ingest tab, or drop the folder into `data/inbox/` and use Bulk auto-build or the CLI.

| DITA feature | How OntologyBuilder uses it |
|---|---|
| ditamap / bookmap (incl. sub-maps) | Each **top-level map becomes one document**; topics referenced by a map aren't ingested twice |
| Topic hierarchy | Every topic starts with a breadcrumb, e.g. `[Acme PLM Administration > Workflows > Creating a workflow template]  (task)`, so facts keep their place in the docs |
| `conref`, `conkeyref`, `keyref` / `keydef` | Reused content and product-name keys are resolved |
| `<task>` | Steps are numbered (`Step 2: Choose File > New Root Template.`) |
| `<reference>` tables (`simpletable`, `table`, `properties`) | Rendered row by row (`set-status \| Action handler \| Applies a release status`) |
| `<glossentry>` | Treated as curated definitions; strong evidence for ontology classes during learning |
| `prodname`, `vrm` version, `audience`, `othermeta` | Recorded as document metadata |
| Draft comments, index terms, external links | Skipped |

XML is parsed with **defusedxml**, so external entities and DTD fetches are blocked, and zip extraction is protected against path traversal and zip bombs.

**Recommended PLM setup**: a frontier model learns the ontology and a local model does the bulk extraction:
```env
GB_LLM_PROVIDER=ollama
GB_LLM_MODEL_ROUTES=schema=foundry:gpt-ontology-prod,nlquery=foundry:gpt-ontology-prod,extract=ollama:qwen2.5:14b,chat=ollama:mistral:latest
```
```bash
python -m graphbuilder.cli autobuild data/inbox/plm-docs --ws plm-4-2 --library iof-core --rounds 15 --auto-approve 0.9
```
Check with your security team before sending internal documentation to an external model API. Foundry, Bedrock or local models keep the data inside your tenant.

---

## 5. Structured databases & OpenMetadata → ontology + R2RML

Documents are only half of most knowledge graphs; the rest sits in databases. The **Data** tab (and the `structured` CLI) turns a database schema into ontology classes and a **W3C R2RML** mapping, so table rows become graph nodes next to the facts extracted from PDFs.

```
database / OpenMetadata ─▶ proposed mapping ─▶ you review ─┬─▶ R2RML mapping.ttl (Ontop, Morph-KGC, RMLMapper)
 (schema, keys, glossary,   (classes, properties,          ├─▶ ontology.ttl (OWL additions)
  PII tags)                  FK relations)                 ├─▶ rows → graph (Gremlin / Neptune) + provenance
                                                           └─▶ data.nt (N-Triples for the Neptune bulk loader)
```

**How tables are mapped**

| Source | Becomes | Rule |
|---|---|---|
| Table | Class | 1) a **glossary term** attached in OpenMetadata, 2) a class with a matching name/label, 3) a new class (`loans` → `Loan`). **🤖 Suggest classes** asks the LLM to place the new ones under existing classes (e.g. `Loan` under FIBO's `LoanContract`) |
| Column | Data property | Reuses an existing (inherited) property of the class when the name matches; type from SQL (`NUMERIC(12,2)` → float, `DATE` → date) |
| Primary key | Subject IRI | `{base_iri}/loans/{loan_id}`. Integer surrogate keys only appear in the IRI, not as properties |
| Foreign key | Relation | `accounts.customer_id → customers` becomes `Account hasCustomer Customer` |
| Column tagged `PII.*` / `Sensitive` / `Personal` in OpenMetadata | Excluded | Shown with 🔒; include it deliberately if you need it |
| Name / title column | Node label | Chosen automatically; change it in the table header |

Every column, class name, datatype and relation can be edited before anything is written. Edits are checked against the introspected schema, so a mapping can only reference real tables and columns.

**Connections and secrets.** Database passwords and OpenMetadata tokens are **never stored** in OntologyBuilder's database. Define named connections in `.env`:
```env
GB_SOURCES={"core-banking": "postgresql+psycopg://reader:secret@db.internal/bank", "plm": "mssql+pyodbc://…"}
GB_OPENMETADATA_URL=http://openmetadata:8585
GB_OPENMETADATA_TOKEN=<ingestion-bot JWT>      # OpenMetadata: Settings → Bots → ingestion-bot
```
Pick the connection by name in the UI. A password-less URL (SQLite, IAM / Kerberos auth) can be typed directly; a URL with a password is used once for introspection and is not saved. Use a **read-only** database user. Drivers: PostgreSQL is included; add `pymysql`, `pyodbc` or `oracledb` to the image for MySQL, SQL Server or Oracle.

**Step by step (UI)**
1. **Data** tab → *Database* (or *OpenMetadata* + the `databaseSchema` FQN, e.g. `mysql_prod.bank.core`) → **Read schema & propose mapping**.
2. Expand each table; fix class names (autocomplete lists your ontology), properties and relations. Optionally **🤖 Suggest classes**. **Save mapping**.
3. **⬇ R2RML mapping** and **⬇ Ontology** to use the files elsewhere, or
4. **① Add to ontology** (creates a new ontology version) → **② Load rows into graph**. Re-running a load is idempotent: node ids are derived from the primary key.

**CLI**
```bash
python -m graphbuilder.cli structured introspect --ws bank --name core --source core-banking [--schema public] [--llm]
python -m graphbuilder.cli structured introspect --ws bank --name core --om-schema mysql_prod.bank.core --source core-banking
python -m graphbuilder.cli structured list   --ws bank
python -m graphbuilder.cli structured export <id> --ws bank -o out/     # out/mapping.ttl, ontology.ttl, mapping.json
python -m graphbuilder.cli structured apply  <id> --ws bank
python -m graphbuilder.cli structured load   <id> --ws bank              # rows -> graph
python -m graphbuilder.cli structured load   <id> --ws bank --nt bank.nt # N-Triples for Neptune's bulk loader (S3)
```

**Using the R2RML file with other tools**
```bash
# Virtual knowledge graph: SPARQL over the live database, no copy
ontop endpoint -m out/mapping.ttl -t out/ontology.ttl -p db.properties
# Materialize to RDF
printf '[CONFIGURATION]\noutput_format=N-TRIPLES\n[DB]\nmappings=out/mapping.ttl\ndb_url=postgresql://reader@db/bank\n' > morph.ini
python -m morph_kgc morph.ini
```
The test suite runs the generated R2RML through **Morph-KGC** and checks it yields exactly the same triples as OntologyBuilder's own loader.

**Limits.** One subject per row (no row-splitting or SQL views in the mapping yet; create a database view and map that). Composite foreign keys are supported; many-to-many join tables become a class with two relations. OpenMetadata lineage and data-quality results are not imported.

---

## 6. Connect an existing RAG chatbot (Azure AI Search / OpenSearch) at scale

Already have a RAG chatbot over chunked docs, with `chunk_id`, `parent_id`, URL, breadcrumb, product and version on each chunk? OntologyBuilder **reads those indexes directly**, keeps **your chunk ids**, builds a governed graph from them, and gives the chatbot one extra API call that returns verified facts and related chunks. The chatbot, its index and its embeddings stay as they are.

```
 50–100+ AI Search / OpenSearch indexes ──stream (chunk_id, url, breadcrumb, product, version)──▶ OntologyBuilder
   (your vectors stay where they are)          dedup across versions · resumable batch · PII masked
                                                         │ extraction (vLLM on Azure GPUs / Azure OpenAI / Bedrock)
                                                         ▼ review + auto-approve
                                   one graph per product (Cosmos DB Gremlin / Neptune / Gremlin Server)

 chatbot ── POST /graph/context {question, chunk_ids, product, version} ──▶ OntologyBuilder
        ◀── verified facts [F1..] (+ products/versions each applies to) · related chunk ids · prompt block
```

**How a question is answered** (e.g. *"How do I load 3D graphics for Acme CAD in Acme PLM?"*)

| Step | What happens |
|---|---|
| 1. Index search | Hybrid search on **your existing index**: BM25 + **your own embeddings** (+ semantic ranker), filtered by product/version |
| 2. Entity search | Entities named in the question: BM25 + exact name/alias + fuzzy + vector, fused with **RRF** (in Postgres, or in Azure AI Search at large scale) |
| 3. Graph walk | From the entities in the hit chunks and the question, 1–2 hops: prerequisites, settings, applies-to products/versions |
| 4. Fuse | Chunks found by the index and chunks that support graph facts are merged with RRF; chunks found by both rank highest |
| 5. Return | Facts with the products/versions they're documented for, chunk refs (**your** index + chunk id + URL + breadcrumb), a ready-to-paste prompt block |

**In the app:** the **AI Search** tab walks through four steps, each with its own status: **1 Connect indexes** (what's configured in `rag-sources.yaml` and which graph each feeds), **2 Sync chunks** (per index or all; live progress with chunks read, speed and time left; picks up new, changed and deleted chunks; resumes after a reload), **3 Build the graph** (size, dedup savings and estimated LLM hours before any model runs; pilot / latest / all versions; live extraction progress and review backlog), **4 Push & test retrieval** (graph store, push entities to AI Search when entity search runs there, and a **chatbot context tester** showing the facts and fused chunks your chatbot would receive).

**Setup**
1. Copy `config/rag-sources.example.yaml` to `config/rag-sources.yaml`. List your indexes: field names, product, version, which workspace (graph) each goes to, and `vector_field` to reuse your embeddings at query time. Azure AI Search, Amazon OpenSearch (managed or Serverless, SigV4) and JSONL exports from any other vector store are supported.
2. Pick a profile, e.g. `./scripts/use-profile.sh azure-cosmos-enterprise`.
3. Create one workspace with the reviewed PLM ontology (`ontology_from:` copies it to every workspace the import creates).

**Index metadata → graph (no LLM).** Documentation indexes built from DITA / PDF / HTML usually carry structured
fields on every chunk (application, task environment, command context, product, topic type and id). Map them once
in `rag-sources.yaml` and the sync builds that part of the graph directly, for all indexes with the same schema
(full example: [`config/rag-sources.techdocs.example.yaml`](config/rag-sources.techdocs.example.yaml)):

```yaml
fields: {id: chunk_id, text: content, parent: parents, url: url, title: title,
         breadcrumb: [book_title, chapter_title, title], product: product, version: version}
metadata:
  entities:                       # every value of the field becomes an entity of that class
    - {field: application, class: Application}
    - {field: taskEnvironment, class: TaskEnvironment}
    - {field: command_context, class: Command}
    - {field: product, class: Product}
  topic: {id: parents, name: title, type: topic_type}   # one Task / Concept / Reference node per topic
  relations:                      # fields on the same chunk -> relations
    - {from: command_context, relation: availableIn, to: application}
    - {from: topic, relation: usesCommand, to: command_context}
  prompt: [application, taskEnvironment, command_context]   # also shown to the LLM as context
  skip_if: {access: [internal]}
```

| What happens | Detail |
|---|---|
| Ontology | Missing classes and relations are added to the workspace ontology automatically (one new version); a relation name already used with a different meaning is rejected with a hint |
| Facts | Entities and relations are approved as `process:metadata` (or wait for review with `review: true`), with the chunk and the field value as evidence |
| Topics | All chunks of a topic (same `parents` id) share one node; facts cite every chunk they appear in |
| Scope | Each chunk records a mention, so product/version filters, chunk retrieval and OKF scope work as for LLM facts |
| Re-sync | Known entities and relations only get new mentions: no duplicates |
| LLM extraction | Optional, for what the metadata doesn't hold (prerequisites, settings, steps, errors); the extractor sees a `Metadata:` line and reuses the existing names |

The AI Search tab shows the mapping per index (step 1) and the metadata facts added by each sync (step 2).

**Titles first, text as fallback.** Users name things the way the documentation titles them, so `book_title`,
`chapter_title` and `title` become `Book` → `Chapter` → topic nodes (`scope: book_id` keeps "Installation" in two
books apart). Where the metadata fields are empty (some indexes, for example), `content:` adds entities from the chunk
text without an LLM:

```yaml
metadata:
  entities:
    - {field: book_title, class: Book, scope: book_id}
    - {field: chapter_title, class: Chapter, scope: book_id}
  topic: {id: topic_id, name: title, type: topic_type}
  relations:
    - {from: topic, relation: inChapter, to: chapter_title}
    - {from: chapter_title, relation: inBook, to: book_title}
  content: {when: always}         # or no_metadata
seed_tiers:                       # question -> graph seeds: titles first, content terms only if titles match < k
  - [Task, Concept, Reference, Topic, Chapter, Book]
  - [Standard, MenuPath, Term, UIElement, Command, Application, TaskEnvironment]
```

| From the text | Example | Graph |
|---|---|---|
| Standards | "CFR 21 Part 11", "ISO 13485:2016" | `Standard` 21 CFR Part 11, ISO 13485 (normalised, one node each) |
| DITA markup left in the chunk | `<menucascade>`, `<keyword>`, `<uicontrol>` | `MenuPath` Administration > Documents > Workflow, `Term`, `UIElement` (generic buttons ignored) |
| Cross-reference link text | "see  Document workflow configuration ." | `Topic refersTo Topic`, resolved by title after the sync; ambiguous titles are skipped |

Topics link to these with `mentions`, so two topics citing 21 CFR Part 11 are two hops apart even when no metadata
connects them. The query never becomes free-form Gremlin: the question is matched to entity names tier by tier,
and only the matched ids go into the fixed, parameterized 1–2 hop traversal.



**Preflight before importing.** `python -m graphbuilder.cli rag preflight --all` (or **Check** per index in the AI Search
tab) reads each index definition and a few documents and reports, without importing anything:

| Check | Catches |
|---|---|
| fields | mapped fields missing from the index, or not retrievable |
| key / paging | `fields.id` isn't the index key; the `order_by` field (e.g. `chunk_id`) isn't sortable + filterable, so imports would stop at 100,000 chunks |
| vectors | `vector_field` missing or not a vector field (dimensions shown) |
| records | samples without an id or text |
| metadata / topics | values that look like lists in a plain string (suggests `split:`), empty fields, unmapped topic types |
| skip_if | the values actually present (e.g. `access`) and how many samples the rule would skip |
| ontology | the classes and relations the mapping would add, or a relation-name clash |

It ends with a preview of the graph facts the metadata would create and exits non-zero if any index fails, so it
can gate a pipeline. Reading the index definition needs an admin key or *Search Service Contributor*; with a query key
the paging check runs as a real query instead.

**Profile before building.** `python -m graphbuilder.cli rag profile --all --csv profile.csv` (or
`GET /api/rag/profile?workspace=alm`) reads the true chunk count and a sample of each index (text and mapped
fields, never vectors) and writes nothing:

| Column | Tells you |
|---|---|
| chunks, chunks per topic, books / chapters | Real size and structure |
| field fill rates | Which products have application / command metadata and which need `content:` (some indexes: empty) |
| standards, markup, cross-references per chunk | How rich the text-based graph will be |
| encoding issues | Chunks with broken UTF-8 (bullets as `â€¢`) |
| shared text | Share of a version's chunks identical to another version of the product (deduplication) |
| estimated nodes, edges, Cosmos RU and GB, sync hours | Sizing for Cosmos throughput and the build window (read rate is measured) |

Problems are listed per index and the command exits non-zero if an index can't be read. JSON-list strings in
metadata (`command_context: "[]"`, `'["Sketch", "Extrude"]'`) are parsed as lists, so `"[]"` counts as empty.

**Batch build (per index; safe to stop and re-run)**
```bash
python -m graphbuilder.cli rag list
python -m graphbuilder.cli rag sync plm-4-2-docs --limit 2000        # pilot: first 2,000 chunks
python -m graphbuilder.cli rag estimate --ws plm --workers 8         # real chunks, dedup saving, tokens, hours
python -m graphbuilder.cli rag extract --ws plm --latest --max-chunks 2000 --auto-approve 0.9
python -m graphbuilder.cli status --ws plm                           # review backlog, ETA
python -m graphbuilder.cli rag sync --all                            # then everything (no LLM calls)
python -m graphbuilder.cli rag extract --ws plm --latest             # latest version first; older ones add only changed text
python -m graphbuilder.cli rebuild-graph --ws plm                    # (re)write approved facts to Cosmos in parallel
python -m graphbuilder.cli rag index-entities --ws plm               # entity index -> Azure AI Search (large scale)
```
Workers do the extraction: `docker compose up -d --scale worker=8` (or more Container Apps worker replicas). Every step is resumable: synced chunks are skipped unless their text changed, extracted chunks are recorded, and re-running a job continues where it stopped.

**Retrieval only (no generation).** One call returns the chunks that best match a question, from the right
product / version index and the graph, grouped by parent topic. No LLM writes anything:
```bash
python -m graphbuilder.cli rag retrieve -q "how do I create a hole in Acme MCAD 2027" --k 8
curl -X POST $GB/api/rag/retrieve -d '{"question": "how do I create a hole", "product": "Acme MCAD"}'
```
| Step | What happens |
|---|---|
| Scope | `product` / `version` from the request, or detected in the question (catalog products, `aliases:`, versions). No version → latest; a version that isn't indexed → nearest older. Comparisons and cross-product questions search up to 3 indexes. No product and several in the catalog → `ambiguous` with the choices. `GET /api/rag/scope?question=…` shows the decision |
| Search | Hybrid search per index: BM25 + the index's **own** vectors (`vector_field`, prefiltered by scope) + semantic ranker (`semantic_config`). The question is embedded with `GB_EMBEDDING_MODEL` (same model as the index) unless the index has a vectorizer. `query_filter:` (e.g. `access ne 'internal'`) is added to every query; `skip_if` values are dropped as well |
| Graph | Graph context with the hit chunk ids, strict scope: facts plus the chunks that support them |
| Fuse | Weighted RRF of index and graph order (`GB_FUSION_INDEX_WEIGHT`, `GB_FUSION_GRAPH_WEIGHT`) |
| Group | One result per parent topic (`parents`); siblings fetched and ordered by `chunk_id`; hit ± `window` neighbours, or the whole topic if it has ≤ `whole_topic_max` chunks; at most `max_per_book` results per book. If `parents` isn't filterable in the index, OntologyBuilder's own parent → chunk map is used |

| Judge (optional) | One reranker scores index **and** graph chunks against the question on one scale, then decides the order: `rerank: semantic` (Azure semantic ranker over the merged chunk ids, 0–4) or `rerank: cohere` (any `/rerank` endpoint in `GB_RERANK_URL` / `GB_RERANK_MODEL`: Cohere Rerank, a Cohere deployment in Microsoft Foundry, or bge-reranker on vLLM). Default `GB_RETRIEVE_RERANK=auto`: Cohere as soon as `GB_RERANK_URL` + `GB_RERANK_MODEL` are set, otherwise off; top `GB_RETRIEVE_RERANK_CANDIDATES` (50) merged chunks are judged; if the reranker fails the fused order is kept |

Every response has `stats.compare`: for chunks found by the Azure index only, the graph only, or both, how many were
candidates, how many made the results and their average reranker score. That is the per-question answer to "which side
found the better chunks"; `rag eval --retrieve --compare --file eval.jsonl` gives the same over a question set (index only
vs fused vs fused + semantic vs fused + Cohere: recall, MRR, topic recall, latency). For internal documentation use a
Cohere model deployed in your own tenant (Foundry), not the public Cohere API.

**Cohere Rerank on Azure AI Foundry as the judge (recommended).** `GB_RETRIEVE_RERANK=auto` (default) uses Cohere as
soon as a reranker is configured:
1. Foundry portal → model catalog → **Cohere Rerank v3.5** → Deploy (serverless API) → copy the **Target URL** and **key**.
   Pick a region your data-residency rules allow; the model is offered in a limited set of regions.
2. Settings (Terraform: `rerank_url`, `rerank_model`, `rerank_api_key`; the key goes to Key Vault and reaches the apps
   through the managed identity):
   `GB_RERANK_URL=https://<deployment>.<region>.models.ai.azure.com` (OntologyBuilder calls `/v2/rerank`),
   `GB_RERANK_MODEL=cohere-rerank-v3.5`, `GB_RERANK_API_KEY` from Key Vault.
3. Check: `rag retrieve -q "…" --rerank cohere` shows `rerank` scores; `rag eval --retrieve --compare` shows what it adds.

If the reranker is unreachable the fused order is returned with a note, so retrieval keeps working.

**Calling it from your retrieval service (API contract).** Your pipeline already sends query, product, version, top k and
extra filters; the same fields work here (`query`/`question`, `top_k`/`k`):
```json
POST /api/rag/retrieve            (Entra token of the calling service; app role viewer)
{"query": "how do I create a hole", "product": "Acme MCAD", "version": "2027", "top_k": 8,
 "filters": {"lang": "en", "access": ["public", "customer"], "application/any": ["Part"]},
 "filter": "topic_type ne 'reference'",
 "use_graph": true, "rerank": "cohere", "include_text": true}
```
`filters` become escaped OData clauses (a list matches any value; `field/any` for collection fields); `filter` is a raw
OData expression for anything else and must be balanced. Both are ANDed with the product / version scope, so they can
narrow but never widen what is searched. The same call works in every environment (dev, int, uat, preprod, prod):
point the service at that environment's OntologyBuilder URL.

Each result: `rank`, `score`, `fused_score`, `rerank_score`, `reasons` (`index`, `graph`), `index`, `product`, `version`, `parent_id`, `chunk_ids`,
`hit_chunk_ids`, `breadcrumb`, `title`, `url`, `text`, `facts`. The AI Search tab has a **Retrieval tester** for the same
call. Measure it with `rag eval --retrieve --file eval.jsonl --k 8` (chunk and parent-topic recall / MRR, latency;
`--no-graph` for the index-only baseline). Every `rag eval` mode now also reports parent-level recall and MRR.

**Calling it from your chatbot**
```python
import httpx
gb = httpx.Client(base_url="https://graphbuilder.internal/api", headers={"Authorization": f"Bearer {token}"})

hits = my_search(question, product="Acme PLM", version="4.2")           # your existing retrieval
ctx = gb.post("/workspaces/plm/graph/context", json={
    "question": question, "chunk_ids": [f"plm-4-2-docs:{h.id}" for h in hits],
    "product": "Acme PLM", "version": "4.2"}).json()
extra = fetch_chunks_by_id([c["chunk_id"] for c in ctx["chunks"]])       # graph found these too
prompt = f"{ctx['prompt']}\n\nDocumentation:\n{render(hits + extra)}\n\nQuestion: {question}"
```
**Tuning the chunk ranking.** Index hits and graph-supporting chunks are fused with weighted RRF (`GB_FUSION_INDEX_WEIGHT`, `GB_FUSION_GRAPH_WEIGHT`, or `index_weight` / `graph_weight` per request). Optionally a cross-encoder reranks the fused top 30: set `GB_RERANK_URL` + `GB_RERANK_MODEL` to any `/rerank` endpoint (vLLM serving e.g. `BAAI/bge-reranker-v2-m3` on your GPUs, Cohere, or a rerank model in Microsoft Foundry); if it is down, the fused order is used. Measure instead of guessing: put 100–200 real questions with the chunks a correct answer needs in a JSONL file and run
```bash
python -m graphbuilder.cli rag eval --ws plm --file eval.jsonl --k 8
# mode            recall@k     MRR   nDCG@k
# index / graph / fused / fused+rerank / fused g=0.3 … g=2.0      <- best
```
then set `GB_FUSION_GRAPH_WEIGHT` to the best value (`POST /api/workspaces/{ws}/rag/eval` does the same).

Cross-product questions (Acme CAD ↔ Acme PLM): `POST /api/rag/context {"workspaces": ["cad", "plm"], "question": ...}` fans out over both graphs and merges the results.

**Sizing a big build (e.g. 50 indexes × 10 GB)**

| Lever | Effect |
|---|---|
| Dedup across versions | Identical text is stored and extracted once; each version keeps its own chunk ids and URLs. Typically saves 40–80% when versions overlap |
| `rag estimate` | Real chunk, token and hour figures per index **before** any LLM spend |
| Scoped extraction | `--latest`, `--product`, `--version`, `--max-chunks`: extract what users ask about first |
| Self-hosted open model | `vllm` provider + `GB_EXTRACT_CONCURRENCY` on Azure GPUs (gpt-oss-120b on one 80 GB GPU, DeepSeek-V3.2 on 8×H200); see `infra/azure/gpu/README.md` |
| Workers | Extraction scales linearly with workers × GPU throughput |
| Cosmos RU/s | Raise autoscale RU/s for the initial graph load, lower it afterwards |

**Many products (e.g. 100+ indexes across Acme PLM, Acme CAD, Acme EW, Acme ALM, Acme Design).** Don't build one graph or
one ontology per index. Group by product line and treat version as a filter:

| Decision | Recommendation |
|---|---|
| Graphs | One workspace (one Cosmos graph) **per product line**, all its versions inside; about 5–10 graphs, not 100. Dedup and version filters work across versions |
| Index → graph | One `rag-sources.yaml` entry per index with its `product`, `version` and `workspace` |
| Ontology | One shared **core PLM ontology** (Product, Version, Task, Feature, Preference, Component, Client, ErrorMessage, Role, API …) plus a small extension per product (Acme PLM: BusinessObject, Workflow; Acme CAD: Command, Part; Acme EW: Harness, Wire, Connector; Acme ALM: WorkItem, Requirement, TestCase) |
| Building it | Sample ~200 chunks per product across its top breadcrumb sections → **Learn from documents** proposes classes and relations → review and merge into the core → pilot extraction → lock the version |
| Cross-product links | Integrations (Acme CAD ↔ Acme PLM, Acme ALM ↔ Acme PLM …) in a small `plm-master` graph; questions that span products use the fan-out endpoint (`/api/rag/context` with several workspaces) |
| Rollout | Start with the two most connected products (e.g. Acme PLM and Acme CAD), latest versions first; add the others one at a time |

**Bulk writes.** Metadata facts are approved in batches (`approve_batch`): same validation, provenance, entity index and
audit as one-by-one approval, but one parallel graph write per import batch (`GB_COSMOS_CONCURRENCY` requests at a time,
about 8× faster at the default of 8 in our 5 ms-latency test). Relations whose endpoints are missing stay pending with
the error; any other graph failure rolls the batch back so a re-run retries it. Single-vertex reads and writes carry the
partition key (`has(pk, bucket(id))`), so they stay in one partition (`GB_COSMOS_PK_LOOKUPS=false` turns that off).

**Running the sync: Container Apps Jobs and Azure Data Factory.** Moving an index into Cosmos isn't a copy: chunk text
and vectors stay in AI Search, and OntologyBuilder builds validated facts with provenance, so the work runs in the same
Container Apps environment as the tool (managed identity, Key Vault, private network):

| Piece | Runs as | Notes |
|---|---|---|
| Initial build | Container Apps Job `gb-sync-manual` (`rag sync --all`), or `POST /api/rag/sync` (gb-worker replicas) | Per product line: `rag sync --all --ws <workspace>` / `{"workspace": "<ws>"}`; resumable; non-zero exit if an index failed |
| Nightly / after refresh | Container Apps Job `gb-sync-nightly` (`sync_cron`, default 02:00 IST) | Incremental: only new, changed and removed chunks |
| Orchestration | Azure Data Factory (`deploy/adf/`) | Calls `POST /api/rag/sync`, polls `GET /api/rag/jobs/summary?ids=…` until `finished`, fails the run on any failed job |

ADF can't do the move itself (its Azure AI Search connector is sink-only and it has no Cosmos Gremlin sink); see
[deploy/adf/README.md](deploy/adf/README.md). Raise Cosmos autoscale RU/s and `GB_COSMOS_CONCURRENCY` for the initial
build, lower them afterwards.

**Querying the graph once it's in Cosmos.** Callers never send Gremlin: every query goes through the API, which builds
parameterized, read-only, workspace-scoped traversals (no injection, no writes):

| Need | Call |
|---|---|
| Best chunks for a question (index + graph, judged) | `POST /api/rag/retrieve` |
| Verified facts + supporting chunks for a question or chunk ids | `POST /api/workspaces/{ws}/graph/context` (`/api/rag/context` for several product lines) |
| Find entities by name | `GET /api/workspaces/{ws}/graph/search?q=graphics` |
| One entity / its neighbourhood | `GET …/graph/nodes/{id}`, `GET …/graph/neighborhood?ids=…&depth=2` |
| Structured traversal | `POST /api/workspaces/{ws}/query/plan`, e.g. commands available in an application: `{"start_class": "Application", "start_names": ["Desktop Client"], "hops": [{"relation": "availableIn", "direction": "in", "target_class": "Command"}]}` |
| Question in plain language → traversal | `POST /api/workspaces/{ws}/query` (the LLM writes a plan that is validated against the ontology, never raw Gremlin) |
| Ad-hoc Gremlin (admins) | Inside the VNet only, read-only QA queries (implementation plan, Appendix D) |

**Cosmos DB for Apache Gremlin notes.** Cosmos accepts Gremlin as text scripts only (no bytecode), so OntologyBuilder's Cosmos adapter sends parameterized scripts using only the steps Cosmos supports. It sets a hashed `/pk` partition key on every vertex and retries `429` throttling with Cosmos' retry-after. Create graph containers with partition key path `/pk` (the Azure Terraform does this). Microsoft recommends driver 3.4.x for Cosmos and OntologyBuilder ships 3.7, so run `python -m graphbuilder.cli rag cosmos-check --ws <workspace>` once against your account to confirm writes, reads and traversals work. Cosmos Gremlin has no full-text or vector search, which is why entity search runs in Postgres or Azure AI Search.

---

## 7. Run without Docker (developers)

Uses SQLite and an in-memory graph by default, so there's nothing else to install. The graph resets when the backend restarts; use Docker or `GB_GRAPH_BACKEND=gremlin` to keep it.

### Prerequisites

| Need | Check | Install (Ubuntu / WSL) |
|---|---|---|
| Python 3.11+ with venv | `python3 --version` | `sudo apt install python3-venv python3-pip` |
| Node 20+ **inside WSL/Linux** | `which node npm` must show `/usr/bin/...`, not `/mnt/c/...` | `curl -fsSL https://deb.nodesource.com/setup_22.x \| sudo -E bash - && sudo apt install -y nodejs` |
| An LLM | `ollama list` (with `ollama serve` running) | see [Option A](#step-2-choose-your-llm) |

### Three terminals

Run every command **from the repo folder** (on Windows + WSL that's e.g. `/mnt/c/Users/<you>/…/OntologyBuilder`). Keep each terminal open; pressing Ctrl+C stops that service.

**Terminal 1: Ollama** (skip if it already runs as a service)
```bash
ollama serve
```

**Terminal 2: backend**
```bash
cd /path/to/OntologyBuilder
cp .env.example .env
# edit .env in a text editor (VS Code, nano …). Typing the KEY=value lines into the shell does nothing.
#   GB_OLLAMA_BASE_URL=http://localhost:11434                  <- localhost when not using Docker
#   GB_LLM_MODEL_ROUTES=extract=qwen2.5:7b,...                 <- models from `ollama list`
python3 -m venv ~/venvs/gb && source ~/venvs/gb/bin/activate   # venv on the Linux disk (faster than /mnt/c)
(cd backend && uv sync)                                        # creates backend/.venv as pinned in uv.lock; then use backend/.venv/bin/uvicorn
uvicorn graphbuilder.main:app --app-dir backend --port 8000 --reload --reload-dir backend/graphbuilder
```
Port 8000 taken (`[Errno 98] Address already in use`)? Use `--port 8010`, and use the same port in the frontend step below.

**Terminal 3: frontend**
```bash
cd /path/to/OntologyBuilder/frontend
echo "BACKEND_URL=http://localhost:8000" > .env.local   # must match the backend port (e.g. 8010)
npm install
npm run dev                                             # http://localhost:3000, sign in with demo / demo
```

**Check it**
```bash
curl -s localhost:8000/api/health                       # {"status":"ok",...}, no login needed
curl -s -c /tmp/gb -X POST localhost:8000/api/auth/login -H 'content-type: application/json' \
     -d '{"username":"demo","password":"demo"}'
curl -s -b /tmp/gb localhost:8000/api/llm               # "reachable": true, "missing_models": []
```

For the CLI (bulk auto-build, library imports), activate the same venv and run from the repo root: `source ~/venvs/gb/bin/activate && python -m graphbuilder.cli --help`.

**Windows + WSL notes**
- Use the Node that's installed **inside WSL**. Windows Node (`/mnt/c/Program Files/nodejs`) can't see WSL environment variables, installs Windows-only packages, and causes "Not Found" errors and slow reloads. After installing Node in WSL, reinstall once: `rm -rf node_modules .next && npm install`.
- Repos on `/mnt/c` work but file watching is slower. Cloning into your WSL home (`~/OntologyBuilder`) is faster.

---

## 8. Configuration

All settings are environment variables named `GB_*`. Put them in `.env`; see `.env.example` for the full list.

| Variable | Default | Notes |
|---|---|---|
| `GB_LLM_PROVIDER` | `fake` | `ollama`, `foundry` (Azure AI Foundry / Azure OpenAI), `anthropic`, `gemini`, `bedrock`, `vllm` (self-hosted open models: gpt-oss-120b, DeepSeek-V3.2, Qwen, Llama on your GPUs) or `openai` |
| `GB_LLM_MODEL` | provider default | Fallback model |
| `GB_LLM_MODEL_ROUTES` | | Model per task: `extract=…,schema=…,nlquery=…,chat=…,monitor=…`. Prefix a provider to mix them: `schema=anthropic:claude-fable-5-1,extract=ollama:qwen2.5:14b` |
| `GB_FOUNDRY_BASE_URL` / `GB_FOUNDRY_API_KEY` | | `https://<resource>.openai.azure.com/openai/v1`; model = deployment name; no key = keyless Entra ID (role **Azure AI User** on a Foundry resource, or **Cognitive Services OpenAI User** on an Azure OpenAI resource); `GB_FOUNDRY_SCOPE` overrides the token scope |
| `GB_ANTHROPIC_API_KEY` / `GB_GEMINI_API_KEY` | | Keys for Claude / Gemini |
| `GB_MONITOR_*` / `GB_ALERT_WEBHOOK_URL` | enabled, 60 s | Build monitor interval, auto-fix, LLM diagnosis, Slack/Teams webhook |
| `GB_EMBEDDING_MODEL` | | Turns on hybrid search, e.g. `nomic-embed-text` |
| `GB_OLLAMA_BASE_URL` | `http://localhost:11434` | `http://host.docker.internal:11434` from Docker |
| `GB_OLLAMA_NUM_CTX` | `8192` | Context window. Ollama's default silently cuts long prompts |
| `GB_CHUNK_SIZE` | `2500` | Use about 1500 for 7–8B models |
| `GB_GRAPH_BACKEND` | `memory` | `gremlin` (Docker) or `neptune` (production) |
| `GB_DATABASE_URL` | SQLite | PostgreSQL in Docker / production |
| `GB_REDACT_PII` | `true` | |
| `GB_INBOX_DIR` | `./data/inbox` | Server folder for bulk auto-build (`/data/inbox` in Docker = `./data/inbox` on your machine) |
| `GB_ONTOLOGY_CACHE_DIR` | `./data/ontology-cache` | Download cache for the open ontology library |
| `API_PORT` / `WEB_PORT` | `8000` / `3000` | Host ports for Docker Compose |
| `GB_AUTO_APPROVE_THRESHOLD` | unset | e.g. `0.95`; unset means a person reviews every fact |
| `GB_AUTH_MODE` | `local` in `.env.example` | `local` = username/password login (`GB_LOCAL_USERS`, default `demo:demo:admin`); `oidc` = Cognito / Entra ID; `none` = no login (dev only). Roles: viewer < reviewer < editor < admin |
| `GB_AUTH_MODE=oidc` + `GB_OIDC_CLIENT_ID` / `GB_OIDC_CLIENT_SECRET` / `GB_OIDC_ROLE_MAP` | | Browser SSO with Entra ID, Okta, Ping, ADFS, Cognito (authorization code + PKCE); see [docs/deploy/sso.md](docs/deploy/sso.md) |
| `GB_AUTH_MODE=saml` + `GB_SAML_IDP_METADATA` | | Native SAML 2.0 sign-in (IdP metadata URL, file or XML); roles from `GB_OIDC_ROLE_MAP` |
| `GB_PUBLIC_URL` | | External URL (custom domain / reverse proxy), used for SSO redirect and SAML URLs |
| `GB_LOCAL_USERS` | `demo:demo:admin` | `user:password:role,…`. Use hashed passwords for real users (see `.env.example`) |
| `GB_SECRET_KEY` | | Signs session cookies; set a long random value (`openssl rand -hex 32`) |
| `GB_VLLM_BASE_URL` / `GB_VLLM_API_KEY` / `GB_VLLM_EXTRA_BODY` | | Self-hosted OpenAI-compatible server (vLLM, SGLang, TGI, NIM), e.g. on AKS GPUs; extra body e.g. `{"reasoning_effort": "low"}` for gpt-oss |
| `GB_EXTRACT_CONCURRENCY` | `1` | Parallel LLM calls per extraction job: 16–64 for vLLM on a GPU, 1–4 for Ollama, within quota for Azure OpenAI / Bedrock |
| `GB_GRAPH_BACKEND=cosmos` + `GB_COSMOS_*` | | Azure Cosmos DB for Apache Gremlin: `GB_COSMOS_GREMLIN_HOST`, `GB_COSMOS_KEY`, `GB_COSMOS_DATABASE`, `GB_COSMOS_GRAPHS` (workspace → graph container) |
| `GB_RAG_SOURCES_FILE` | `config/rag-sources.yaml` | Existing Azure AI Search / OpenSearch indexes to import (section 6) |
| `GB_FUSION_INDEX_WEIGHT` / `GB_FUSION_GRAPH_WEIGHT` | `1.0` / `1.0` | RRF weights of index hits vs graph-supporting chunks in `/graph/context` (tune with `rag eval`) |
| `GB_RERANK_URL` / `GB_RERANK_MODEL` / `GB_RERANK_API_KEY` | | Reranker (`/rerank` API): Cohere Rerank v3.5 on Azure AI Foundry (Target URL; `/v2/rerank` is added), the Cohere API, or bge-reranker on vLLM |
| `GB_RETRIEVE_RERANK` / `GB_RETRIEVE_RERANK_CANDIDATES` | `auto` / `50` | Final judge in `rag retrieve`: `auto` (Cohere when configured), `off`, `semantic` (Azure semantic ranker on the merged ids), `cohere` |
| `GB_COSMOS_CONCURRENCY` / `GB_COSMOS_PK_LOOKUPS` | `8` / `true` | Parallel Cosmos requests (bulk writes); single-vertex reads and writes carry the partition key |
| `GB_ENTITY_SEARCH` | `db` | `azure_search` moves entity search (BM25 + vector + RRF) to an Azure AI Search index (`GB_ENTITY_SEARCH_ENDPOINT`) for millions of entities |
| `GB_SOURCES` | `{}` | Named database connections for the Data tab, JSON: `{"core": "postgresql+psycopg://user:pass@host/db"}`. Passwords stay here, never in the app DB |
| `GB_OPENMETADATA_URL` / `GB_OPENMETADATA_TOKEN` | | OpenMetadata server and bot JWT, used to read schemas with glossary terms and PII tags |

### Choosing local models

| Task | Good | Better (12 GB+ VRAM) |
|---|---|---|
| `extract`, `schema` | qwen2.5:7b | qwen2.5:14b |
| `nlquery` | qwen2.5:7b | qwen2.5:7b |
| `chat` | llama3.1:8b / mistral | llama3.1:8b / mistral |
| embeddings | nomic-embed-text | nomic-embed-text |

Qwen is the most reliable small model for JSON extraction. Measure quality with `python -m graphbuilder.evals backend/evals/gold_bfsi.jsonl`.

---

## 9. Open ontology library & your own OWL

### One-click open ontologies

**Ontology → 📚 Library**, or `python -m graphbuilder.cli library import <pack> --ws <workspace>`. OntologyBuilder downloads the modules from the publisher's GitHub repository, follows `owl:imports` so a domain comes with everything it builds on, maps them, and merges them into your ontology as a new version. **Preview** first to see class and relation counts.

| Pack id | Domain | What it covers | Publisher · licence |
|---|---|---|---|
| `fibo-parties` | Finance | Parties, roles, legal persons, corporate bodies (KYC / onboarding) | EDM Council FIBO · MIT |
| `fibo-banking` | Finance | Banks & financial service providers, products, clients, accounts | EDM Council FIBO · MIT |
| `fibo-loans` | Finance | Loans, applications, events, consumer / commercial / card loans | EDM Council FIBO · MIT |
| `fibo-contracts` | Finance | Agreements, contracts, parties, commitments | EDM Council FIBO · MIT |
| `fibo-securities` | Finance | Equity, bonds & debt instruments, funds | EDM Council FIBO · MIT |
| `iof-core` | Manufacturing | Products, materials, equipment, processes, plans (BFO 2020 based) | Industrial Ontologies Foundry · MIT |
| `iof-supply-chain` | Manufacturing | Suppliers, customers, logistics, procurement | IOF · MIT |
| `iof-maintenance` | Manufacturing | Assets, failures, maintenance activities, work orders | IOF · MIT |
| `iof-production-planning` | Manufacturing | Production plans, schedules, resources, orders | IOF · MIT |
| `iof-biopharma` | Pharma | GMP manufacturing execution, equipment, materials, deviations, risk | IOF · MIT |
| `sosa-ssn` | IoT / plant data | Sensors, observations, actuators, samples | W3C / OGC |
| `gs1-webvoc` | Supply chain / retail | Products, trade items, organisations, locations, packaging | GS1 · Apache-2.0 |
| `schema-org` | General | Organisations, people, places, products, events (~940 classes) | schema.org · CC BY-SA 3.0 |

Tips:
- **Combine packs** with the BFSI seed or with each other. Merging keeps existing names and adds the new classes and relations.
- **Large ontologies are fine.** FIBO Loans is about 1,000 classes. Each extraction prompt only includes the classes relevant to that chunk, while validation uses the full ontology.
- **Auto-build on top of a standard:** `cli autobuild ./pdfs --ws loans --library fibo-loans --auto-approve 0.9` imports FIBO first, then learns only the additions your documents need.
- **Downloads are cached** (`GB_ONTOLOGY_CACHE_DIR`, a Docker volume), so re-imports are instant. A few FIBO imports point at OMG Commons on omg.org. If that site isn't reachable they're reported as "imports not reachable" and the import still succeeds, with those parent classes attached to `Thing`.
- **Add your own pack** by appending an entry to `backend/graphbuilder/ontology/catalog.json`: entry IRIs or URLs, a licence, and an optional resolver mapping IRIs to raw files.

### Import your own OWL / RDF file

**Ontology → Import file**, or `POST /api/workspaces/{ws}/ontology/import`. Accepts Turtle, RDF/XML (`.owl`, `.rdf`), JSON-LD, N-Triples and OntologyBuilder JSON. Select several files to import FIBO modules together, and **Preview** before importing.

| OWL / RDF | becomes |
|---|---|
| `owl:Class` / `rdfs:Class` | class (label from `rdfs:label` / `skos:prefLabel`, definition from `skos:definition`) |
| `rdfs:subClassOf` | parent (single inheritance; extra parents noted; ancestors always kept) |
| `owl:DatatypeProperty` + domain | typed property (xsd → string / integer / float / boolean / date) |
| `owl:ObjectProperty` + domain/range | relation (`unionOf` or missing domain/range → generic `Thing`) |
| `owl:inverseOf` | inverse relation |

Options: merge or replace, namespace filter (e.g. keep only `https://spec.edmcouncil.org/fibo/ontology/FBC/`), max classes. Original IRIs are kept in every export. For large ontologies, each LLM call sees only the classes relevant to that chunk.

---

## 10. Deploy to the cloud (Azure or AWS)

Step-by-step guides for the person doing the deployment live in **[docs/deploy](docs/deploy/README.md)**:

| Guide | What it covers |
|---|---|
| **[Azure](docs/deploy/azure.md)** | Container Apps + PostgreSQL, **Cosmos DB for Apache Gremlin** (one graph per product), **Key Vault** for every secret, one **managed identity** for Microsoft Foundry, **Azure AI Search** and Key Vault, Entra ID sign-in, onboarding your indexes, operations, costs, security checklist |
| **[AWS](docs/deploy/aws.md)** | ECS Fargate + ALB, RDS PostgreSQL, **Amazon Neptune**, Secrets Manager, task-role access to Bedrock and **OpenSearch**, `rag-sources.yaml` in S3, ECS Exec for the batch CLI |
| **[SSO: OIDC or SAML](docs/deploy/sso.md)** | Entra ID, Okta, Ping, ADFS, Keycloak, Cognito; **native SAML 2.0** with full signature / audience / replay checks; group → role mapping |
| **[Onboard a new RAG index](docs/deploy/onboard-index.md)** | 9-step checklist: index requirements, access, YAML entry, pilot, cost, full run, verification |
| [GPU models on AKS](infra/azure/gpu/README.md) | gpt-oss-120b / DeepSeek-V3.2 on your own GPUs for bulk extraction |

### POC in your Azure demo subscription

**Yes, it runs there.** OntologyBuilder deploys as its own resource group next to your demo retrieval app; nothing in
the demo app or its AI Search indexes changes (OntologyBuilder only reads them). For a POC, the graph runs on a small
Gremlin Server container instead of Cosmos DB, which keeps cost and setup low; switching to Cosmos later is one
setting (`graph_store = "cosmos"`) plus `rebuild-graph`.

```
 demo retrieval app (existing Container App)          OntologyBuilder POC (new resource group, Terraform)
 ─────────────────────────────────────────            ──────────────────────────────────────────────────
 query, product, version, top_k, filters  ──HTTPS──▶  web (public, IP-restricted) ─▶ api ─▶ worker / sync job
                                                        │            │                    │
 Azure AI Search (existing, read only) ◀──── managed identity ───────┘                    │
 Azure OpenAI embeddings (existing)    ◀──── query vectors                                 │
 Cohere Rerank on Foundry (new deployment) ◀── judge                                       │
                                          PostgreSQL · Gremlin Server · Key Vault · Storage · ACR (new)
```

**POC scope (about 2 weeks):** 2 indexes (Acme ALM 5.2 and one Acme CAD version), 30–50 real user questions, compare
Azure alone vs Azure + graph with the Cohere judge.

**What is needed**

| # | Item | Who | Why |
|---|---|---|---|
| 1 | Contributor + User Access Administrator on one resource group (or subscription) in the demo subscription | Cloud admin | Terraform creates the apps and assigns roles to the app's managed identity |
| 2 | `az` CLI, Terraform ≥ 1.6, this repo (ACR builds the images in Azure, no local Docker needed) | You | `./deploy/azure.sh` |
| 3 | Resource ID of the demo Azure AI Search service (`ai_search_service_id`) | Search admin | Terraform grants the app identity Search Index Data Reader; no keys |
| 4 | The two index names (or aliases) and their field names | Index owners | `rag-sources.yaml` |
| 5 | `chunk_id` sortable on those two indexes, or use `--limit` for the POC | Index owners | Reading past 100,000 chunks per index |
| 6 | Azure OpenAI / Foundry embedding deployment = the model the indexes were embedded with (`embedding_model`, `foundry_base_url`) | AI platform | Query vectors for hybrid search |
| 7 | Cohere Rerank v3.5 serverless deployment in Azure AI Foundry; URL + key (`rerank_url`, `TF_VAR_rerank_api_key`) | AI platform | The judge |
| 8 | Security approval: internal docs only to in-tenant models (Azure OpenAI, Cohere on Foundry) | InfoSec | Policy |
| 9 | 30–50 real questions with the chunk ids an SME considers correct (JSONL, format in `rag/evaluate.py`) | Product SME | Measures whether the graph helps |
| 10 | Your office / VPN IP ranges (`allowed_cidrs`) | Network | The web app is public; restrict it for the POC |

**Steps**

```bash
# 1. settings (secrets via TF_VAR_*, never in the file)
cp infra/azure/terraform.tfvars.example infra/azure/terraform.tfvars
#   env = "dev"   graph_store = "gremlin"   location = "<region>"   resource_group_name = "rg-graphbuilder-poc"
#   ai_search_service_id = "/subscriptions/.../Microsoft.Search/searchServices/<demo-search>"
#   foundry_base_url = "..."   embedding_model = "<embedding deployment>"
#   rerank_url = "https://<cohere-deployment>.<region>.models.ai.azure.com"   allowed_cidrs = ["<office/VPN>"]
export TF_VAR_rerank_api_key=...           # Key Vault, never tfvars
az login && az account set -s <demo-subscription>
./deploy/azure.sh                          # registry -> images built in ACR -> apps; prints the URL

# 2. catalog: copy config/rag-sources.techdocs.example.yaml, keep the two indexes, upload to the 'inbox' share
az storage file upload --account-name <storage from output> --share-name inbox --source rag-sources.yaml

# 3. inside the api container (az containerapp exec -n <api app> -g rg-graphbuilder-poc --command bash)
python -m graphbuilder.cli rag preflight --all          # fields, paging key, metadata, ontology
python -m graphbuilder.cli rag profile --all --blob     # sizes, empty fields, estimated graph -> blob storage
python -m graphbuilder.cli rag sync --all               # builds the graph (or: az containerapp job start gb-sync-manual)
python -m graphbuilder.cli rag eval --retrieve --compare --file /data/inbox/eval.jsonl --k 8
```

4. Point the demo retrieval app at `POST https://<graphbuilder web>/api/rag/retrieve` (same contract: query,
   product, version, top_k, filters). For the POC use a service account or Entra app role `viewer`
   (`docs/deploy/sso.md`); in production both apps share one Container Apps environment and call the internal API.

**Success criteria (go / no-go for the full build)**

| Measure | Target |
|---|---|
| Profile + preflight | Both indexes readable; field fill rates and estimated graph size known |
| Graph built | Titles, standards, cross-references present; `rag sync` finishes without failed jobs |
| Retrieval quality | Azure + graph ≥ Azure alone on parent recall@8 and MRR for the 30–50 questions; gains shown per product |
| Latency | `/api/rag/retrieve` p95 under 1.5 s with the Cohere judge |
| Operations | Nightly sync job runs; failures visible in `/api/rag/jobs/summary` |

**Cost control and teardown:** smallest SKUs (PostgreSQL Burstable, Gremlin Server container, worker scaled to zero
between syncs); `terraform -chdir=infra/azure destroy` removes everything the POC created. Nothing is changed in the
demo app's resources apart from the reader role assignment on the search service (removed by destroy).

### Azure infrastructure for 50 techdocs indexes (10 GB+ each)

One stack per environment (dev, int, uat, preprod, prod) in the existing Container Apps landing zone; dev and int can
share one non-production Cosmos account and PostgreSQL server. Full detail: implementation plan v1.2, section 15.

| Resource | prod starting point | Notes |
|---|---|---|
| gb-api / gb-web | 2–3 × 1 vCPU / 2 GiB; 2 × 0.5 vCPU / 1 GiB | Internal ingress, same environment as the retrieval service |
| gb-worker | 2–8 × 2 vCPU / 4 GiB during builds, 0–2 after | Scaled on the job queue |
| `gb-sync-manual`, `gb-sync-nightly` | Container Apps Jobs, 2 vCPU / 4 GiB, 12 h timeout | Initial build; nightly incremental (`sync_cron`) |
| Cosmos DB for Apache Gremlin | 1 graph per product line, autoscale 10,000–40,000 RU/s per graph during the build, 1,000–4,000 after | Chunks are not stored in Cosmos |
| PostgreSQL Flexible Server | General Purpose 8 vCores (16 during the build), 512 GB–1 TB, zone-redundant HA | System of record: provenance, mentions, deduplicated text |
| Azure AI Search (existing) | Read only | `chunk_id` sortable; one alias per product + version |
| Azure AI Foundry | Cohere Rerank v3.5 serverless | The judge; approved region |
| Key Vault, Storage, App Insights | 1 each | Secrets only in Key Vault |
| Azure Data Factory (optional) | `deploy/adf/` pipeline | Orchestrates; does not move data |

**Planning sizes (to confirm with the pilot):** 15–35 million chunks in total (most of a 10 GB index is vectors,
which are never read); 100–150 GB read by the initial sync; 20–60 million edges and 25–70 GB in Cosmos; 60–150 GB in
PostgreSQL; initial load 6–14 h with product-line graphs loading in parallel; nightly sync minutes to an hour.

**Asks to other teams:** `chunk_id` sortable and index aliases (search index owners, in progress); fix the UTF-8
decoding that turns bullets into `â€¢`; Search Index Data Reader + Reader and a private endpoint for
`id-graphbuilder`; Cosmos, PostgreSQL and private endpoints per environment; Cohere on Foundry; security approval for
internal documentation in in-tenant models only.

The short version: fill in `infra/<cloud>/terraform.tfvars`, then run `./deploy/azure.sh` or `./deploy/aws.sh`.
PostgreSQL keeps every approved fact with its provenance, so any graph store can be rebuilt from it
(`rebuild-graph`), and moving between Gremlin Server, Cosmos DB and Neptune is safe.

### Configuration profiles (local Docker)

To run the app locally against cloud models without deploying it, copy a ready-made profile:

```bash
./scripts/use-profile.sh azure-foundry     # or: local-ollama | aws-bedrock | hybrid | azure-gpu-vllm | enterprise-mixed | azure-cosmos-enterprise
# fill in the <placeholders> in .env, then
docker compose up -d --build
```

See [`config/README.md`](config/README.md) for what each profile does.

---

## 11. Troubleshooting

### Setup

| Symptom | Cause | Fix |
|---|---|---|
| `Error: could not connect to ollama server, run 'ollama serve'` | `ollama list` / `pull` ran before the server was up (e.g. several commands pasted at once) | Start `ollama serve` in its own terminal first, then run the other commands in a second one |
| You typed `GB_LLM_PROVIDER=ollama` etc. into the shell and nothing changed | Those lines only set temporary shell variables | Put them in the `.env` file in the repo root, then restart the backend |
| `ERROR: backend is not a valid editable requirement` | `pip install -e backend` ran outside the repo folder | `cd` into the repo, then `pip install -e ./backend` |
| `uvicorn: command not found` | venv not active or install failed | `source ~/venvs/gb/bin/activate`, then rerun the pip install |
| `python3 -m venv` fails | venv module missing | `sudo apt install python3-venv python3-pip` |
| `[Errno 98] Address already in use` | Another app owns port 8000 (`ss -ltnp \| grep :8000`) | Use `--port 8010` and set `BACKEND_URL=http://localhost:8010` in `frontend/.env.local`; with Docker use `API_PORT=8010` |
| `/api/llm` shows `"missing_models": ["llama3.1:8b"]` | Routed model isn't pulled | `ollama pull llama3.1:8b`, or change `GB_LLM_MODEL_ROUTES` to models from `ollama list` |
| `/api/llm` shows `"reachable": false` | Ollama not running, or not reachable from Docker | Run `ollama serve`. From Docker, Ollama must listen on `0.0.0.0` (`OLLAMA_HOST=0.0.0.0`, or the systemd override in Option A) and `.env` must use `http://host.docker.internal:11434` |
| Warning `NODE_TLS_REJECT_UNAUTHORIZED ... '0'` | Something in your environment turns off TLS checks for Node | Remove it (`unset NODE_TLS_REJECT_UNAUTHORIZED`, and check `~/.bashrc` / Windows environment variables) |

### Using the app

| Symptom | Cause | Fix |
|---|---|---|
| UI shows **"Error: Not Found"** | The frontend is calling a different service (e.g. something else on port 8000) | Set `BACKEND_URL` in `frontend/.env.local` to your backend port and restart `npm run dev`. With Docker, check `docker compose ps` |
| UI errors right after you pressed Ctrl+C | The backend stopped | Start uvicorn again and keep that terminal open |
| `curl …/api/workspaces` returns **401** | A login is required | Sign in (see the curl example in [section 7](#7-run-without-docker-developers)) or use `/api/health`, which is public |
| Sent back to the login page | Session expired, or `GB_SECRET_KEY` changed | Sign in again |
| Turbopack "waiting for the filesystem to settle" / slow reloads | Windows Node or a repo on `/mnt/c` | Use Node from inside WSL; optionally clone into `~/` |
| Extraction is slow | Large model or chunks, or no GPU in use | qwen2.5:7b for `extract`, `GB_CHUNK_SIZE=1500`, check `nvidia-smi` while it runs |
| Few or no facts extracted | The ontology doesn't cover your text | Add a library pack or seed, run **Learn from documents**, or try `qwen2.5:14b`. Check the backend / worker logs |
| Library import says "imports not reachable" | Some FIBO modules import OMG Commons from omg.org | Harmless; the import still succeeds. Allow access to `www.omg.org` to resolve them |
| Foundry returns 401 with Entra ID | The identity lacks a role on the resource, or the token scope doesn't match the endpoint | Grant **Azure AI User** (Foundry resource) or **Cognitive Services OpenAI User** (Azure OpenAI resource) to the managed identity / user. For `*.services.ai.azure.com` endpoints, try `GB_FOUNDRY_SCOPE=https://ai.azure.com/.default`. Or set `GB_FOUNDRY_API_KEY` |
| Foundry returns 404 | Wrong URL or deployment name | Base URL must end with `/openai/v1`; `GB_LLM_MODEL` must be the **deployment** name, not the model name |
| DITA topics missing or text says "unresolved" | Map references files outside the upload, or a conref target id is wrong | Zip the whole documentation folder (maps + topics + shared files); see the ingest job result for unresolved refs |
| Monitor shows "Auto-approve is paused" | It detected a hallucination spike | Fix the cause (model / chunk size), then **Resume auto-approve** on the Monitor tab |
| Azure: app shows "Graph has 0 nodes but N entities are approved" | The Gremlin data on Azure Files was lost or recreated | The monitor queues a rebuild automatically; or **Graph → Rebuild** / `cli rebuild-graph --ws <ws>` |
| Azure deploy: `AuthorizationFailed` on role assignment | Your account can't assign roles | You need Owner, or User Access Administrator + Contributor, on the subscription |
| Azure deploy: `MissingSubscriptionRegistration` | Resource providers not registered | Run the `az provider register` loop in [the Azure guide](docs/deploy/azure.md#1-get-the-code-and-sign-in) |
| AWS deploy: ECS tasks stuck in PENDING / image pull errors | Private subnets can't reach ECR | Add a NAT gateway or VPC endpoints for ECR (api + dkr), S3, Secrets Manager and CloudWatch Logs |
| AWS: Bedrock `AccessDeniedException` | Model access not enabled | Bedrock console → Model access → enable the model in `llm_model` |
| Graph lost after restart (no Docker) | The default graph backend is in-memory | Use Docker, or `GB_GRAPH_BACKEND=gremlin` with a Gremlin Server |

---

## 12. Development & tests

Dependencies are managed with [uv](https://docs.astral.sh/uv/): `backend/pyproject.toml` declares them and
`backend/uv.lock` pins them (dev tools are a dependency group, so production images never contain them).

```bash
cd backend && uv sync && uv run pytest && uv run ruff check .     # tests with coverage (fails under 90 %)
cd frontend && npm ci && npm run typecheck && npm test && npm run build
```

| Task | Command (from `backend/`) |
|---|---|
| Add / upgrade a dependency | `uv add "httpx>=0.28"` · `uv lock --upgrade-package httpx` |
| Production install (what the Docker image does) | `uv sync --frozen --no-dev` |
| MCP server extra | `uv sync --extra mcp` |
| CLI | `uv run python -m graphbuilder.cli --help` |

Feature modules (formats, connectors, temporal, resolution, reasoning, text-to-SQL) own their tables, API router and
job handlers and are loaded by `graphbuilder/extensions.py`; the rules for adding one are in
[docs/dev/feature-modules.md](docs/dev/feature-modules.md). SonarQube: `sonar-project.properties` plus the CI job,
enabled by the repository secrets `SONAR_HOST_URL` and `SONAR_TOKEN`.

CI (GitHub Actions) runs the backend tests (including graph-store contract tests against a live TinkerPop Gremlin Server), the Next.js build, `terraform validate` (AWS and Azure), the Docker builds, and a **docker compose smoke test** of the full stack.

### Error handling and retries (what to expect in production)

| Area | Behaviour |
|---|---|
| Azure AI Search, Cohere, entity index | One retry policy (`http_retry`): connection errors, timeouts, 408 / 429 / 5xx, exponential backoff, `Retry-After` honoured. Sync paging: 6 attempts; query time: 2 (latency). After retries `/api/rag/retrieve` answers 502 / 503 with the upstream status, never a bare 500 |
| Azure OpenAI / LLMs | At least 4 attempts, waits as long as `Retry-After` asks (up to 60 s) |
| Cosmos Gremlin | Every call has a timeout (120 s); 429 waits `x-ms-retry-after-ms`; timeouts, 408, 449, 503 and dropped websockets are retried |
| Blob Storage | Managed identity; storage-SDK retries at 1 s, 3 s, 9 s; failures become a clear 503 (`blob storage denied access …`, `… unavailable after retries`) |
| Jobs | Heartbeat every 60 s while a job runs; a job whose worker died is re-queued, and failed after 3 lost workers (no endless crash loops). The worker loop survives database blips |
| Sync | One sync per index at a time: `POST /api/rag/sync` returns the running job (`reused: true`) instead of starting an overlapping run. A multi-index sync with any failed index ends `failed` |
| Data Factory | `StartSync` is not retried; `CheckJobs` retries 10 × 60 s so an API restart doesn't fail the run |
| SSO | IdP metadata / OIDC discovery cached for an hour, last good copy kept on errors, https only; SAML requires Audience, NotOnOrAfter, bearer Recipient and InResponseTo (SP-initiated); with a role map only mapped values grant roles |
| UI | Every action shows errors as a toast; pollers back off on errors and pause in hidden tabs; buttons are guarded against double submits |

Tests: `pytest -q` runs the API end to end (sync → job summary → graph → retrieve → profile → blob export). Blob
tests run against **Azurite** when `AZURITE_CONNECTION_STRING` is set or `azurite-blob` is installed
(`npm i -g azurite`); CI starts Azurite and Gremlin Server in containers, and validates the Terraform.

### Known limits / roadmap
| Area | Next |
|---|---|
| DB migrations | Add Alembic before the first production schema change |
| Search at scale | Done for Azure (`GB_ENTITY_SEARCH=azure_search`); an OpenSearch entity backend for AWS is next |
| Cosmos DB Gremlin | Adapter tested against a fake that speaks Cosmos' JSON shape; run `rag cosmos-check` against your account before the first big load |
| Scanned PDFs | Add OCR (Textract / Tesseract) |
| PLM ontologies | Starter core PLM ontology + per-product extensions; importers for the PLM data model and OSLC |
| Docs hierarchy in the graph | Composite keys for metadata entities, so Chapter (book + chapter) and Release (product + version) become nodes |
| Keyless Cosmos / PostgreSQL | Entra token auth for Cosmos Gremlin (after a driver spike) and PostgreSQL, removing the last two secrets |
| Retrieval at scale | Per-index embedding model in the catalog (if indexes use different models); RU per element in job stats; Terraform private networking (private endpoints, DNS, internal Container Apps) |
| Very large views | Server-side precomputed layouts for whole-graph views beyond 100k nodes (the WebGL view lays out in the browser) |

---

## 13. License

OntologyBuilder is licensed under the **[Apache License 2.0](LICENSE)**. You can use, modify and distribute it, including commercially, as long as you keep the licence and [NOTICE](NOTICE) file and state any significant changes.

Ontologies in the [open ontology library](#9-open-ontology-library--your-own-owl) are **not bundled**. They are downloaded at runtime from their publishers and stay under their own licences (FIBO and IOF: MIT; GS1: Apache-2.0; schema.org: CC BY-SA 3.0; SOSA/SSN: W3C). See [NOTICE](NOTICE).
