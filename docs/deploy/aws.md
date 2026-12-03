# Deploy OntologyBuilder on AWS

**Result:** OntologyBuilder on ECS Fargate behind an Application Load Balancer, with RDS PostgreSQL and the graph in
**Amazon Neptune Serverless** (IAM auth). Secrets live in **Secrets Manager**. One task role calls Bedrock, Neptune
and your existing **Amazon OpenSearch** indexes without keys. Staff sign in with **SSO** (OIDC, Cognito or native
SAML).

Time: about 1.5 hours the first time (Neptune + RDS take about 20–30 minutes of it).

```
             IdP (Entra ID / Okta / Cognito / SAML) ──SSO──┐
 users ─HTTPS─▶ ALB ─▶ web (ECS) ─/api/*─▶ api (ECS) ◀─▶ RDS PostgreSQL (facts, review, audit = source of truth)
                                           │  ▲
                        worker (ECS) ──────┘  │
                             │  task role ────┼──▶ Amazon Neptune Serverless (IAM SigV4, VPC only)
                             └────────────────┼──▶ Amazon Bedrock
                                              ├──▶ Amazon OpenSearch (domains / Serverless), your RAG indexes
                                              └──▶ S3: rag-sources.yaml
 your chatbot ──POST /api/workspaces/{ws}/graph/context──▶ ALB ─▶ api
```

---

## 0. Before you start: checklist

| # | You need | How to check / get it |
|---|---|---|
| 1 | An AWS account / role with admin rights (VPC, ECS, ECR, RDS, Neptune, IAM, Secrets Manager, ELB, CloudWatch) | `aws sts get-caller-identity` |
| 2 | **AWS CloudShell** or locally: AWS CLI v2, Terraform 1.6+, Docker, git, Session Manager plugin (for the CLI step) | `aws --version`, `terraform version`, `docker info` |
| 3 | A VPC with **2+ private subnets** (NAT gateway or VPC endpoints for ECR, Secrets Manager, CloudWatch Logs, Bedrock, S3) and **2+ public subnets** | VPC console |
| 4 | **Bedrock model access** for your chosen model(s) | Bedrock console → *Model access* |
| 5 | An **ACM certificate** for your domain (HTTPS; required for SSO cookies) | ACM console |
| 6 | (If you have RAG indexes) the ARNs of your **OpenSearch** domains / Serverless collections | OpenSearch console |
| 7 | (For SSO) your IdP admin, or Cognito admin rights | see [sso.md](sso.md) |

> CloudShell has no Docker. Build the images from a workstation or CI runner with Docker, or use CodeBuild.

---

## 1. Get the code and sign in
```bash
git clone https://github.com/mahi80/GraphBuilder.git && cd GraphBuilder
aws sso login --profile <profile> && export AWS_PROFILE=<profile>      # or: aws configure
aws sts get-caller-identity
```

## 2. Fill in the settings file
```bash
cp infra/aws/terraform.tfvars.example infra/aws/terraform.tfvars
```
```hcl
region             = "ap-south-1"
env                = "prod"
vpc_id             = "vpc-…"
private_subnet_ids = ["subnet-…", "subnet-…"]
public_subnet_ids  = ["subnet-…", "subnet-…"]
certificate_arn    = "arn:aws:acm:…"                  # HTTPS
llm_provider       = "bedrock"
llm_model          = "<Bedrock model or inference-profile id>"
neptune_min_ncu    = 1
neptune_max_ncu    = 16

# Your existing OpenSearch indexes (read access for the task role)
opensearch_domain_arns     = ["arn:aws:es:ap-south-1:<acct>:domain/docs-search"]
opensearch_collection_arns = []                       # Serverless: ["arn:aws:aoss:…:collection/<id>"]
rag_sources_s3_uri         = "s3://<config-bucket>/graphbuilder/rag-sources.yaml"

# Sign-in: fill in after step 5
# oidc_issuer = "…"  oidc_client_id = "…"  oidc_client_secret = "…"  oidc_role_map = {}
# saml_idp_metadata_url = "…"                         # native SAML instead of OIDC
```

| Setting | Where to find it |
|---|---|
| `vpc_id`, subnets | VPC console, or `aws ec2 describe-subnets --filters Name=vpc-id,Values=<vpc>` |
| `llm_model` | Bedrock console → model catalog (use an inference-profile id for cross-region models) |
| `opensearch_domain_arns` | OpenSearch console → domain → *General information → Domain ARN* |

## 3. Deploy
```bash
./deploy/aws.sh                 # AUTO_APPROVE=1 ./deploy/aws.sh skips confirmations
```
The script:
1. Creates the ECR repositories.
2. Builds and pushes the `api` and `web` images.
3. Creates Neptune (cluster + serverless instance, IAM auth), RDS PostgreSQL, the Secrets Manager entries, the ECS
   services (`api`, `worker`, `web`) and the load balancer (`/api/*` → api, everything else → web).

## 4. First sign-in and health check
```bash
terraform -chdir=infra/aws output url
terraform -chdir=infra/aws output -raw admin_password     # built-in admin, only until SSO is on
```
`<url>/api/health` should show `"graph_backend":"neptune"`. Point your DNS name at the ALB, and set `public_url`
if you use your own domain.

## 5. Turn on SSO
See [sso.md](sso.md):
- **Entra ID / Okta / ADFS (OIDC):** set `oidc_issuer`, `oidc_client_id`, `oidc_client_secret`,
  `oidc_roles_claim`, `oidc_role_map`.
- **SAML-only IdP:** `saml_idp_metadata_url`. Give the IdP admin `terraform output saml_sp_metadata_url`.
- **Cognito federating a SAML IdP:** [sso.md → Cognito](sso.md#amazon-cognito-incl-saml-federation).

Re-run `./deploy/aws.sh`. The client secret is stored in Secrets Manager.

## 6. Connect your OpenSearch indexes

**6.1 Let the task role read them.** Terraform granted the IAM permissions. The OpenSearch side still needs to
trust the role (`terraform -chdir=infra/aws output app_task_role_arn`):
- **Domain with fine-grained access control:** OpenSearch Dashboards → *Security → Roles → `readall`* (or a role
  limited to your RAG index patterns, with `read` + `indices:data/read/search`) → *Mapped users → Map* → backend
  role = the task role ARN.
- **Domain without FGAC:** the domain access policy must allow the task role ARN (`es:ESHttpGet`, `es:ESHttpPost`).
- **OpenSearch Serverless:** add a **data access policy** for the collection with `aoss:ReadDocument` and
  `aoss:DescribeIndex` on `index/<collection>/*`, principal = the task role ARN; the network policy must allow the VPC.

**6.2 Describe the indexes** in `rag-sources.yaml`:
- use the `opensearch:` block with `auth: sigv4`, `service: es` (domain) or `aoss` (Serverless), and `region`
- `opensearch_index:` entries with `product`, `version`, `workspace`
- `order_by`: a sortable keyword or numeric field, needed beyond 10,000 chunks

Field-by-field help: [onboard-index.md](onboard-index.md).

**6.3 Upload it:**
```bash
aws s3 cp rag-sources.yaml s3://<config-bucket>/graphbuilder/rag-sources.yaml
```
The app reads it on every request, so there's nothing to restart.

## 7. Build the graphs
Use the **AI Search** tab, or the CLI inside the api container:
```bash
$(terraform -chdir=infra/aws output -raw cli)                       # = rag list
# other commands: replace "rag list" with e.g. "rag sync <index> --limit 2000", "rag estimate --ws <ws>",
# "rag extract --ws <ws> --latest --auto-approve 0.9", "rag sync --all"
```
The order of steps is the same as on Azure: [azure.md §7](azure.md#7-build-the-graphs-batch).

## 8. Connect your chatbot
Send an IdP access token as `Authorization: Bearer` to `POST <url>/api/workspaces/<ws>/graph/context`:
- **Cognito:** client-credentials app client with a resource server scope.
- **Entra ID:** see [sso.md](sso.md#microsoft-entra-id-recommended-on-azure).

## 9. Run it

| Task | How |
|---|---|
| Update | `git pull && ./deploy/aws.sh` (rolling deploy with automatic rollback) |
| Scale | ECS service desired count (`worker`), Neptune `neptune_max_ncu` |
| Logs | CloudWatch log group `/ecs/graphbuilder-…` |
| Backups | RDS automated backups + snapshots; graphs can be rebuilt from PostgreSQL (`rebuild-graph --ws <ws>`) |
| Remove everything | `terraform -chdir=infra/aws destroy` |

**Security checklist:**
- [ ] HTTPS certificate
- [ ] SSO on
- [ ] ALB restricted (security group / WAF)
- [ ] Neptune and RDS in private subnets (default)
- [ ] Secrets Manager rotation for the DB password
- [ ] Bedrock model access limited to the models you use
- [ ] PII redaction on

## Troubleshooting

| Symptom | Fix |
|---|---|
| Tasks fail to start: `ResourceInitializationError … secrets` | private subnets need NAT or VPC endpoints for Secrets Manager / ECR / Logs |
| `/api/health` graph false | Neptune security group must allow the ECS tasks on 8182; IAM auth enabled |
| Sync: `access denied (403)` from OpenSearch | role mapping (FGAC) or data access policy (Serverless) missing for the task role ARN |
| Sync stops at 10,000 chunks | set `order_by` to a sortable keyword/numeric field |
| `aws ecs execute-command` fails | install the Session Manager plugin; the service was created before ECS Exec was enabled → redeploy |
| SSO redirect mismatch | register `terraform output sso_redirect_uri` exactly; set `public_url` for custom domains |
