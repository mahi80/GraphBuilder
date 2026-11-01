#!/usr/bin/env bash
# Pull the default local models into Ollama.
#   Host / WSL Ollama:      ./scripts/pull-models.sh
#   Ollama in Docker:       ./scripts/pull-models.sh docker
# Override the list:        MODELS="qwen2.5:14b mistral nomic-embed-text" ./scripts/pull-models.sh
set -euo pipefail
MODELS="${MODELS:-qwen2.5:7b llama3.1:8b nomic-embed-text}"
for m in $MODELS; do
  echo ">> pulling $m"
  if [ "${1:-}" = "docker" ]; then docker compose exec ollama ollama pull "$m"; else ollama pull "$m"; fi
done
echo "done. Check with: curl -s localhost:${API_PORT:-8000}/api/llm"
