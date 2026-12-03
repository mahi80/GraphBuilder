# Deploying OntologyBuilder

Step-by-step guides written for the person who runs the deployment. Each step says what to click or type, what
you should see, and what to do if you don't.

| Guide | Use it when |
|---|---|
| [**Azure**](azure.md) | Container Apps + PostgreSQL, graphs in **Azure Cosmos DB for Apache Gremlin** (or a Gremlin Server container), your existing **Azure AI Search** indexes, Microsoft Foundry / Azure OpenAI models, Entra ID sign-in |
| [**AWS**](aws.md) | ECS Fargate + RDS, graphs in **Amazon Neptune**, your existing **Amazon OpenSearch** indexes, Bedrock models, Cognito / any OIDC sign-in |
| [**Single sign-on (SSO / SAML)**](sso.md) | Your company signs in with Entra ID, Okta, Ping, ADFS or another SAML / OIDC identity provider |
| [**Onboard a new RAG index**](onboard-index.md) | A new product or version index needs to feed the graph (checklist, ~30 minutes plus extraction time) |
| [GPU models on AKS](../../infra/azure/gpu/README.md) | Bulk extraction on self-hosted open models (gpt-oss-120b, DeepSeek-V3.2) |

## What gets deployed

```
                       ┌──────────── your identity provider (Entra ID / Okta / ADFS / Cognito) ────────────┐
                       │  SSO: OpenID Connect (SAML IdPs federate through Entra ID or Cognito)            │
 users ──HTTPS──▶  web (Next.js) ──/api──▶ api (FastAPI) ◀──▶ PostgreSQL (facts, review queue, audit)
                                             │   ▲
                         worker(s) ──────────┘   │  graph: Cosmos DB Gremlin · Neptune · Gremlin Server
                         (extraction, sync,      │  models: Foundry / Azure OpenAI · Bedrock · vLLM on GPUs
                          monitor agent)         │  sources: Azure AI Search · OpenSearch (read only)
 your chatbot ──POST /api/workspaces/{ws}/graph/context──┘
```

| Component | Azure | AWS |
|---|---|---|
| Web + API + workers | Azure Container Apps | ECS Fargate + Application Load Balancer |
| Relational store (source of truth) | Azure Database for PostgreSQL Flexible Server | Amazon RDS for PostgreSQL |
| Graph | Azure Cosmos DB for Apache Gremlin (`graph_store = "cosmos"`) or Gremlin Server container | Amazon Neptune Serverless |
| Files (bulk inbox, config) | Azure Files | (container image / S3) |
| Secrets | Container Apps secrets (Terraform-generated) | AWS Secrets Manager |
| Identity to Azure/AWS services | User-assigned managed identity | ECS task role |
| One command | `./deploy/azure.sh` | `./deploy/aws.sh` |

**PostgreSQL is the source of truth.** Every approved fact lives there with its provenance; the graph store can be
rebuilt from it at any time (`rebuild-graph`). That makes moving between graph stores or clouds safe.

## Who needs which permissions

| Task | Azure | AWS |
|---|---|---|
| Run the deployment | Owner, or Contributor + User Access Administrator, on the subscription / resource group | Admin, or rights for VPC, ECS, ECR, RDS, Neptune, IAM roles, Secrets Manager, ELB, CloudWatch |
| Register the SSO app | Entra ID: Application Developer (or Cloud Application Administrator to grant consent) | Cognito admin, or your IdP admin |
| Give OntologyBuilder read access to search indexes | Owner / User Access Administrator on the Azure AI Search service | OpenSearch domain admin (role mapping) or AOSS data-access-policy admin |
| Use the app | OntologyBuilder roles: `viewer` < `reviewer` < `editor` < `admin` (from IdP groups / app roles) | same |
