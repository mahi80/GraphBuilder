# Configuration profiles

Pick the profile that matches where your models run, then:

```bash
./scripts/use-profile.sh local-ollama      # or: azure-foundry | aws-bedrock | hybrid
# edit .env to fill in the <placeholders>, then
docker compose up -d --build
```

| Profile | Models | Good for |
|---|---|---|
| `local-ollama` | llama / mistral / qwen on your machine | Free, offline, data never leaves |
| `azure-foundry` | Your Microsoft Foundry deployments (key or keyless Entra ID) | Enterprise Azure tenants |
| `aws-bedrock` | Amazon Bedrock model ids | Enterprise AWS accounts |
| `hybrid` | Frontier model for ontology learning, local model for bulk extraction | Best quality for the cost |

`_common.env` (login, PII redaction, ports, alerts) is appended to every profile.

Full cloud deployments don't use these files. Use `infra/aws/terraform.tfvars` or `infra/azure/terraform.tfvars` with `./deploy/aws.sh` or `./deploy/azure.sh`.
