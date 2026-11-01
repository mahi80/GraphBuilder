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
  value = "user: admin  ·  password: terraform -chdir=infra/azure output -raw admin_password"
}

output "admin_password" {
  value     = random_password.admin.result
  sensitive = true
}

output "inbox_share" {
  value       = "Upload bulk documents to Azure Files share 'inbox' in storage account ${azurerm_storage_account.this.name}"
  description = "Files there appear under /data/inbox for bulk auto-build"
}
