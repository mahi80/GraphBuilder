# GraphBuilder on AWS: Neptune (IAM auth) + RDS PostgreSQL + ECS Fargate (api, worker, web) behind an ALB.
# Bring your own VPC (private subnets for data + tasks, public subnets for the ALB).

terraform {
  required_version = ">= 1.6"
  required_providers {
    aws    = { source = "hashicorp/aws", version = "~> 5.60" }
    random = { source = "hashicorp/random", version = "~> 3.6" }
  }
}

provider "aws" {
  region = var.region
  default_tags { tags = { app = "graphbuilder", env = var.env } }
}

locals {
  name = "graphbuilder-${var.env}"
}

data "aws_caller_identity" "me" {}

# ── security groups ───────────────────────────────────────────────────────────
resource "aws_security_group" "alb" {
  name   = "${local.name}-alb"
  vpc_id = var.vpc_id
  ingress {
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = var.allowed_cidrs
  }
  ingress {
    from_port   = 80
    to_port     = 80
    protocol    = "tcp"
    cidr_blocks = var.allowed_cidrs
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_security_group" "tasks" {
  name   = "${local.name}-tasks"
  vpc_id = var.vpc_id
  ingress {
    from_port       = 3000
    to_port         = 8000
    protocol        = "tcp"
    security_groups = [aws_security_group.alb.id]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_security_group" "data" {
  name   = "${local.name}-data"
  vpc_id = var.vpc_id
  ingress {
    description     = "Neptune"
    from_port       = 8182
    to_port         = 8182
    protocol        = "tcp"
    security_groups = [aws_security_group.tasks.id]
  }
  ingress {
    description     = "PostgreSQL"
    from_port       = 5432
    to_port         = 5432
    protocol        = "tcp"
    security_groups = [aws_security_group.tasks.id]
  }
}

# ── Amazon Neptune ────────────────────────────────────────────────────────────
resource "aws_neptune_subnet_group" "this" {
  name       = local.name
  subnet_ids = var.private_subnet_ids
}

resource "aws_neptune_cluster" "this" {
  cluster_identifier                  = local.name
  engine                              = "neptune"
  engine_version                      = var.neptune_engine_version
  iam_database_authentication_enabled = true
  storage_encrypted                   = true
  neptune_subnet_group_name           = aws_neptune_subnet_group.this.name
  vpc_security_group_ids              = [aws_security_group.data.id]
  backup_retention_period             = 7
  preferred_backup_window             = "20:00-21:00"
  deletion_protection                 = var.env == "prod"
  skip_final_snapshot                 = var.env != "prod"
  final_snapshot_identifier           = var.env == "prod" ? "${local.name}-final" : null
  enable_cloudwatch_logs_exports      = ["audit"]
  apply_immediately                   = var.env != "prod"

  dynamic "serverless_v2_scaling_configuration" {
    for_each = var.neptune_serverless ? [1] : []
    content {
      min_capacity = var.neptune_min_ncu
      max_capacity = var.neptune_max_ncu
    }
  }
}

resource "aws_neptune_cluster_instance" "this" {
  count              = var.neptune_instances
  identifier         = "${local.name}-${count.index}"
  cluster_identifier = aws_neptune_cluster.this.id
  engine             = "neptune"
  instance_class     = var.neptune_serverless ? "db.serverless" : var.neptune_instance_class
  apply_immediately  = var.env != "prod"
}

# ── RDS PostgreSQL (staging, review queue, jobs, audit, search index) ─────────
resource "random_password" "db" {
  length  = 32
  special = false
}

resource "aws_db_subnet_group" "this" {
  name       = local.name
  subnet_ids = var.private_subnet_ids
}

resource "aws_db_instance" "pg" {
  identifier                   = local.name
  engine                       = "postgres"
  engine_version               = "16"
  instance_class               = var.db_instance_class
  allocated_storage            = 50
  max_allocated_storage        = 500
  storage_encrypted            = true
  db_name                      = "graphbuilder"
  username                     = "graphbuilder"
  password                     = random_password.db.result
  db_subnet_group_name         = aws_db_subnet_group.this.name
  vpc_security_group_ids       = [aws_security_group.data.id]
  multi_az                     = var.env == "prod"
  backup_retention_period      = 7
  deletion_protection          = var.env == "prod"
  skip_final_snapshot          = var.env != "prod"
  final_snapshot_identifier    = var.env == "prod" ? "${local.name}-final" : null
  performance_insights_enabled = true
}

resource "random_password" "session" {
  length  = 64
  special = false
}

resource "random_password" "admin" {
  length  = 20
  special = false
}

resource "aws_secretsmanager_secret" "app" {
  name = "${local.name}/app"
}

resource "aws_secretsmanager_secret_version" "app" {
  secret_id = aws_secretsmanager_secret.app.id
  secret_string = jsonencode({
    secret_key         = random_password.session.result
    local_users        = "admin:${random_password.admin.result}:admin"
    oidc_client_secret = var.oidc_client_secret
  })
}

resource "aws_secretsmanager_secret" "db_url" {
  name = "${local.name}/database-url"
}

resource "aws_secretsmanager_secret_version" "db_url" {
  secret_id     = aws_secretsmanager_secret.db_url.id
  secret_string = "postgresql+psycopg://graphbuilder:${random_password.db.result}@${aws_db_instance.pg.address}:5432/graphbuilder?sslmode=require"
}

# ── container registry ────────────────────────────────────────────────────────
resource "aws_ecr_repository" "repo" {
  for_each             = toset(["api", "web"])
  name                 = "${local.name}-${each.key}"
  image_tag_mutability = "IMMUTABLE"
  image_scanning_configuration { scan_on_push = true }
  encryption_configuration { encryption_type = "KMS" }
}

# ── IAM ───────────────────────────────────────────────────────────────────────
data "aws_iam_policy_document" "ecs_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "execution" {
  name               = "${local.name}-exec"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "execution_secrets" {
  role = aws_iam_role.execution.id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = ["secretsmanager:GetSecretValue"], Resource = [aws_secretsmanager_secret.db_url.arn, aws_secretsmanager_secret.app.arn] }]
  })
}

resource "aws_iam_role" "app" {
  name               = "${local.name}-app"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy" "app" {
  role = aws_iam_role.app.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "NeptuneData"
        Effect   = "Allow"
        Action   = ["neptune-db:connect", "neptune-db:ReadDataViaQuery", "neptune-db:WriteDataViaQuery", "neptune-db:DeleteDataViaQuery", "neptune-db:GetQueryStatus"]
        Resource = ["arn:aws:neptune-db:${var.region}:${data.aws_caller_identity.me.account_id}:${aws_neptune_cluster.this.cluster_resource_id}/*"]
      },
      {
        Sid      = "Bedrock"
        Effect   = "Allow"
        Action   = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
        Resource = ["*"]
      }
    ]
  })
}

resource "aws_iam_role_policy" "ecs_exec" {
  role = aws_iam_role.app.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "EcsExec"
      Effect   = "Allow"
      Action   = ["ssmmessages:CreateControlChannel", "ssmmessages:CreateDataChannel", "ssmmessages:OpenControlChannel", "ssmmessages:OpenDataChannel"]
      Resource = ["*"]
    }]
  })
}

# Read access to your existing OpenSearch indexes (managed domains and/or Serverless collections).
# Domains with fine-grained access control also need the task role mapped to a read role (docs/deploy/aws.md);
# Serverless collections also need a data access policy for this role.
resource "aws_iam_role_policy" "opensearch" {
  count = length(var.opensearch_domain_arns) + length(var.opensearch_collection_arns) > 0 ? 1 : 0
  role  = aws_iam_role.app.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      length(var.opensearch_domain_arns) > 0 ? [{
        Sid      = "OpenSearchDomainsRead"
        Effect   = "Allow"
        Action   = ["es:ESHttpGet", "es:ESHttpPost", "es:ESHttpHead"]
        Resource = flatten([for a in var.opensearch_domain_arns : [a, "${a}/*"]])
      }] : [],
      length(var.opensearch_collection_arns) > 0 ? [{
        Sid      = "OpenSearchServerless"
        Effect   = "Allow"
        Action   = ["aoss:APIAccessAll"]
        Resource = var.opensearch_collection_arns
      }] : []
    )
  })
}

resource "aws_iam_role_policy" "rag_sources" {
  count = var.rag_sources_s3_uri != "" ? 1 : 0
  role  = aws_iam_role.app.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "ReadRagSourcesFile"
      Effect   = "Allow"
      Action   = ["s3:GetObject"]
      Resource = ["arn:aws:s3:::${trimprefix(var.rag_sources_s3_uri, "s3://")}"]
    }]
  })
}

# ── ECS / ALB ─────────────────────────────────────────────────────────────────
resource "aws_ecs_cluster" "this" {
  name = local.name
  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

resource "aws_cloudwatch_log_group" "app" {
  name              = "/ecs/${local.name}"
  retention_in_days = 90
}

resource "aws_lb" "this" {
  name                       = local.name
  load_balancer_type         = "application"
  security_groups            = [aws_security_group.alb.id]
  subnets                    = var.public_subnet_ids
  drop_invalid_header_fields = true
}

resource "aws_lb_target_group" "api" {
  name        = "${local.name}-api"
  port        = 8000
  protocol    = "HTTP"
  target_type = "ip"
  vpc_id      = var.vpc_id
  health_check { path = "/api/health" }
}

resource "aws_lb_target_group" "web" {
  name        = "${local.name}-web"
  port        = 3000
  protocol    = "HTTP"
  target_type = "ip"
  vpc_id      = var.vpc_id
  health_check { path = "/" }
}

resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.this.arn
  port              = 80
  protocol          = "HTTP"
  default_action {
    type             = var.certificate_arn == "" ? "forward" : "redirect"
    target_group_arn = var.certificate_arn == "" ? aws_lb_target_group.web.arn : null
    dynamic "redirect" {
      for_each = var.certificate_arn == "" ? [] : [1]
      content {
        port        = "443"
        protocol    = "HTTPS"
        status_code = "HTTP_301"
      }
    }
  }
}

resource "aws_lb_listener" "https" {
  count             = var.certificate_arn == "" ? 0 : 1
  load_balancer_arn = aws_lb.this.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = var.certificate_arn
  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.web.arn
  }
}

# /api/* goes straight to FastAPI; everything else to Next.js
resource "aws_lb_listener_rule" "api" {
  listener_arn = var.certificate_arn == "" ? aws_lb_listener.http.arn : aws_lb_listener.https[0].arn
  priority     = 10
  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.api.arn
  }
  condition {
    path_pattern { values = ["/api/*"] }
  }
}

locals {
  base_env = {
    GB_ENV                    = var.env == "prod" ? "prod" : "dev"
    GB_GRAPH_BACKEND          = "neptune"
    GB_NEPTUNE_ENDPOINT       = aws_neptune_cluster.this.endpoint
    GB_NEPTUNE_IAM_AUTH       = "true"
    GB_AWS_REGION             = var.region
    GB_LLM_PROVIDER           = var.llm_provider
    GB_LLM_MODEL              = var.llm_model
    GB_EMBEDDING_MODEL        = var.embedding_model
    GB_LLM_MODEL_ROUTES       = var.llm_model_routes
    GB_INLINE_WORKER          = "false"
    GB_AUTH_MODE              = var.saml_idp_metadata_url != "" ? "saml" : (var.oidc_issuer == "" ? "local" : "oidc")
    GB_SAML_IDP_METADATA      = var.saml_idp_metadata_url
    GB_SAML_ROLE_ATTRIBUTE    = var.saml_role_attribute
    GB_OIDC_ISSUER            = var.oidc_issuer
    GB_OIDC_JWKS_URL          = var.oidc_issuer == "" ? "" : "${var.oidc_issuer}/.well-known/jwks.json"
    GB_OIDC_AUDIENCE          = var.oidc_audience
    GB_OIDC_CLIENT_ID         = var.oidc_client_id
    GB_OIDC_ROLES_CLAIM       = var.oidc_roles_claim
    GB_OIDC_ROLE_MAP          = length(var.oidc_role_map) > 0 ? jsonencode(var.oidc_role_map) : ""
    GB_OIDC_DEFAULT_ROLE      = var.oidc_default_role
    GB_PUBLIC_URL             = var.public_url != "" ? var.public_url : "${var.certificate_arn == "" ? "http" : "https"}://${aws_lb.this.dns_name}"
    GB_REDACT_PII             = "true"
    GB_AUTO_APPROVE_THRESHOLD = var.auto_approve_threshold
    GB_RAG_SOURCES_FILE       = var.rag_sources_s3_uri
  }
  # extra_env lets you set any GB_* option without touching this file
  app_env = [for k, v in merge(local.base_env, var.extra_env) : { name = k, value = v } if v != ""]
  app_secrets = [
    { name = "GB_DATABASE_URL", valueFrom = aws_secretsmanager_secret.db_url.arn },
    { name = "GB_SECRET_KEY", valueFrom = "${aws_secretsmanager_secret.app.arn}:secret_key::" },
    { name = "GB_LOCAL_USERS", valueFrom = "${aws_secretsmanager_secret.app.arn}:local_users::" },
    { name = "GB_OIDC_CLIENT_SECRET", valueFrom = "${aws_secretsmanager_secret.app.arn}:oidc_client_secret::" },
  ]
  log_cfg = {
    logDriver = "awslogs"
    options   = { awslogs-group = aws_cloudwatch_log_group.app.name, awslogs-region = var.region }
  }
}

resource "aws_ecs_task_definition" "api" {
  family                   = "${local.name}-api"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 1024
  memory                   = 2048
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.app.arn
  container_definitions = jsonencode([{
    name             = "api"
    image            = "${aws_ecr_repository.repo["api"].repository_url}:${var.image_tag}"
    essential        = true
    portMappings     = [{ containerPort = 8000 }]
    environment      = local.app_env
    secrets          = local.app_secrets
    logConfiguration = merge(local.log_cfg, { options = merge(local.log_cfg.options, { awslogs-stream-prefix = "api" }) })
  }])
}

resource "aws_ecs_task_definition" "worker" {
  family                   = "${local.name}-worker"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 1024
  memory                   = 2048
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.app.arn
  container_definitions = jsonencode([{
    name             = "worker"
    image            = "${aws_ecr_repository.repo["api"].repository_url}:${var.image_tag}"
    essential        = true
    command          = ["python", "-m", "graphbuilder.worker"]
    environment      = local.app_env
    secrets          = local.app_secrets
    logConfiguration = merge(local.log_cfg, { options = merge(local.log_cfg.options, { awslogs-stream-prefix = "worker" }) })
  }])
}

resource "aws_ecs_task_definition" "web" {
  family                   = "${local.name}-web"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  execution_role_arn       = aws_iam_role.execution.arn
  container_definitions = jsonencode([{
    name             = "web"
    image            = "${aws_ecr_repository.repo["web"].repository_url}:${var.image_tag}"
    essential        = true
    portMappings     = [{ containerPort = 3000 }]
    logConfiguration = merge(local.log_cfg, { options = merge(local.log_cfg.options, { awslogs-stream-prefix = "web" }) })
  }])
}

resource "aws_ecs_service" "api" {
  name                   = "api"
  cluster                = aws_ecs_cluster.this.id
  task_definition        = aws_ecs_task_definition.api.arn
  enable_execute_command = true # operators run the batch CLI: aws ecs execute-command (docs/deploy/aws.md)
  desired_count   = var.api_count
  launch_type     = "FARGATE"
  network_configuration {
    subnets         = var.private_subnet_ids
    security_groups = [aws_security_group.tasks.id]
  }
  load_balancer {
    target_group_arn = aws_lb_target_group.api.arn
    container_name   = "api"
    container_port   = 8000
  }
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
  depends_on = [aws_lb_listener.http]
}

resource "aws_ecs_service" "worker" {
  name            = "worker"
  cluster         = aws_ecs_cluster.this.id
  task_definition = aws_ecs_task_definition.worker.arn
  desired_count   = var.worker_count
  launch_type     = "FARGATE"
  network_configuration {
    subnets         = var.private_subnet_ids
    security_groups = [aws_security_group.tasks.id]
  }
}

resource "aws_ecs_service" "web" {
  name            = "web"
  cluster         = aws_ecs_cluster.this.id
  task_definition = aws_ecs_task_definition.web.arn
  desired_count   = var.web_count
  launch_type     = "FARGATE"
  network_configuration {
    subnets         = var.private_subnet_ids
    security_groups = [aws_security_group.tasks.id]
  }
  load_balancer {
    target_group_arn = aws_lb_target_group.web.arn
    container_name   = "web"
    container_port   = 3000
  }
  depends_on = [aws_lb_listener.http]
}
