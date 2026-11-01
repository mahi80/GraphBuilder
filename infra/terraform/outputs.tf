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
