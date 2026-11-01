#!/usr/bin/env bash
# Deploy GraphBuilder to AWS (Neptune Serverless + RDS PostgreSQL + ECS Fargate + ALB, Bedrock by default).
#   1. aws configure   (or SSO), Docker running locally
#   2. cp infra/aws/terraform.tfvars.example infra/aws/terraform.tfvars   (fill in VPC/subnets)
#   3. ./deploy/aws.sh                   # AUTO_APPROVE=1 to skip terraform's confirmation prompts
set -euo pipefail
cd "$(dirname "$0")/.."
TF=infra/aws
need() { command -v "$1" >/dev/null || { echo "✗ $1 is required ($2)"; exit 1; }; }
need aws "https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html"
need terraform "https://developer.hashicorp.com/terraform/install"
need docker "https://docs.docker.com/get-docker/"
[ -f "$TF/terraform.tfvars" ] || { echo "✗ create $TF/terraform.tfvars from $TF/terraform.tfvars.example first"; exit 1; }
aws sts get-caller-identity >/dev/null || { echo "✗ AWS credentials not configured (aws configure / aws sso login)"; exit 1; }

TAG="${TAG:-$(git rev-parse --short HEAD 2>/dev/null || date +%Y%m%d%H%M)}"
APPROVE=${AUTO_APPROVE:+-auto-approve}
echo "▶ deploying GraphBuilder $TAG to AWS"

terraform -chdir="$TF" init -upgrade -input=false
echo "▶ 1/3 container registries"
terraform -chdir="$TF" apply $APPROVE -input=false -target=aws_ecr_repository.repo
API_REPO=$(terraform -chdir="$TF" output -raw ecr_api)
WEB_REPO=$(terraform -chdir="$TF" output -raw ecr_web)
REGISTRY="${API_REPO%%/*}"
REGION=$(echo "$REGISTRY" | cut -d. -f4)

echo "▶ 2/3 building and pushing images"
aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "$REGISTRY"
build_push() {   # ECR tags are immutable: skip images already pushed for this commit
  local repo="$1" ctx="$2"
  if aws ecr describe-images --region "$REGION" --repository-name "${repo#*/}" --image-ids "imageTag=$TAG" >/dev/null 2>&1; then
    echo "  $repo:$TAG already exists, skipping"; return
  fi
  docker build --platform linux/amd64 -t "$repo:$TAG" "$ctx" && docker push "$repo:$TAG"
}
build_push "$API_REPO" backend
build_push "$WEB_REPO" frontend

echo "▶ 3/3 Neptune, RDS, ECS and load balancer"
terraform -chdir="$TF" apply $APPROVE -input=false -var "image_tag=$TAG"

echo
echo "✓ GraphBuilder is live: $(terraform -chdir="$TF" output -raw url)"
echo "  sign in as admin, password: terraform -chdir=$TF output -raw admin_password"
