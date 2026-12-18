# GraphBuilder on Azure: Container Apps (web, api, worker, gremlin) + PostgreSQL Flexible Server + Azure Files
# + Container Registry + Key Vault. One user-assigned managed identity reads Key Vault secrets and calls Microsoft
# Foundry, Azure AI Search and ACR without keys. (Cosmos DB for Apache Gremlin only accepts keys: its key is
# generated into Key Vault, never into tfvars or app settings.)
#
#   web     public HTTPS ingress (Next.js; proxies /api to the api app inside the environment)
#   api     internal only (FastAPI)
#   worker  no ingress (background extraction / monitor agent)
#   gremlin internal only (Gremlin Server, graph persisted on Azure Files)

terraform {
  required_version = ">= 1.6"
  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = "~> 4.42" } # rbac_authorization_enabled on Key Vault
    random  = { source = "hashicorp/random", version = "~> 3.6" }
    time    = { source = "hashicorp/time", version = "~> 0.11" }
  }
}

provider "azurerm" {
  features {}
  subscription_id = var.subscription_id != "" ? var.subscription_id : null
}

resource "random_string" "suffix" {
  length  = 6
  upper   = false
  special = false
}

locals {
  name   = "gb-${var.env}"
  suffix = random_string.suffix.result
  tags   = { app = "graphbuilder", env = var.env }
}

resource "azurerm_resource_group" "this" {
  name     = var.resource_group_name != "" ? var.resource_group_name : "rg-${local.name}"
  location = var.location
  tags     = local.tags
}

resource "azurerm_log_analytics_workspace" "this" {
  name                = "log-${local.name}-${local.suffix}"
  location            = azurerm_resource_group.this.location
  resource_group_name = azurerm_resource_group.this.name
  sku                 = "PerGB2018"
  retention_in_days   = 30
  tags                = local.tags
}

# ── identity: pulls images, calls Foundry keylessly ──────────────────────────
resource "azurerm_user_assigned_identity" "app" {
  name                = "id-${local.name}"
  location            = azurerm_resource_group.this.location
  resource_group_name = azurerm_resource_group.this.name
  tags                = local.tags
}

resource "azurerm_container_registry" "this" {
  name                = "acrgraphbuilder${local.suffix}"
  location            = azurerm_resource_group.this.location
  resource_group_name = azurerm_resource_group.this.name
  sku                 = "Basic"
  admin_enabled       = false
  tags                = local.tags
}

resource "azurerm_role_assignment" "acr_pull" {
  scope                = azurerm_container_registry.this.id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.app.principal_id
}

# Keyless access to your Foundry / Azure OpenAI resource (skipped if foundry_resource_id is empty)
resource "azurerm_role_assignment" "foundry" {
  count                = var.foundry_resource_id != "" ? 1 : 0
  scope                = var.foundry_resource_id
  role_definition_name = var.foundry_role
  principal_id         = azurerm_user_assigned_identity.app.principal_id
}

# ── PostgreSQL ───────────────────────────────────────────────────────────────
# ── Key Vault: every app secret lives here; Container Apps read them with the managed identity ──
data "azurerm_client_config" "current" {}

resource "azurerm_key_vault" "this" {
  name                       = "kv-gb-${local.suffix}"
  location                   = azurerm_resource_group.this.location
  resource_group_name        = azurerm_resource_group.this.name
  tenant_id                  = data.azurerm_client_config.current.tenant_id
  sku_name                   = "standard"
  rbac_authorization_enabled = true # access by Azure RBAC roles, no access policies
  purge_protection_enabled   = var.env == "prod"
  soft_delete_retention_days = 7
  tags                       = local.tags
}

resource "azurerm_role_assignment" "kv_app_reader" {
  scope                = azurerm_key_vault.this.id
  role_definition_name = "Key Vault Secrets User" # the app can read secret values, nothing else
  principal_id         = azurerm_user_assigned_identity.app.principal_id
}

resource "azurerm_role_assignment" "kv_deployer" {
  scope                = azurerm_key_vault.this.id
  role_definition_name = "Key Vault Secrets Officer" # whoever runs Terraform writes the secrets
  principal_id         = data.azurerm_client_config.current.object_id
}

resource "time_sleep" "kv_rbac" { # Azure RBAC takes a moment to propagate
  depends_on      = [azurerm_role_assignment.kv_app_reader, azurerm_role_assignment.kv_deployer]
  create_duration = "60s"
}

resource "azurerm_key_vault_secret" "app" {
  for_each     = local.secret_names
  name         = each.value
  value        = local.secrets[each.value]
  key_vault_id = azurerm_key_vault.this.id
  depends_on   = [time_sleep.kv_rbac]
}

# ── read access to your existing Azure AI Search indexes (managed identity, no keys) ──
resource "azurerm_role_assignment" "search_reader" {
  count                = var.ai_search_service_id != "" ? 1 : 0
  scope                = var.ai_search_service_id
  role_definition_name = "Search Index Data Reader"
  principal_id         = azurerm_user_assigned_identity.app.principal_id
}

resource "azurerm_role_assignment" "search_entity_writer" {
  for_each             = var.ai_search_service_id != "" && var.ai_search_entity_index ? toset(["Search Index Data Contributor", "Search Service Contributor"]) : toset([])
  scope                = var.ai_search_service_id
  role_definition_name = each.value
  principal_id         = azurerm_user_assigned_identity.app.principal_id
}

resource "random_password" "db" {
  length  = 32
  special = false
}

resource "azurerm_postgresql_flexible_server" "this" {
  name                          = "psql-${local.name}-${local.suffix}"
  location                      = azurerm_resource_group.this.location
  resource_group_name           = azurerm_resource_group.this.name
  version                       = "16"
  administrator_login           = "gbadmin"
  administrator_password        = random_password.db.result
  sku_name                      = var.postgres_sku
  storage_mb                    = 32768
  backup_retention_days         = 7
  public_network_access_enabled = true
  tags                          = local.tags

  lifecycle {
    ignore_changes = [zone, high_availability[0].standby_availability_zone]
  }
}

# Allow Azure services (Container Apps) to connect. For production, use VNet integration instead.
resource "azurerm_postgresql_flexible_server_firewall_rule" "azure" {
  name             = "allow-azure-services"
  server_id        = azurerm_postgresql_flexible_server.this.id
  start_ip_address = "0.0.0.0"
  end_ip_address   = "0.0.0.0"
}

resource "azurerm_postgresql_flexible_server_database" "app" {
  name      = "graphbuilder"
  server_id = azurerm_postgresql_flexible_server.this.id
  charset   = "UTF8"
  collation = "en_US.utf8"
}

# ── Azure Files: graph data, bulk inbox, ontology cache ─────────────────────
resource "azurerm_storage_account" "this" {
  name                            = "stgraphbuilder${local.suffix}"
  location                        = azurerm_resource_group.this.location
  resource_group_name             = azurerm_resource_group.this.name
  account_tier                    = "Standard"
  account_replication_type        = var.env == "prod" ? "ZRS" : "LRS"
  min_tls_version                 = "TLS1_2"
  allow_nested_items_to_be_public = false
  tags                            = local.tags
}

# Blob container for exports (OKF bundles, index profiles); the app writes with its managed identity
resource "azurerm_storage_container" "exports" {
  name                  = "graphbuilder-exports"
  storage_account_id    = azurerm_storage_account.this.id
  container_access_type = "private"
}

resource "azurerm_role_assignment" "blob_writer" {
  scope                = azurerm_storage_account.this.id # dedicated account; narrow to the container if you share it
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = azurerm_user_assigned_identity.app.principal_id
}

resource "azurerm_storage_share" "share" {
  for_each           = { graphdata = 50, inbox = 200, ontocache = 10 }
  name               = each.key
  storage_account_id = azurerm_storage_account.this.id
  quota              = each.value
}

# ── Container Apps environment ──────────────────────────────────────────────
resource "azurerm_container_app_environment" "this" {
  name                       = "cae-${local.name}"
  location                   = azurerm_resource_group.this.location
  resource_group_name        = azurerm_resource_group.this.name
  log_analytics_workspace_id = azurerm_log_analytics_workspace.this.id
  tags                       = local.tags
}

resource "azurerm_container_app_environment_storage" "share" {
  for_each                     = azurerm_storage_share.share
  name                         = each.key
  container_app_environment_id = azurerm_container_app_environment.this.id
  account_name                 = azurerm_storage_account.this.name
  share_name                   = each.value.name
  access_key                   = azurerm_storage_account.this.primary_access_key
  access_mode                  = "ReadWrite"
}

# ── app settings ─────────────────────────────────────────────────────────────
resource "random_password" "session" {
  length  = 64
  special = false
}

resource "random_password" "admin" {
  length  = 20
  special = false
}

locals {
  registry = azurerm_container_registry.this.login_server
  base_env = {
    GB_ENV                    = var.env == "prod" ? "prod" : "dev"
    GB_GRAPH_BACKEND          = var.graph_store == "cosmos" ? "cosmos" : "gremlin"
    GB_GREMLIN_URL            = var.graph_store == "cosmos" ? "" : "ws://gremlin/gremlin"
    GB_COSMOS_GREMLIN_HOST    = var.graph_store == "cosmos" ? "${azurerm_cosmosdb_account.graph[0].name}.gremlin.cosmos.azure.com" : ""
    GB_COSMOS_DATABASE        = var.graph_store == "cosmos" ? "graphbuilder" : ""
    GB_RAG_SOURCES_FILE       = "/data/inbox/rag-sources.yaml" # upload to the inbox file share
    GB_INLINE_WORKER          = "false"
    GB_LLM_PROVIDER           = var.llm_provider
    GB_LLM_MODEL              = var.llm_model
    GB_EMBEDDING_MODEL        = var.embedding_model
    GB_LLM_MODEL_ROUTES       = var.llm_model_routes
    GB_FOUNDRY_BASE_URL       = var.foundry_base_url
    GB_AUTH_MODE              = var.saml_idp_metadata_url != "" ? "saml" : (var.oidc_issuer == "" ? "local" : "oidc")
    GB_SAML_IDP_METADATA      = var.saml_idp_metadata_url
    GB_SAML_ROLE_ATTRIBUTE    = var.saml_role_attribute
    GB_OIDC_ISSUER            = var.oidc_issuer
    GB_OIDC_JWKS_URL          = var.oidc_jwks_url
    GB_OIDC_AUDIENCE          = var.oidc_audience
    GB_OIDC_ROLES_CLAIM       = "roles" # Entra ID app roles: viewer | reviewer | editor | admin
    GB_OIDC_CLIENT_ID         = var.oidc_client_id
    GB_OIDC_ROLE_MAP          = length(var.oidc_role_map) > 0 ? jsonencode(var.oidc_role_map) : ""
    GB_OIDC_DEFAULT_ROLE      = var.oidc_default_role
    GB_PUBLIC_URL             = var.public_url != "" ? var.public_url : "https://web.${azurerm_container_app_environment.this.default_domain}"
    GB_ENTITY_SEARCH          = var.ai_search_entity_index ? "azure_search" : ""
    GB_ENTITY_SEARCH_ENDPOINT = var.ai_search_entity_index && var.ai_search_service_id != "" ? "https://${element(split("/", var.ai_search_service_id), 8)}.search.windows.net" : ""
    GB_RERANK_URL             = var.rerank_url
    GB_RERANK_MODEL           = var.rerank_url != "" ? var.rerank_model : ""
    GB_RETRIEVE_RERANK        = var.retrieve_rerank
    GB_REDACT_PII             = "true"
    GB_AUTO_APPROVE_THRESHOLD = var.auto_approve_threshold
    GB_INBOX_DIR              = "/data/inbox"
    GB_SYNC_CRON              = var.sync_cron # shown in the admin console
    GB_BLOB_ACCOUNT_URL       = azurerm_storage_account.this.primary_blob_endpoint
    GB_BLOB_CONTAINER         = azurerm_storage_container.exports.name
    GB_ONTOLOGY_CACHE_DIR     = "/data/ontology-cache"
    AZURE_CLIENT_ID           = azurerm_user_assigned_identity.app.client_id # DefaultAzureCredential -> this identity
  }
  app_env = { for k, v in merge(local.base_env, var.extra_env) : k => v if v != "" }

  secrets = merge(
    {
      "database-url" = "postgresql+psycopg://gbadmin:${random_password.db.result}@${azurerm_postgresql_flexible_server.this.fqdn}:5432/graphbuilder?sslmode=require"
      "secret-key"   = random_password.session.result
      "local-users"  = "admin:${random_password.admin.result}:admin"
    },
    var.foundry_api_key != "" ? { "foundry-api-key" = var.foundry_api_key } : {},
    var.anthropic_api_key != "" ? { "anthropic-api-key" = var.anthropic_api_key } : {},
    var.gemini_api_key != "" ? { "gemini-api-key" = var.gemini_api_key } : {},
    var.alert_webhook_url != "" ? { "alert-webhook" = var.alert_webhook_url } : {},
    var.graph_store == "cosmos" ? { "cosmos-key" = azurerm_cosmosdb_account.graph[0].primary_key } : {},
    var.azure_search_key != "" ? { "azure-search-key" = var.azure_search_key } : {},
    var.vllm_api_key != "" ? { "vllm-api-key" = var.vllm_api_key } : {},
    var.oidc_client_secret != "" ? { "oidc-client-secret" = var.oidc_client_secret } : {},
    var.rerank_api_key != "" ? { "rerank-api-key" = var.rerank_api_key } : {},
    { for k, v in var.extra_secrets : "x-${lower(replace(k, "_", "-"))}" => v },
  )
  secret_env = merge(
    { GB_DATABASE_URL = "database-url", GB_SECRET_KEY = "secret-key", GB_LOCAL_USERS = "local-users" },
    var.foundry_api_key != "" ? { GB_FOUNDRY_API_KEY = "foundry-api-key" } : {},
    var.anthropic_api_key != "" ? { GB_ANTHROPIC_API_KEY = "anthropic-api-key" } : {},
    var.gemini_api_key != "" ? { GB_GEMINI_API_KEY = "gemini-api-key" } : {},
    var.alert_webhook_url != "" ? { GB_ALERT_WEBHOOK_URL = "alert-webhook" } : {},
    var.graph_store == "cosmos" ? { GB_COSMOS_KEY = "cosmos-key" } : {},
    var.azure_search_key != "" ? { GB_AZURE_SEARCH_KEY = "azure-search-key" } : {},
    var.vllm_api_key != "" ? { GB_VLLM_API_KEY = "vllm-api-key" } : {},
    var.oidc_client_secret != "" ? { GB_OIDC_CLIENT_SECRET = "oidc-client-secret" } : {},
    var.rerank_api_key != "" ? { GB_RERANK_API_KEY = "rerank-api-key" } : {},
    { for k in nonsensitive(keys(var.extra_secrets)) : k => "x-${lower(replace(k, "_", "-"))}" },
  )
  secret_names = nonsensitive(toset(keys(local.secrets)))
}

# ── Cosmos DB for Apache Gremlin (graph_store = "cosmos") ───────────────────
resource "azurerm_cosmosdb_account" "graph" {
  count               = var.graph_store == "cosmos" ? 1 : 0
  name                = "gb-graph-${local.suffix}"
  location            = azurerm_resource_group.this.location
  resource_group_name = azurerm_resource_group.this.name
  offer_type          = "Standard"
  kind                = "GlobalDocumentDB"
  tags                = local.tags
  capabilities {
    name = "EnableGremlin"
  }
  consistency_policy {
    consistency_level = "Session" # read-your-own-writes (Cosmos Gremlin has no transactions)
  }
  geo_location {
    location          = azurerm_resource_group.this.location
    failover_priority = 0
  }
}

resource "azurerm_cosmosdb_gremlin_database" "graph" {
  count               = var.graph_store == "cosmos" ? 1 : 0
  name                = "graphbuilder"
  resource_group_name = azurerm_resource_group.this.name
  account_name        = azurerm_cosmosdb_account.graph[0].name
  dynamic "autoscale_settings" {
    for_each = var.cosmos_throughput_mode == "shared" ? [1] : []
    content {
      max_throughput = var.cosmos_max_throughput
    }
  }
}

resource "azurerm_cosmosdb_gremlin_graph" "graph" {
  for_each              = var.graph_store == "cosmos" ? toset(var.cosmos_graphs) : toset([])
  name                  = each.value
  resource_group_name   = azurerm_resource_group.this.name
  account_name          = azurerm_cosmosdb_account.graph[0].name
  database_name         = azurerm_cosmosdb_gremlin_database.graph[0].name
  partition_key_path    = "/pk" # GraphBuilder writes a hash bucket of the id here
  partition_key_version = 2
  dynamic "autoscale_settings" {
    for_each = var.cosmos_throughput_mode == "per_graph" ? [1] : []
    content {
      max_throughput = var.cosmos_max_throughput
    }
  }
}

# ── gremlin ──────────────────────────────────────────────────────────────────
resource "azurerm_container_app" "gremlin" {
  count = var.graph_store == "cosmos" ? 0 : 1

  name                         = "gremlin"
  container_app_environment_id = azurerm_container_app_environment.this.id
  resource_group_name          = azurerm_resource_group.this.name
  revision_mode                = "Single"
  tags                         = local.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.app.id]
  }
  registry {
    server   = local.registry
    identity = azurerm_user_assigned_identity.app.id
  }
  ingress {
    external_enabled = false
    target_port      = 8182
    transport        = "http" # websocket upgrade for the Gremlin protocol
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }
  template {
    min_replicas = 1
    max_replicas = 1 # TinkerGraph is single-node
    container {
      name   = "gremlin"
      image  = "${local.registry}/graphbuilder-gremlin:${var.image_tag}"
      cpu    = var.gremlin_cpu
      memory = var.gremlin_memory
      volume_mounts {
        name = "graphdata"
        path = "/opt/gremlin-server/data"
      }
    }
    volume {
      name         = "graphdata"
      storage_type = "AzureFile"
      storage_name = azurerm_container_app_environment_storage.share["graphdata"].name
    }
  }
  depends_on = [azurerm_role_assignment.acr_pull]
}

# ── api ──────────────────────────────────────────────────────────────────────
resource "azurerm_container_app" "api" {
  name                         = "api"
  container_app_environment_id = azurerm_container_app_environment.this.id
  resource_group_name          = azurerm_resource_group.this.name
  revision_mode                = "Single"
  tags                         = local.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.app.id]
  }
  registry {
    server   = local.registry
    identity = azurerm_user_assigned_identity.app.id
  }
  dynamic "secret" {
    for_each = local.secret_names
    content {
      name                = secret.value
      key_vault_secret_id = azurerm_key_vault_secret.app[secret.value].versionless_id
      identity            = azurerm_user_assigned_identity.app.id
    }
  }
  ingress {
    external_enabled = false
    target_port      = 8000
    transport        = "http"
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }
  template {
    min_replicas = 1
    max_replicas = var.api_max_replicas
    container {
      name   = "api"
      image  = "${local.registry}/graphbuilder-api:${var.image_tag}"
      cpu    = 1
      memory = "2Gi"
      dynamic "env" {
        for_each = local.app_env
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = local.secret_env
        content {
          name        = env.key
          secret_name = env.value
        }
      }
      liveness_probe {
        transport = "HTTP"
        port      = 8000
        path      = "/api/health"
      }
      volume_mounts {
        name = "inbox"
        path = "/data/inbox"
      }
      volume_mounts {
        name = "ontocache"
        path = "/data/ontology-cache"
      }
    }
    volume {
      name         = "inbox"
      storage_type = "AzureFile"
      storage_name = azurerm_container_app_environment_storage.share["inbox"].name
    }
    volume {
      name         = "ontocache"
      storage_type = "AzureFile"
      storage_name = azurerm_container_app_environment_storage.share["ontocache"].name
    }
  }
  depends_on = [azurerm_role_assignment.acr_pull, azurerm_container_app.gremlin, azurerm_cosmosdb_gremlin_graph.graph, time_sleep.kv_rbac]
}

# ── worker ───────────────────────────────────────────────────────────────────
resource "azurerm_container_app" "worker" {
  name                         = "worker"
  container_app_environment_id = azurerm_container_app_environment.this.id
  resource_group_name          = azurerm_resource_group.this.name
  revision_mode                = "Single"
  tags                         = local.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.app.id]
  }
  registry {
    server   = local.registry
    identity = azurerm_user_assigned_identity.app.id
  }
  dynamic "secret" {
    for_each = local.secret_names
    content {
      name                = secret.value
      key_vault_secret_id = azurerm_key_vault_secret.app[secret.value].versionless_id
      identity            = azurerm_user_assigned_identity.app.id
    }
  }
  template {
    min_replicas = var.worker_replicas
    max_replicas = var.worker_replicas
    container {
      name    = "worker"
      image   = "${local.registry}/graphbuilder-api:${var.image_tag}"
      command = ["python", "-m", "graphbuilder.worker"]
      cpu     = 1
      memory  = "2Gi"
      dynamic "env" {
        for_each = local.app_env
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = local.secret_env
        content {
          name        = env.key
          secret_name = env.value
        }
      }
      volume_mounts {
        name = "inbox"
        path = "/data/inbox"
      }
      volume_mounts {
        name = "ontocache"
        path = "/data/ontology-cache"
      }
    }
    volume {
      name         = "inbox"
      storage_type = "AzureFile"
      storage_name = azurerm_container_app_environment_storage.share["inbox"].name
    }
    volume {
      name         = "ontocache"
      storage_type = "AzureFile"
      storage_name = azurerm_container_app_environment_storage.share["ontocache"].name
    }
  }
  depends_on = [azurerm_role_assignment.acr_pull, azurerm_container_app.gremlin, azurerm_cosmosdb_gremlin_graph.graph, time_sleep.kv_rbac]
}

# ── web (public) ─────────────────────────────────────────────────────────────
resource "azurerm_container_app" "web" {
  name                         = "web"
  container_app_environment_id = azurerm_container_app_environment.this.id
  resource_group_name          = azurerm_resource_group.this.name
  revision_mode                = "Single"
  tags                         = local.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.app.id]
  }
  registry {
    server   = local.registry
    identity = azurerm_user_assigned_identity.app.id
  }
  ingress {
    external_enabled = true
    target_port      = 3000
    transport        = "auto"
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
    dynamic "ip_security_restriction" {
      for_each = var.allowed_cidrs
      content {
        name             = "allow-${replace(ip_security_restriction.value, "/[./]/", "-")}"
        action           = "Allow"
        ip_address_range = ip_security_restriction.value
      }
    }
  }
  template {
    min_replicas = 1
    max_replicas = var.web_max_replicas
    container {
      name   = "web"
      image  = "${local.registry}/graphbuilder-web:${var.image_tag}"
      cpu    = 0.5
      memory = "1Gi"
    }
  }
  depends_on = [azurerm_role_assignment.acr_pull, azurerm_container_app.api]
}

# ── Index -> graph sync as Container Apps Jobs ────────────────────────────────────────────────────────────────
# gb-sync-manual: start it for the initial build (portal, az CLI, ADF): `rag sync --all` in-process, same identity,
#   Key Vault secrets and private network as the apps. Per product line: override the command at start time with
#   `python -m graphbuilder.cli rag sync --all --ws <workspace>` and start several executions in parallel.
# gb-sync-nightly: the same command on var.sync_cron; incremental (only new / changed / removed chunks).
# A non-zero exit (any index failed) marks the execution failed, so schedulers and alerts see it.
resource "azurerm_container_app_job" "sync" {
  for_each                     = merge({ manual = "" }, var.sync_cron != "" ? { nightly = var.sync_cron } : {})
  name                         = "gb-sync-${each.key}"
  location                     = azurerm_resource_group.this.location
  resource_group_name          = azurerm_resource_group.this.name
  container_app_environment_id = azurerm_container_app_environment.this.id
  replica_timeout_in_seconds   = var.sync_timeout_s
  replica_retry_limit          = 1
  tags                         = local.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.app.id]
  }
  registry {
    server   = local.registry
    identity = azurerm_user_assigned_identity.app.id
  }
  dynamic "secret" {
    for_each = local.secret_names
    content {
      name                = secret.value
      key_vault_secret_id = azurerm_key_vault_secret.app[secret.value].versionless_id
      identity            = azurerm_user_assigned_identity.app.id
    }
  }
  dynamic "manual_trigger_config" {
    for_each = each.value == "" ? [1] : []
    content {
      parallelism              = 1
      replica_completion_count = 1
    }
  }
  dynamic "schedule_trigger_config" {
    for_each = each.value != "" ? [1] : []
    content {
      cron_expression          = each.value
      parallelism              = 1
      replica_completion_count = 1
    }
  }
  template {
    container {
      name    = "sync"
      image   = "${local.registry}/graphbuilder-api:${var.image_tag}"
      command = ["python", "-m", "graphbuilder.cli", "rag", "sync", "--all"]
      cpu     = var.sync_cpu
      memory  = var.sync_memory
      dynamic "env" {
        for_each = local.app_env
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = local.secret_env
        content {
          name        = env.key
          secret_name = env.value
        }
      }
      volume_mounts {
        name = "inbox"
        path = "/data/inbox"
      }
    }
    volume {
      name         = "inbox"
      storage_type = "AzureFile"
      storage_name = azurerm_container_app_environment_storage.share["inbox"].name
    }
  }
  depends_on = [azurerm_role_assignment.acr_pull, azurerm_cosmosdb_gremlin_graph.graph, time_sleep.kv_rbac]
}

# ── extra apps (var.extra_apps): other services in this environment ─────────────────────────
locals {
  extra_shares = { for k, a in var.extra_apps : k => a.file_share if a.file_share != null }
  extra_seed_files = merge([
    for k, s in local.extra_shares : { for f, src in s.seed_files : "${k}/${f}" => { app = k, name = f, source = src } }
  ]...)
  # app -> secret env names given in extra_app_secrets (names only; values stay sensitive)
  extra_given = { for app in nonsensitive(keys(var.extra_app_secrets)) : app => nonsensitive(keys(var.extra_app_secrets[app])) }
  extra_secret_values = merge(
    merge([for app, envs in local.extra_given : { for env in envs : "xa-${app}-${lower(replace(env, "_", "-"))}" => { app = app, env = env, given = true } }]...),
    merge([for app, a in var.extra_apps : {
      for env in a.random_secret_env : "xa-${app}-${lower(replace(env, "_", "-"))}" => { app = app, env = env, given = false }
      if !contains(lookup(local.extra_given, app, []), env)
    }]...),
  )
}

resource "azurerm_role_assignment" "extra_search_reader" {
  for_each             = toset(var.extra_search_service_ids)
  scope                = each.value
  role_definition_name = "Search Index Data Reader"
  principal_id         = azurerm_user_assigned_identity.app.principal_id
}

resource "random_password" "extra" {
  for_each = { for k, v in local.extra_secret_values : k => v if !v.given }
  length   = 48
  special  = false
}

resource "azurerm_key_vault_secret" "extra" {
  for_each     = local.extra_secret_values
  name         = each.key
  value        = each.value.given ? var.extra_app_secrets[each.value.app][each.value.env] : random_password.extra[each.key].result
  key_vault_id = azurerm_key_vault.this.id
  depends_on   = [time_sleep.kv_rbac]
}

resource "azurerm_storage_share" "extra" {
  for_each           = local.extra_shares
  name               = "xa-${each.key}"
  storage_account_id = azurerm_storage_account.this.id
  quota              = each.value.quota_gb
}

# Uploaded once: later edits by the app (e.g. config saved from its admin UI) are never overwritten.
resource "azurerm_storage_share_file" "extra_seed" {
  for_each          = local.extra_seed_files
  name              = each.value.name
  storage_share_url = azurerm_storage_share.extra[each.value.app].url
  source            = each.value.source
  lifecycle {
    ignore_changes = all
  }
}

resource "azurerm_container_app_environment_storage" "extra" {
  for_each                     = azurerm_storage_share.extra
  name                         = each.value.name
  container_app_environment_id = azurerm_container_app_environment.this.id
  account_name                 = azurerm_storage_account.this.name
  share_name                   = each.value.name
  access_key                   = azurerm_storage_account.this.primary_access_key
  access_mode                  = "ReadWrite"
}

resource "azurerm_container_app" "extra" {
  for_each                     = var.extra_apps
  name                         = each.key
  container_app_environment_id = azurerm_container_app_environment.this.id
  resource_group_name          = azurerm_resource_group.this.name
  revision_mode                = "Single"
  tags                         = merge(local.tags, { component = each.key })

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.app.id]
  }
  registry {
    server   = local.registry
    identity = azurerm_user_assigned_identity.app.id
  }
  dynamic "secret" {
    for_each = { for k, v in local.extra_secret_values : k => v if v.app == each.key }
    content {
      name                = secret.key
      key_vault_secret_id = azurerm_key_vault_secret.extra[secret.key].versionless_id
      identity            = azurerm_user_assigned_identity.app.id
    }
  }
  ingress {
    external_enabled = each.value.external
    target_port      = each.value.port
    transport        = "auto"
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
    dynamic "ip_security_restriction" {
      for_each = each.value.external ? var.allowed_cidrs : []
      content {
        name             = "allow-${replace(ip_security_restriction.value, "/[./]/", "-")}"
        action           = "Allow"
        ip_address_range = ip_security_restriction.value
      }
    }
  }
  template {
    min_replicas = each.value.min_replicas
    max_replicas = each.value.max_replicas
    container {
      name = each.key
      image = (each.value.image == "" ? "${local.registry}/${each.key}:${var.image_tag}" :
      (length(split("/", each.value.image)) > 1 && strcontains(split("/", each.value.image)[0], ".") ? each.value.image : "${local.registry}/${each.value.image}"))
      cpu    = each.value.cpu
      memory = each.value.memory
      dynamic "env" {
        for_each = merge({ AZURE_CLIENT_ID = azurerm_user_assigned_identity.app.client_id }, each.value.env)
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = { for k, v in local.extra_secret_values : v.env => k if v.app == each.key }
        content {
          name        = env.key
          secret_name = env.value
        }
      }
      liveness_probe {
        transport = "HTTP"
        port      = each.value.port
        path      = each.value.health_path
      }
      dynamic "volume_mounts" {
        for_each = each.value.file_share != null ? [each.value.file_share] : []
        content {
          name = "share"
          path = volume_mounts.value.mount_path
        }
      }
    }
    dynamic "volume" {
      for_each = each.value.file_share != null ? [1] : []
      content {
        name         = "share"
        storage_type = "AzureFile"
        storage_name = azurerm_container_app_environment_storage.extra[each.key].name
      }
    }
  }
  depends_on = [azurerm_role_assignment.acr_pull, azurerm_storage_share_file.extra_seed, time_sleep.kv_rbac]
}
