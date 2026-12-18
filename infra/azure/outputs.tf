output "url" {
  value = "https://${azurerm_container_app.web.ingress[0].fqdn}"
}

output "acr_name" {
  value = azurerm_container_registry.this.name
}

output "acr_login_server" {
  value = azurerm_container_registry.this.login_server
}

output "resource_group" {
  value = azurerm_resource_group.this.name
}

output "app_identity_client_id" {
  value       = azurerm_user_assigned_identity.app.client_id
  description = "Grant this identity access to other resources (e.g. a Foundry resource in another subscription)"
}

output "admin_login" {
  value = "user: admin  ·  password: terraform -chdir=infra/azure output -raw admin_password (only used until SSO is on)"
}

output "admin_password" {
  value     = random_password.admin.result
  sensitive = true
}

output "inbox_share" {
  value       = "Upload bulk documents to Azure Files share 'inbox' in storage account ${azurerm_storage_account.this.name}"
  description = "Files there appear under /data/inbox for bulk auto-build"
}

output "sso_redirect_uri" {
  value       = "${var.public_url != "" ? var.public_url : "https://web.${azurerm_container_app_environment.this.default_domain}"}/api/auth/oidc/callback"
  description = "Add this as a Web redirect URI in the Entra ID app registration"
}

output "key_vault" {
  value       = azurerm_key_vault.this.name
  description = "All app secrets (DB URL, session key, Cosmos key, SSO client secret …) are stored here"
}

output "saml_sp_metadata_url" {
  value       = "${var.public_url != "" ? var.public_url : "https://web.${azurerm_container_app_environment.this.default_domain}"}/api/auth/saml/metadata"
  description = "Give this URL to your IdP admin when using SAML (entity ID + ACS URL)"
}

output "sync_jobs" {
  description = "Container Apps Jobs for index -> graph sync (start gb-sync-manual for the initial build)"
  value       = { for k, j in azurerm_container_app_job.sync : k => j.id }
}

output "extra_apps" {
  description = "Extra apps: URL (internal apps are reachable only inside the environment), file share, Key Vault secret names"
  value = { for k, a in azurerm_container_app.extra : k => {
    url        = "https://${a.ingress[0].fqdn}"
    file_share = contains(keys(azurerm_storage_share.extra), k) ? azurerm_storage_share.extra[k].name : null
    secrets    = [for s, v in local.extra_secret_values : s if v.app == k]
  } }
}
