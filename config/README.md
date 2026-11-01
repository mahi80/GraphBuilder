# Configuration profiles

Pick the profile that matches where your models run, then:

```bash
./scripts/use-profile.sh local-ollama      # or: azure-foundry | aws-bedrock | hybrid | azure-gpu-vllm | enterprise-mixed | azure-cosmos-enterprise
# edit .env to fill in the <placeholders>, then
docker compose up -d --build
```

| Profile | Models | Good for |
|---|---|---|
| `local-ollama` | llama / mistral / qwen on your machine | Free, offline, data never leaves |
| `azure-foundry` | Your Microsoft Foundry deployments (key or keyless Entra ID) | Enterprise Azure tenants |
| `aws-bedrock` | Amazon Bedrock model ids | Enterprise AWS accounts |
| `hybrid` | Frontier model for ontology learning, local model for bulk extraction | Best quality for the cost |
| `azure-gpu-vllm` | Open-weight model on your Azure GPUs (gpt-oss-120b, or DeepSeek-V3.2 on 8×H200) via vLLM | Huge volumes, data stays in tenant, fixed GPU cost |
| `enterprise-mixed` | Extraction on your GPUs (vLLM) + ontology learning on Azure OpenAI + Q&A on Claude (Bedrock) | Each task on the model that fits it |
| `azure-cosmos-enterprise` | Existing Azure AI Search / OpenSearch indexes → Cosmos DB Gremlin graphs, entity search in Azure AI Search | Many product indexes, tens of GB each |

`rag-sources.example.yaml` lists the existing RAG indexes to import (copy it to `rag-sources.yaml`).

`_common.env` (login, PII redaction, ports, alerts) is appended to every profile.

Full cloud deployments don't use these files. Use `infra/aws/terraform.tfvars` or `infra/azure/terraform.tfvars` with `./deploy/aws.sh` or `./deploy/azure.sh`.
