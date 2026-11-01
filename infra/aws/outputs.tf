output "url" {
  value = "http${var.certificate_arn == "" ? "" : "s"}://${aws_lb.this.dns_name}"
}

output "neptune_endpoint" {
  value = aws_neptune_cluster.this.endpoint
}

output "neptune_reader_endpoint" {
  value = aws_neptune_cluster.this.reader_endpoint
}

output "ecr_api" {
  value = aws_ecr_repository.repo["api"].repository_url
}

output "ecr_web" {
  value = aws_ecr_repository.repo["web"].repository_url
}

output "database_url_secret_arn" {
  value = aws_secretsmanager_secret.db_url.arn
}

output "admin_login" {
  value       = "user: admin  ·  password: aws secretsmanager get-secret-value --secret-id ${aws_secretsmanager_secret.app.name} --query SecretString --output text"
  description = "How to read the generated admin password (also in the GB_LOCAL_USERS field)"
}

output "admin_password" {
  value     = random_password.admin.result
  sensitive = true
}

output "sso_redirect_uri" {
  value       = "${var.public_url != "" ? var.public_url : "${var.certificate_arn == "" ? "http" : "https"}://${aws_lb.this.dns_name}"}/api/auth/oidc/callback"
  description = "Allowed callback URL to register in Cognito / your IdP"
}

output "saml_sp_metadata_url" {
  value       = "${var.public_url != "" ? var.public_url : "${var.certificate_arn == "" ? "http" : "https"}://${aws_lb.this.dns_name}"}/api/auth/saml/metadata"
  description = "Give this URL to your IdP admin when using SAML (entity ID + ACS URL)"
}

output "app_task_role_arn" {
  value       = aws_iam_role.app.arn
  description = "Map this role in OpenSearch fine-grained access control / Serverless data access policies"
}

output "cli" {
  value       = "aws ecs execute-command --cluster ${aws_ecs_cluster.this.name} --container api --interactive --task $(aws ecs list-tasks --cluster ${aws_ecs_cluster.this.name} --service-name api --query 'taskArns[0]' --output text) --command \"python -m graphbuilder.cli rag list\""
  description = "Run GraphBuilder CLI commands inside the api container"
}
