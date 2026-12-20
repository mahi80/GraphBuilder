from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All runtime configuration. Every field can be set via env var GB_<FIELD_NAME>."""

    model_config = SettingsConfigDict(env_prefix="GB_", env_file=".env", extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"
    log_level: str = "INFO"

    # Relational store: staging (candidates, review), jobs, audit, entity search index.
    database_url: str = "sqlite:///./graphbuilder.db"

    # Graph store
    graph_backend: Literal["memory", "gremlin", "neptune", "cosmos"] = "memory"
    gremlin_url: str = "ws://localhost:8182/gremlin"
    neptune_endpoint: str = ""
    neptune_port: int = 8182
    neptune_iam_auth: bool = True
    aws_region: str = "ap-south-1"

    # LLM
    llm_provider: Literal["bedrock", "openai", "ollama", "anthropic", "gemini", "foundry", "vllm", "fake"] = "fake"
    llm_model: str = ""  # empty = provider default (see llm.DEFAULT_MODELS)
    embedding_model: str = ""  # empty = lexical retrieval only
    openai_base_url: str = "https://api.openai.com/v1"
    openai_api_key: str = ""
    azure_api_version: str = ""  # set to use Azure OpenAI (base_url = https://<res>.openai.azure.com/openai/deployments/<dep>)
    # Azure AI Foundry / Azure OpenAI (v1 API). Model = deployment name. No key -> keyless Entra ID.
    foundry_base_url: str = ""          # https://<resource>.openai.azure.com/openai/v1
    foundry_api_key: str = ""
    foundry_scope: str = "https://cognitiveservices.azure.com/.default"
    # Self-hosted open models on your own GPUs (vLLM, SGLang, TGI, NIM: OpenAI-compatible), e.g. gpt-oss-120b on AKS
    vllm_base_url: str = ""             # http://vllm.<ns>.svc.cluster.local:8000/v1
    vllm_api_key: str = ""              # the --api-key the server was started with
    vllm_embedding_model: str = ""
    vllm_extra_body: dict = {}          # merged into every request, e.g. {"reasoning_effort": "low"}
    # Parallel LLM calls per extraction job. Self-hosted servers batch concurrent requests, so 16-64 is normal
    # on a GPU; keep 1-4 for Ollama on a workstation and within your quota for Azure OpenAI / Bedrock.
    extract_concurrency: int = 1
    # Anthropic (Claude) and Google Gemini
    anthropic_api_key: str = ""
    anthropic_base_url: str = "https://api.anthropic.com"
    gemini_api_key: str = ""
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    # Existing RAG indexes (Azure AI Search / JSONL exports) -> graph. See config/rag-sources.example.yaml
    rag_sources_file: str = "config/rag-sources.yaml"
    # Ontology induction: glossary of abbreviations / synonyms used to reconcile term variants across sources
    # (YAML or JSON; flat {"ECO": "Engineering change order"} or per workspace {"*": {...}, "<ws>": {...}})
    induce_glossary_file: str = ""
    # Azure Blob Storage for exports (OKF bundles, index profiles). Managed identity in Azure (role: Storage Blob
    # Data Contributor on the container); a connection string only for Azurite / local development.
    sync_cron: str = ""                       # the nightly sync job's schedule (set by Terraform; shown in the console)
    blob_account_url: str = ""                # https://<account>.blob.core.windows.net
    blob_container: str = "graphbuilder-exports"
    blob_connection_string: str = ""          # Azurite: UseDevelopmentStorage=true or the full emulator string
    blob_retries: int = 4
    blob_timeout_s: int = 60
    azure_search_key: str = ""                # default key env for the sources file (api_key_env)
    est_tokens_per_s: float = 1500.0          # extraction throughput per worker, for `rag estimate`
    est_prompt_overhead_tokens: int = 1800    # ontology + instructions sent with every chunk
    est_output_cost_factor: float = 20.0      # one output token costs ~N input tokens of time on local GPUs
    # Chunk fusion for /graph/context: weights of the two ranked lists in RRF, and an optional reranker
    fusion_index_weight: float = 1.0          # chunks found by the source index's own hybrid search
    fusion_graph_weight: float = 1.0          # chunks that support graph facts
    rerank_url: str = ""                      # Cohere Rerank on Azure AI Foundry: the deployment's Target URL (/v2/rerank is
                                              # added), Cohere API https://api.cohere.com/v2, or vLLM .../v1
    rerank_model: str = ""                    # e.g. BAAI/bge-reranker-v2-m3 or rerank-v3.5
    rerank_api_key: str = ""
    rerank_candidates: int = 30               # how many fused chunks the reranker sees
    # Final judge for rag retrieve: one reranker scores index AND graph chunks against the question on one scale.
    #   auto (cohere when GB_RERANK_URL + GB_RERANK_MODEL are set, else off) | off | semantic (Azure semantic ranker on
    #   the merged ids) | cohere (GB_RERANK_URL: Cohere Rerank on Azure AI Foundry, Cohere API, or vLLM bge-reranker)
    retrieve_rerank: Literal["auto", "off", "semantic", "cohere"] = "auto"
    retrieve_rerank_candidates: int = 50      # merged chunks sent to the reranker (semantic ranker max: 50 per index)
    # answerability: below these best-match scores a question is reported as not covered by the docs (tune with eval)
    retrieve_min_score_cohere: float = 0.2      # Cohere relevance, 0..1
    retrieve_min_score_semantic: float = 1.5    # Azure semantic ranker, 0..4
    # regression gate on catalog changes (admin console): off | warn (save, report) | block (refuse unless forced)
    change_gate: Literal["off", "warn", "block"] = "warn"
    gate_sample: int = 50                       # questions from the saved regression set per check
    gate_tolerance: float = 0.02                # allowed drop in topic recall / rise in silent errors
    gate_max_lost: int = 0                      # questions allowed to lose their chunk
    # Entity search: db (Postgres full-text + BM25/vector/RRF in the app) or azure_search (a small Azure AI Search
    # index of graph entities; hybrid BM25 + vector + RRF run by the service). Needed at large scale.
    entity_search: Literal["db", "azure_search"] = "db"
    entity_search_endpoint: str = ""         # https://<svc>.search.windows.net (key: GB_AZURE_SEARCH_KEY or Entra)
    entity_search_index: str = "gb-entities"
    entity_embedding_dims: int = 0           # >0 adds a vector field (must match GB_EMBEDDING_MODEL's dimensions)
    # Azure Cosmos DB for Apache Gremlin (GB_GRAPH_BACKEND=cosmos). One graph container per workspace by default.
    cosmos_gremlin_host: str = ""            # <account>.gremlin.cosmos.azure.com
    cosmos_key: str = ""                     # primary key (Gremlin data plane uses keys; keep it in Key Vault)
    cosmos_database: str = "graphbuilder"
    cosmos_graphs: dict[str, str] = {}       # workspace -> graph container, e.g. {"tc-2412": "pdm"}
    cosmos_partition_key: str = "pk"         # must match the container's partition key path (/pk)
    cosmos_concurrency: int = 8              # parallel requests per process (raise with provisioned RU/s)
    cosmos_pk_lookups: bool = True           # single-vertex reads/writes add has(pk, bucket(id)): one partition
    # Structured data (R2RML). Named DB connections keep passwords out of the app DB:
    #   GB_SOURCES='{"core": "postgresql+psycopg://user:pass@host/db"}'
    sources: dict[str, str] = {}
    openmetadata_url: str = ""          # e.g. http://openmetadata:8585
    openmetadata_token: str = ""        # bot JWT (Settings -> Bots -> ingestion-bot)
    # Ollama (local models, e.g. in WSL). From Docker use http://host.docker.internal:11434
    ollama_base_url: str = "http://localhost:11434"
    ollama_num_ctx: int = 8192
    ollama_keep_alive: str = "30m"
    # Per-task model routing, e.g. "extract=qwen2.5:7b,schema=qwen2.5:7b,nlquery=qwen2.5:7b,chat=llama3.1:8b".
    # Prefix a provider to mix providers: "schema=anthropic:claude-fable-5-1,extract=ollama:qwen2.5:14b"
    # purposes: extract | schema | nlquery | chat | monitor
    llm_model_routes: str = ""
    llm_timeout_s: float = 120.0
    llm_max_retries: int = 2

    # Pipeline
    chunk_size: int = 2500
    chunk_overlap: int = 200
    max_upload_mb: int = 25
    # Server-side folder for bulk ingestion (mounted at /data/inbox in Docker). Jobs can only read inside it.
    inbox_dir: str = "./data/inbox"
    # Download cache for the open ontology library (FIBO, IOF, …)
    ontology_cache_dir: str = "./data/ontology-cache"
    redact_pii: bool = True
    # If set (0..1), candidates with verified evidence, no validation errors and confidence >= threshold
    # are committed automatically. None = every candidate needs human review.
    auto_approve_threshold: float | None = None
    resolution_similarity: float = 0.92

    # Build monitor agent
    monitor_enabled: bool = True
    monitor_interval_s: int = 60
    monitor_autofix: bool = True           # safe fixes: requeue stalled/transient jobs, pause auto-approve on spikes
    monitor_llm_diagnosis: bool = True     # ask the LLM (purpose "monitor") to explain new problems
    alert_webhook_url: str = ""            # Slack / Teams incoming webhook for new warning/critical alerts
    # Workers
    inline_worker: bool = True
    worker_poll_s: float = 1.0

    # Auth
    #   none  — no login (local dev only; refused when env=prod)
    #   local — username/password login against GB_LOCAL_USERS, session cookie (signed JWT)
    #   oidc  — bearer tokens from Cognito / Entra ID
    auth_mode: Literal["none", "local", "oidc", "saml"] = "none"
    # "user:password:role,user2:password2:role2" — passwords may be plain (demo) or pbkdf2$<iter>$<salt>$<hex>
    local_users: str = "demo:demo:admin"
    secret_key: str = "change-me-in-production-use-a-long-random-value"
    session_hours: int = 12
    oidc_jwks_url: str = ""
    oidc_issuer: str = ""
    oidc_audience: str = ""
    oidc_roles_claim: str = "cognito:groups"
    # Browser SSO (authorization code + PKCE). Register a web app in your IdP with redirect URI
    # https://<your-host>/api/auth/oidc/callback
    oidc_client_id: str = ""
    oidc_client_secret: str = ""            # confidential client (Entra web app / Okta web app); empty = public + PKCE
    oidc_scopes: str = "openid profile email"
    oidc_redirect_url: str = ""             # default: <public url>/api/auth/oidc/callback
    oidc_role_map: dict[str, str] = {}      # group id or name -> role, e.g. {"5f1c...": "admin", "PLM-Editors": "editor"}
    oidc_default_role: str = ""             # role for signed-in users with no mapped group ("" = deny)
    # A claim value literally named admin / editor / viewer (or GraphBuilder-Admin ...) becomes that role. Default:
    # only when GB_OIDC_ROLE_MAP is empty, so a generic IdP group called "Admin" can't grant admin once you map roles.
    oidc_role_passthrough: bool | None = None
    public_url: str = ""                    # https://graphbuilder.contoso.com (used for redirects behind proxies)
    # Native SAML 2.0 (GB_AUTH_MODE=saml). Role mapping uses GB_OIDC_ROLE_MAP / GB_OIDC_DEFAULT_ROLE too.
    saml_idp_metadata: str = ""             # IdP metadata URL, file path, or the XML itself
    saml_sp_entity_id: str = ""             # default: <public url>/api/auth/saml/metadata
    saml_role_attribute: str = ""           # attribute with groups/roles (common names are tried automatically)
    saml_allow_idp_initiated: bool = False  # accept unsolicited responses (IdP portal tiles); off = SP-initiated only
    saml_idp_entity_id: str = ""            # pick this entity from federation metadata with several entities
    saml_metadata_ttl_s: int = 3600         # refetch IdP metadata (certificate rollover); last good copy kept on errors
    saml_max_assertion_lifetime_s: int = 86400   # reject assertions valid for longer (bounds replay-table retention)

    cors_origins: str = "http://localhost:5173"


@lru_cache
def get_settings() -> Settings:
    return Settings()
