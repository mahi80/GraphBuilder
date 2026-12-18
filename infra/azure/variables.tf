variable "subscription_id" {
  type        = string
  default     = ""
  description = "Azure subscription id (or set ARM_SUBSCRIPTION_ID / use `az account set`)"
}

variable "location" {
  type    = string
  default = "centralindia"
}

variable "env" {
  type    = string
  default = "dev"
}

variable "resource_group_name" {
  type        = string
  default     = ""
  description = "Empty = rg-gb-<env>"
}

variable "image_tag" {
  type    = string
  default = "latest"
}

# ── LLM ─────────────────────────────────────────────────────────────────────
variable "llm_provider" {
  type        = string
  default     = "foundry"
  description = "foundry | anthropic | gemini | openai | ollama (self-hosted endpoint)"
}

variable "llm_model" {
  type        = string
  default     = ""
  description = "Foundry: your deployment name (e.g. gpt-ontology-prod)"
}

variable "embedding_model" {
  type        = string
  default     = ""
  description = "Foundry embeddings deployment name (optional; enables hybrid search)"
}

variable "llm_model_routes" {
  type        = string
  default     = ""
  description = "Per-task models, e.g. schema=foundry:gpt-large,extract=foundry:gpt-mini"
}

variable "foundry_base_url" {
  type        = string
  default     = ""
  description = "https://<resource>.openai.azure.com/openai/v1"
}

variable "foundry_resource_id" {
  type        = string
  default     = ""
  description = "Resource id of the Foundry / Azure OpenAI account; the app identity gets foundry_role on it (keyless)"
}

variable "foundry_role" {
  type        = string
  default     = "Azure AI User"
  description = "'Azure AI User' for a Foundry resource, 'Cognitive Services OpenAI User' for an Azure OpenAI resource"
}

variable "foundry_api_key" {
  type        = string
  default     = ""
  sensitive   = true
  description = "Leave empty to use keyless Entra ID (recommended)"
}

variable "anthropic_api_key" {
  type      = string
  default   = ""
  sensitive = true
}

variable "gemini_api_key" {
  type      = string
  default   = ""
  sensitive = true
}

variable "auto_approve_threshold" {
  type    = string
  default = ""
}

# ── access ──────────────────────────────────────────────────────────────────
variable "allowed_cidrs" {
  type        = list(string)
  default     = []
  description = "Restrict the public web app to these ranges (empty = open to the internet)"
}

variable "oidc_issuer" {
  type        = string
  default     = ""
  description = "Entra ID issuer, e.g. https://login.microsoftonline.com/<tenant-id>/v2.0 (empty = built-in login)"
}

variable "oidc_jwks_url" {
  type        = string
  default     = ""
  description = "e.g. https://login.microsoftonline.com/<tenant-id>/discovery/v2.0/keys"
}

variable "oidc_audience" {
  type    = string
  default = ""
}

variable "oidc_client_id" {
  type        = string
  default     = ""
  description = "Application (client) ID of the GraphBuilder app registration (browser SSO)"
}

variable "oidc_client_secret" {
  type        = string
  default     = ""
  sensitive   = true
  description = "Client secret of that app registration (Certificates & secrets)"
}

variable "oidc_role_map" {
  type        = map(string)
  default     = {}
  description = "Entra group object id (or app role value) -> GraphBuilder role (viewer | reviewer | editor | admin)"
}

variable "oidc_default_role" {
  type        = string
  default     = ""
  description = "Role for signed-in users without a mapped group/app role (empty = deny)"
}

variable "public_url" {
  type        = string
  default     = ""
  description = "Custom domain, e.g. https://graphbuilder.contoso.com (default: the Container Apps URL)"
}

variable "alert_webhook_url" {
  type        = string
  default     = ""
  sensitive   = true
  description = "Teams/Slack incoming webhook for monitor alerts"
}

# ── sizing ──────────────────────────────────────────────────────────────────
variable "postgres_sku" {
  type    = string
  default = "B_Standard_B1ms"
}

variable "gremlin_cpu" {
  type    = number
  default = 1
}

variable "gremlin_memory" {
  type    = string
  default = "2Gi"
}

variable "api_max_replicas" {
  type    = number
  default = 3
}

variable "worker_replicas" {
  type    = number
  default = 1
}

variable "web_max_replicas" {
  type    = number
  default = 3
}

variable "extra_env" {
  type        = map(string)
  default     = {}
  description = "Any additional GB_* settings for api and worker (plain values only; secrets go in extra_secrets)"
}

variable "extra_secrets" {
  type        = map(string)
  default     = {}
  sensitive   = true
  description = "Additional secret settings, env name -> value (e.g. GB_OPENAI_API_KEY, GB_SOURCES, GB_OPENMETADATA_TOKEN). Stored in Key Vault and referenced by the apps; set with TF_VAR_extra_secrets, never in tfvars"
}

# ── graph store: Gremlin Server container (default) or Azure Cosmos DB for Apache Gremlin ───────
variable "graph_store" {
  type        = string
  default     = "gremlin_server"
  description = "gremlin_server (single container, small graphs) or cosmos (Azure Cosmos DB for Apache Gremlin)"
  validation {
    condition     = contains(["gremlin_server", "cosmos"], var.graph_store)
    error_message = "graph_store must be gremlin_server or cosmos"
  }
}

variable "cosmos_graphs" {
  type        = list(string)
  default     = []
  description = "Graph containers to create (one per workspace/product), e.g. [\"pdm\", \"cad\", \"alm\"]"
}

variable "cosmos_throughput_mode" {
  type        = string
  default     = "per_graph"
  description = "per_graph (each graph has its own autoscale RU/s) or shared (graphs share the database's RU/s; max 25 graphs per database)"
  validation {
    condition     = contains(["per_graph", "shared"], var.cosmos_throughput_mode)
    error_message = "cosmos_throughput_mode must be per_graph or shared"
  }
}

variable "cosmos_max_throughput" {
  type        = number
  default     = 4000
  description = "Autoscale max RU/s per graph (bulk loads need more; lower it after the initial build)"
}

variable "azure_search_key" {
  type        = string
  default     = ""
  sensitive   = true
  description = "Query/admin key for the existing Azure AI Search indexes (empty = managed identity, role Search Index Data Reader)"
}

variable "vllm_api_key" {
  type        = string
  default     = ""
  sensitive   = true
  description = "API key of a self-hosted vLLM server (infra/azure/gpu)"
}

# ── existing Azure AI Search service (your RAG indexes) ─────────────────────
variable "ai_search_service_id" {
  type        = string
  default     = ""
  description = "Resource ID of the Azure AI Search service that holds your RAG indexes (grants the app read access)"
}

variable "ai_search_entity_index" {
  type        = bool
  default     = false
  description = "Also let GraphBuilder create and write its own 'gb-entities' index on that service (large-scale entity search)"
}

variable "saml_idp_metadata_url" {
  type        = string
  default     = ""
  description = "SAML 2.0 sign-in: your IdP's federation metadata URL (switches the app to SAML; see docs/deploy/sso.md)"
}

variable "saml_role_attribute" {
  type        = string
  default     = ""
  description = "SAML attribute that carries groups/roles (common names such as 'groups' and the Microsoft group claim are tried automatically)"
}

# ── Final judge for retrieval: Cohere Rerank deployed in Azure AI Foundry (serverless API) ──
variable "rerank_url" {
  type        = string
  default     = ""
  description = "Target URL of the Cohere Rerank deployment in Azure AI Foundry (/v2/rerank is added); empty = no reranker"
}

variable "rerank_model" {
  type        = string
  default     = "cohere-rerank-v3.5"
  description = "Model / deployment name sent with each rerank request"
}

variable "rerank_api_key" {
  type        = string
  default     = ""
  sensitive   = true
  description = "Key of the Foundry rerank deployment (stored in Key Vault, read by the apps with the managed identity)"
}

variable "retrieve_rerank" {
  type        = string
  default     = "auto"
  description = "auto (Cohere when rerank_url is set) | off | semantic | cohere"
  validation {
    condition     = contains(["auto", "off", "semantic", "cohere"], var.retrieve_rerank)
    error_message = "retrieve_rerank must be auto, off, semantic or cohere"
  }
}

# ── Index -> graph sync as Container Apps Jobs (initial build + schedule) ──
variable "sync_cron" {
  type        = string
  default     = "30 20 * * *" # 02:00 IST; "" = no scheduled sync job
  description = "UTC cron for the scheduled incremental sync (rag sync --all); empty disables it"
}

variable "sync_timeout_s" {
  type        = number
  default     = 43200
  description = "Max run time of one sync job execution (the sync resumes where it stopped if re-run)"
}

variable "sync_cpu" {
  type    = number
  default = 2
}

variable "sync_memory" {
  type    = string
  default = "4Gi"
}

# ── extra apps: other services deployed into the same Container Apps environment ────────────
variable "extra_apps" {
  description = <<-EOT
    Additional container apps in this environment (e.g. a retrieval service that calls GraphBuilder).
    They share the managed identity, registry, Key Vault and logs, but get only their own settings and secrets.
    Inside the environment, GraphBuilder's API is reachable at http://api.
      image         "" = <name>:<image_tag> in this registry (deploy/azure.sh EXTRA_BUILDS builds it);
                    "repo:tag" = this registry; anything with a registry host is used as is
      env           plain settings; secrets go in extra_app_secrets (values) or random_secret_env (generated)
      file_share    an Azure Files share mounted read-write at mount_path; seed_files (file name -> local path)
                    are uploaded once and never overwritten afterwards (the app may edit them)
  EOT
  type = map(object({
    image             = optional(string, "")
    port              = optional(number, 8000)
    external          = optional(bool, false)
    cpu               = optional(number, 0.5)
    memory            = optional(string, "1Gi")
    min_replicas      = optional(number, 1)
    max_replicas      = optional(number, 3)
    health_path       = optional(string, "/health")
    env               = optional(map(string), {})
    random_secret_env = optional(list(string), [])
    file_share = optional(object({
      mount_path = string
      quota_gb   = optional(number, 1)
      seed_files = optional(map(string), {})
    }))
  }))
  default = {}
  validation {
    condition     = alltrue([for k in keys(var.extra_apps) : can(regex("^[a-z][a-z0-9-]{1,24}$", k)) && !contains(["api", "worker", "web", "gremlin"], k)])
    error_message = "extra_apps names: lowercase letters, digits and '-', 2-25 characters, not api/worker/web/gremlin"
  }
}

variable "extra_app_secrets" {
  type        = map(map(string))
  default     = {}
  sensitive   = true
  description = "Secret settings per extra app: app -> {ENV_NAME = value}. Stored in Key Vault; set with TF_VAR_extra_app_secrets, never in tfvars"
}

variable "extra_search_service_ids" {
  type        = list(string)
  default     = []
  description = "More Azure AI Search services (resource ids) the app identity may read (Search Index Data Reader), e.g. when indexes span several services"
}
