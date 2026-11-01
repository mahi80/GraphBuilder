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

variable "bedrock_model" {
  type    = string
  default = "anthropic.claude-3-5-sonnet-20240620-v1:0"
}

variable "bedrock_embedding_model" {
  type    = string
  default = "amazon.titan-embed-text-v2:0"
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
