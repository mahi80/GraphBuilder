variable "region" {
  type    = string
  default = "ap-south-1"
}

variable "env" {
  type    = string
  default = "dev"
}

variable "vpc_id" { type = string }

variable "private_subnet_ids" {
  type        = list(string)
  description = "At least 2 private subnets in different AZs (Neptune, RDS, ECS tasks)"
}

variable "public_subnet_ids" {
  type        = list(string)
  description = "Public subnets for the ALB"
}

variable "allowed_cidrs" {
  type        = list(string)
  default     = ["0.0.0.0/0"]
  description = "Who can reach the ALB (restrict to your corporate ranges / VPN)"
}

variable "certificate_arn" {
  type        = string
  default     = ""
  description = "ACM certificate for HTTPS; empty = HTTP only (dev)"
}

variable "image_tag" {
  type    = string
  default = "latest"
}

variable "neptune_engine_version" {
  type    = string
  default = "1.3.2.1"
}

variable "neptune_serverless" {
  type    = bool
  default = true
}

variable "neptune_min_ncu" {
  type    = number
  default = 1
}

variable "neptune_max_ncu" {
  type    = number
  default = 16
}

variable "neptune_instance_class" {
  type    = string
  default = "db.r6g.large"
}

variable "neptune_instances" {
  type        = number
  default     = 1
  description = "1 writer; add more for read replicas / HA"
}

variable "db_instance_class" {
  type    = string
  default = "db.t4g.medium"
}

variable "llm_provider" {
  type        = string
  default     = "bedrock"
  description = "bedrock | foundry | anthropic | openai | gemini (set API keys via extra_env or Secrets Manager)"
}

variable "llm_model" {
  type        = string
  default     = "anthropic.claude-3-5-sonnet-20240620-v1:0"
  description = "Default model (Bedrock model id, or deployment/model name for other providers)"
}

variable "embedding_model" {
  type    = string
  default = "amazon.titan-embed-text-v2:0"
}

variable "llm_model_routes" {
  type        = string
  default     = ""
  description = "Optional per-task models, e.g. schema=bedrock:<model>,extract=bedrock:<cheaper-model>"
}

variable "auto_approve_threshold" {
  type        = string
  default     = ""
  description = "e.g. \"0.95\"; empty = every fact needs human review"
}

variable "extra_env" {
  type        = map(string)
  default     = {}
  description = "Any additional GB_* settings for api and worker, e.g. { GB_CHUNK_SIZE = \"2000\" }"
}

variable "oidc_issuer" {
  type        = string
  default     = ""
  description = "e.g. https://cognito-idp.ap-south-1.amazonaws.com/<pool-id>; empty disables auth (dev only)"
}

variable "oidc_audience" {
  type    = string
  default = ""
}

variable "oidc_client_id" {
  type        = string
  default     = ""
  description = "App client id (Cognito app client / Entra / Okta web app) for browser SSO"
}

variable "oidc_client_secret" {
  type        = string
  default     = ""
  sensitive   = true
  description = "Client secret of that app client (stored in Secrets Manager)"
}

variable "oidc_roles_claim" {
  type        = string
  default     = "cognito:groups"
  description = "Claim holding groups/roles (cognito:groups for Cognito, groups or roles for Entra/Okta)"
}

variable "oidc_role_map" {
  type        = map(string)
  default     = {}
  description = "Group name/id -> GraphBuilder role (viewer | reviewer | editor | admin)"
}

variable "oidc_default_role" {
  type        = string
  default     = ""
  description = "Role for signed-in users without a mapped group (empty = deny)"
}

variable "public_url" {
  type        = string
  default     = ""
  description = "Custom domain, e.g. https://graphbuilder.example.com (default: the load balancer URL)"
}

variable "api_count" {
  type    = number
  default = 2
}

variable "worker_count" {
  type    = number
  default = 1
}

variable "web_count" {
  type    = number
  default = 2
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

# ── existing Amazon OpenSearch indexes (your RAG indexes) ───────────────────
variable "opensearch_domain_arns" {
  type        = list(string)
  default     = []
  description = "ARNs of OpenSearch Service domains holding your RAG indexes (grants the app read access)"
}

variable "opensearch_collection_arns" {
  type        = list(string)
  default     = []
  description = "ARNs of OpenSearch Serverless collections holding your RAG indexes"
}

variable "rag_sources_s3_uri" {
  type        = string
  default     = ""
  description = "s3://bucket/path/rag-sources.yaml describing your RAG indexes (the app reads it with its task role)"
}
