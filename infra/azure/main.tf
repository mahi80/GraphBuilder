# GraphBuilder on Azure: Container Apps (web, api, worker, gremlin) + PostgreSQL Flexible Server + Azure Files
# + Container Registry, with a user-assigned managed identity for keyless Microsoft Foundry access.
#
#   web     public HTTPS ingress (Next.js; proxies /api to the api app inside the environment)
#   api     internal only (FastAPI)
#   worker  no ingress (background extraction / monitor agent)
#   gremlin internal only (Gremlin Server, graph persisted on Azure Files)

terraform {
  required_version = ">= 1.6"
  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = "~> 4.10" }
    random  = { source = "hashicorp/random", version = "~> 3.6" }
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
    GB_GRAPH_BACKEND          = "gremlin"
    GB_GREMLIN_URL            = "ws://gremlin/gremlin"
    GB_INLINE_WORKER          = "false"
    GB_LLM_PROVIDER           = var.llm_provider
    GB_LLM_MODEL              = var.llm_model
    GB_EMBEDDING_MODEL        = var.embedding_model
    GB_LLM_MODEL_ROUTES       = var.llm_model_routes
    GB_FOUNDRY_BASE_URL       = var.foundry_base_url
    GB_AUTH_MODE              = var.oidc_issuer == "" ? "local" : "oidc"
    GB_OIDC_ISSUER            = var.oidc_issuer
    GB_OIDC_JWKS_URL          = var.oidc_jwks_url
    GB_OIDC_AUDIENCE          = var.oidc_audience
    GB_OIDC_ROLES_CLAIM       = "roles" # Entra ID app roles: viewer | reviewer | editor | admin
    GB_REDACT_PII             = "true"
    GB_AUTO_APPROVE_THRESHOLD = var.auto_approve_threshold
    GB_INBOX_DIR              = "/data/inbox"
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
  )
  secret_env = merge(
    { GB_DATABASE_URL = "database-url", GB_SECRET_KEY = "secret-key", GB_LOCAL_USERS = "local-users" },
    var.foundry_api_key != "" ? { GB_FOUNDRY_API_KEY = "foundry-api-key" } : {},
    var.anthropic_api_key != "" ? { GB_ANTHROPIC_API_KEY = "anthropic-api-key" } : {},
    var.gemini_api_key != "" ? { GB_GEMINI_API_KEY = "gemini-api-key" } : {},
    var.alert_webhook_url != "" ? { GB_ALERT_WEBHOOK_URL = "alert-webhook" } : {},
  )
  secret_names = nonsensitive(toset(keys(local.secrets)))
}

# ── gremlin ──────────────────────────────────────────────────────────────────
resource "azurerm_container_app" "gremlin" {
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
      name  = secret.value
      value = local.secrets[secret.value]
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
  depends_on = [azurerm_role_assignment.acr_pull, azurerm_container_app.gremlin]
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
      name  = secret.value
      value = local.secrets[secret.value]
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
  depends_on = [azurerm_role_assignment.acr_pull, azurerm_container_app.gremlin]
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
