#!/usr/bin/env bash
# Usage: ./scripts/use-profile.sh <local-ollama|azure-foundry|aws-bedrock|hybrid>
# Writes .env from config/<profile>.env + config/_common.env (an existing .env is backed up first).
set -euo pipefail
cd "$(dirname "$0")/.."
p="${1:-}"
if [ -z "$p" ] || [ ! -f "config/$p.env" ]; then
  echo "usage: $0 <profile>"; echo "profiles:"; ls config/*.env | xargs -n1 basename | sed 's/\.env$//' | grep -v '^_' | sed 's/^/  /'
  exit 1
fi
[ -f .env ] && cp .env ".env.backup.$(date +%Y%m%d%H%M%S)" && echo "backed up existing .env"
{ echo "# generated from config/$p.env on $(date)"; cat "config/$p.env"; echo; cat config/_common.env; } > .env
echo "✓ .env now uses the '$p' profile"
grep -n '<' .env | grep -v '^#' | grep -v ':#' >/dev/null && echo "! fill in the <placeholders> in .env:" && grep -n '^[^#].*<' .env || true
