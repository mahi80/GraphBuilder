#!/usr/bin/env bash
# Deploy GraphBuilder to Azure (Container Apps + PostgreSQL + Azure Files + ACR, keyless Microsoft Foundry).
#   1. az login && az account set -s <subscription>
#   2. cp infra/azure/terraform.tfvars.example infra/azure/terraform.tfvars   (fill it in)
#   3. ./deploy/azure.sh                 # AUTO_APPROVE=1 to skip terraform's confirmation prompts
# Re-run any time to roll out a new version (images are tagged with the git commit).
#
# Extra apps (variable extra_apps, e.g. a retrieval service built on GraphBuilder):
#   EXTRA_BUILDS="name=/path/to/build-context ..."   build <name>:<tag> in the same registry
#   EXTRA_VAR_FILES="/path/to/app.tfvars ..."         passed to terraform as -var-file
set -euo pipefail
abspath() { (cd "$(dirname "$1")" && printf '%s/%s' "$(pwd)" "$(basename "$1")"); }
EXTRA_BUILD_LIST=(); EXTRA_VAR_ARGS=()
for b in ${EXTRA_BUILDS:-}; do
  [ -d "${b#*=}" ] || { echo "✗ EXTRA_BUILDS: ${b#*=} is not a directory"; exit 1; }
  EXTRA_BUILD_LIST+=("${b%%=*}=$(abspath "${b#*=}")")
done
for f in ${EXTRA_VAR_FILES:-}; do
  [ -f "$f" ] || { echo "✗ EXTRA_VAR_FILES: $f not found"; exit 1; }
  EXTRA_VAR_ARGS+=(-var-file "$(abspath "$f")")
done
cd "$(dirname "$0")/.."
TF=infra/azure
need() { command -v "$1" >/dev/null || { echo "✗ $1 is required ($2)"; exit 1; }; }
need az "https://learn.microsoft.com/cli/azure/install-azure-cli"
need terraform "https://developer.hashicorp.com/terraform/install"
[ -f "$TF/terraform.tfvars" ] || { echo "✗ create $TF/terraform.tfvars from $TF/terraform.tfvars.example first"; exit 1; }
az account show >/dev/null 2>&1 || { echo "✗ run: az login"; exit 1; }

TAG="${TAG:-$(git rev-parse --short HEAD 2>/dev/null || date +%Y%m%d%H%M)}"
APPROVE=${AUTO_APPROVE:+-auto-approve}
echo "▶ deploying GraphBuilder $TAG to Azure"

terraform -chdir="$TF" init -upgrade -input=false
echo "▶ 1/3 registry, identity and network pieces"
terraform -chdir="$TF" apply $APPROVE -input=false ${EXTRA_VAR_ARGS[@]+"${EXTRA_VAR_ARGS[@]}"} \
  -target=azurerm_container_registry.this -target=azurerm_role_assignment.acr_pull
ACR=$(terraform -chdir="$TF" output -raw acr_name)

echo "▶ 2/3 building images in Azure Container Registry ($ACR)"
az acr build -r "$ACR" -t "graphbuilder-api:$TAG" backend
az acr build -r "$ACR" -t "graphbuilder-web:$TAG" --build-arg BACKEND_URL=http://api frontend
az acr build -r "$ACR" -t "graphbuilder-gremlin:$TAG" infra/gremlin-server
for b in ${EXTRA_BUILD_LIST[@]+"${EXTRA_BUILD_LIST[@]}"}; do
  az acr build -r "$ACR" -t "${b%%=*}:$TAG" "${b#*=}"
done

echo "▶ 3/3 database, storage and container apps"
terraform -chdir="$TF" apply $APPROVE -input=false -var "image_tag=$TAG" ${EXTRA_VAR_ARGS[@]+"${EXTRA_VAR_ARGS[@]}"}

echo
echo "✓ GraphBuilder is live: $(terraform -chdir="$TF" output -raw url)"
echo "  sign in as admin, password: terraform -chdir=$TF output -raw admin_password"
