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
    graph_backend: Literal["memory", "gremlin", "neptune"] = "memory"
    gremlin_url: str = "ws://localhost:8182/gremlin"
    neptune_endpoint: str = ""
    neptune_port: int = 8182
    neptune_iam_auth: bool = True
    aws_region: str = "ap-south-1"

    # LLM
    llm_provider: Literal["bedrock", "openai", "ollama", "anthropic", "gemini", "foundry", "fake"] = "fake"
    llm_model: str = ""  # empty = provider default (see llm.DEFAULT_MODELS)
    embedding_model: str = ""  # empty = lexical retrieval only
    openai_base_url: str = "https://api.openai.com/v1"
    openai_api_key: str = ""
    azure_api_version: str = ""  # set to use Azure OpenAI (base_url = https://<res>.openai.azure.com/openai/deployments/<dep>)
    # Azure AI Foundry / Azure OpenAI (v1 API). Model = deployment name. No key -> keyless Entra ID.
    foundry_base_url: str = ""          # https://<resource>.openai.azure.com/openai/v1
    foundry_api_key: str = ""
    foundry_scope: str = "https://cognitiveservices.azure.com/.default"
    # Anthropic (Claude) and Google Gemini
    anthropic_api_key: str = ""
    anthropic_base_url: str = "https://api.anthropic.com"
    gemini_api_key: str = ""
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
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
    auth_mode: Literal["none", "local", "oidc"] = "none"
    # "user:password:role,user2:password2:role2" — passwords may be plain (demo) or pbkdf2$<iter>$<salt>$<hex>
    local_users: str = "demo:demo:admin"
    secret_key: str = "change-me-in-production-use-a-long-random-value"
    session_hours: int = 12
    oidc_jwks_url: str = ""
    oidc_issuer: str = ""
    oidc_audience: str = ""
    oidc_roles_claim: str = "cognito:groups"

    cors_origins: str = "http://localhost:5173"


@lru_cache
def get_settings() -> Settings:
    return Settings()
