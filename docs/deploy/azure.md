# Deploy OntologyBuilder on Azure

**Result:** OntologyBuilder running in Azure Container Apps, with its own PostgreSQL. Product graphs live in
**Azure Cosmos DB for Apache Gremlin**, and all secrets are in **Key Vault**. One managed identity talks to
Microsoft Foundry, your existing **Azure AI Search** indexes and Key Vault without keys. Staff sign in with
**Entra ID / SSO**.

Time: about 1 hour the first time (about 25 minutes of it is Azure creating resources). Every command below can be
pasted as is; replace only the `<placeholders>`.

```
            Entra ID / SAML IdP ──SSO──┐
 users ─HTTPS─▶ web (Container App) ─▶ api ◀─▶ PostgreSQL Flexible Server
                                       │  ▲        (facts, review queue, audit = source of truth)
                worker(s) ─────────────┘  │
                     │                    ├──▶ Cosmos DB for Apache Gremlin: one graph per product (key in Key Vault)
                     │  managed identity ─┼──▶ Microsoft Foundry / Azure OpenAI   (role: Azure AI User)
                     └────────────────────┼──▶ Azure AI Search, your RAG indexes  (role: Search Index Data Reader)
                                          └──▶ Key Vault secrets                  (role: Key Vault Secrets User)
 your chatbot ──POST /api/workspaces/{ws}/graph/context──▶ api
```

---

## 0. Before you start: checklist

| # | You need | How to check / get it |
|---|---|---|
| 1 | An Azure subscription where you are **Owner** (or **Contributor + User Access Administrator**) | Portal → Subscriptions → your subscription → Access control (IAM) → *View my access* |
| 2 | **Azure Cloud Shell** (easiest: has `az`, `terraform`, `git`), or locally Azure CLI 2.60+, Terraform 1.6+, git | Portal → the `>_` icon at the top → **Bash**. Locally: `az version`, `terraform version` |
| 3 | A **Microsoft Foundry** (or Azure OpenAI) resource with a chat model **deployment** | Foundry portal → your project → *Models + endpoints*. Note the deployment name |
| 4 | Your **Azure AI Search** service (the one holding your RAG indexes) | Portal → AI Search → your service → *Properties* → Resource ID |
| 5 | AI Search allows Entra ID access | AI Search → *Settings → Keys* → API access control = **Role-based access control** or **Both** |
| 6 | The list of graphs you want (recommended: **one per product**, e.g. `pdm`, `cad`, `alm`) | Decide with the product owners |
| 7 | (For SSO) someone who can create an **App registration** in Entra ID | Entra admin center → App registrations → *New registration* is enabled for you |
| 8 | Quota for Container Apps and PostgreSQL in your region (Cosmos DB has no quota step) | Portal → Subscriptions → *Usage + quotas* |

> **Region:** pick one region for everything (e.g. `centralindia`, `westeurope`, `eastus2`), ideally the same as
> your AI Search service and Foundry resource.

---

## 1. Get the code and sign in

In **Cloud Shell (Bash)**:
```bash
git clone https://github.com/mahi80/GraphBuilder.git && cd GraphBuilder
az account set --subscription "<subscription-id>"
az account show --query "{name:name, id:id, user:user.name}" -o table      # check it's the right one
```
Register the resource providers once per subscription (each takes up to a minute, re-running is harmless):
```bash
for p in Microsoft.App Microsoft.OperationalInsights Microsoft.DBforPostgreSQL Microsoft.ContainerRegistry \
         Microsoft.DocumentDB Microsoft.KeyVault Microsoft.Storage; do az provider register --namespace $p; done
```

---

## 2. Fill in the settings file

```bash
cp infra/azure/terraform.tfvars.example infra/azure/terraform.tfvars
code infra/azure/terraform.tfvars        # Cloud Shell editor (or nano / vi)
```
A complete example for this setup (copy it over the file and edit the `<…>` parts):

```hcl
subscription_id = "<subscription-id>"        # az account show --query id -o tsv
location        = "centralindia"
env             = "prod"                     # prod turns on Key Vault purge protection

# ── Models: Microsoft Foundry / Azure OpenAI, keyless through the managed identity ──
llm_provider        = "foundry"
foundry_base_url    = "https://<foundry-resource>.openai.azure.com/openai/v1"
llm_model           = "<chat deployment name>"
foundry_resource_id = "<Foundry resource ID>"  # az cognitiveservices account show -n <name> -g <rg> --query id -o tsv
foundry_role        = "Azure AI User"          # "Cognitive Services OpenAI User" for a classic Azure OpenAI resource
# embedding_model   = "<embedding deployment>" # the SAME model your AI Search indexes were embedded with

# ── Graph store: Azure Cosmos DB for Apache Gremlin, one graph per product ──
graph_store            = "cosmos"
cosmos_graphs          = ["pdm", "cad", "alm"]
cosmos_throughput_mode = "shared"   # graphs share the database RU/s (max 25 graphs per database); or "per_graph"
cosmos_max_throughput  = 10000      # autoscale ceiling; raise for the first bulk load, lower afterwards

# ── Your existing Azure AI Search service (read access by role, no keys) ──
ai_search_service_id   = "<AI Search resource ID>"
ai_search_entity_index = true       # also let OntologyBuilder keep its own 'gb-entities' index there

# ── Sign-in (fill in after step 5; leave commented for the first deploy) ──
# oidc_issuer        = "https://login.microsoftonline.com/<tenant-id>/v2.0"
# oidc_jwks_url      = "https://login.microsoftonline.com/<tenant-id>/discovery/v2.0/keys"
# oidc_client_id     = "<application (client) ID>"
# oidc_audience      = "<application (client) ID>"
# oidc_client_secret: don't put it here. export TF_VAR_oidc_client_secret=... (stored in Key Vault, never in app settings)
# oidc_role_map      = {}                         # only if you map groups instead of app roles

# ── Network & sizing ──
allowed_cidrs   = []                    # e.g. ["203.0.113.0/24"] = only your corporate egress IPs can open the app
postgres_sku    = "GP_Standard_D2ds_v5" # B_Standard_B1ms for a trial
worker_replicas = 2                     # extraction workers; scale up during bulk builds
extra_env = {
  GB_EXTRACT_CONCURRENCY = "8"
}
```

| Setting | What it is | Where to find it |
|---|---|---|
| `foundry_base_url` | Endpoint of your Foundry / Azure OpenAI resource | Foundry portal → resource → *Endpoint*; add `/openai/v1` |
| `llm_model` | Name of the **deployment** (not the model family) | Foundry → *Models + endpoints* |
| `foundry_resource_id` | So Terraform can give the app's identity access | `az cognitiveservices account show -n <name> -g <rg> --query id -o tsv` |
| `cosmos_graphs` | Graph containers to create (lowercase, dashes allowed) | Your product list |
| `ai_search_service_id` | So Terraform can grant **Search Index Data Reader** | `az search service show -n <name> -g <rg> --query id -o tsv` |

**Never put passwords or keys in this file** except the SSO client secret, which Terraform writes straight into Key
Vault. The database password, session key and admin password are generated and stored in Key Vault, and so is the
Cosmos DB key.

---

## 3. Deploy

```bash
./deploy/azure.sh                 # shows the plan and asks "yes"; AUTO_APPROVE=1 ./deploy/azure.sh skips the prompts
```
What happens (about 20–30 minutes the first time):

1. **Registry + identity:** the container registry and the app's managed identity.
2. **Images:** built inside Azure (`az acr build`), so you need no Docker.
3. **Everything else:**
   - PostgreSQL
   - Key Vault, with all secrets written to it
   - the Cosmos DB account and your graphs (partition key `/pk`)
   - Azure Files shares (`inbox` for documents and config)
   - role assignments: Foundry, AI Search, Key Vault, ACR
   - the Container Apps: `web` (public), `api` (internal), `worker`

It ends with `✓ OntologyBuilder is live: https://web.<…>.azurecontainerapps.io`.

> If it stops with **`403 … Key Vault`** right after creating the vault, Azure was still propagating your role.
> Run `./deploy/azure.sh` again: Terraform continues where it stopped.

---

## 4. First sign-in and health check

```bash
terraform -chdir=infra/azure output url
terraform -chdir=infra/azure output -raw admin_password     # built-in admin, only until SSO is on
```
Open the URL and sign in as `admin`. Then check:

| Check | Where | Expected |
|---|---|---|
| API and graph store | `<url>/api/health` | `"status":"ok"`, `"graph_backend":"cosmos"` |
| Models | **Ingest** page, LLM box | `foundry` and your deployment name |
| Cosmos read/write | Cloud Shell: `az containerapp exec -g <rg> -n api --command "python -m graphbuilder.cli rag cosmos-check --ws pdm"` | every line `ok`, then `graph store works` |

`<rg>` is in `terraform -chdir=infra/azure output resource_group`.

---

## 5. Turn on company sign-in (SSO)

Follow **[sso.md → Microsoft Entra ID](sso.md#microsoft-entra-id-recommended-on-azure)**. In short:

1. Get the redirect URI: `terraform -chdir=infra/azure output sso_redirect_uri`.
2. Entra admin center → **App registrations → New registration**:
   - name `OntologyBuilder`, single tenant
   - Redirect URI: platform **Web**, paste the URI from step 1
3. **App roles** → create `viewer`, `reviewer`, `editor`, `admin`. Then **Enterprise applications → OntologyBuilder →
   Users and groups** and assign groups to roles.
4. **Certificates & secrets** → new client secret → copy the **Value**.
5. Uncomment the `oidc_*` lines in `terraform.tfvars` and run `./deploy/azure.sh` again.

Now the login page shows **Sign in with SSO**, and the built-in admin login is switched off.
**SAML-only identity provider?** Use `saml_idp_metadata_url` instead (see [sso.md → SAML](sso.md#native-saml-20)).

---

## 6. Connect your Azure AI Search indexes

**6.1 Access.** Step 3 already gave the app's identity **Search Index Data Reader** on the service (checklist item
5 must be on). Nothing else is needed for public endpoints. If your search service is private (private endpoint /
firewall), see *Private networking* below.

**6.2 Describe your indexes** in `rag-sources.yaml` (one line per index). Start from the example:
```bash
cp config/rag-sources.example.yaml rag-sources.yaml && code rag-sources.yaml
```
Fill in:
- `endpoint: https://<search-service>.search.windows.net`
- leave `api_key_env` **empty**, so the managed identity is used
- `fields`: the names of the fields in your indexes
- one entry per index with `product`, `version` and `workspace` (= the graph, matching a name in `cosmos_graphs`)

Step-by-step help: [onboard-index.md](onboard-index.md).

**6.3 Upload it** to the `inbox` file share (the app reads `/data/inbox/rag-sources.yaml`):
```bash
SA=$(az storage account list -g <rg> --query "[0].name" -o tsv)
az storage file upload --account-name $SA --share-name inbox --source rag-sources.yaml --path rag-sources.yaml --auth-mode key
```
(or Portal → storage account → File shares → inbox → Upload). **Changes are picked up immediately**, with no restart.

**6.4 Create the workspaces** (one per graph) in the app: home page → *New workspace*, ids `pdm`, `cad`, …. The
first one also needs the ontology (see the main README, *Ontology*), and the others can copy it (`ontology_from:` in
the YAML).

---

## 7. Build the graphs (batch)

Everything can be done from the **AI Search** tab of each workspace. The same steps from Cloud Shell are below;
prefix each with `az containerapp exec -g <rg> -n api --command "…"`.

| Step | AI Search tab | Command | What to expect |
|---|---|---|---|
| Pilot import | Step 2: *Sync* on one index | `python -m graphbuilder.cli rag sync tc-2412-docs --limit 2000` | "2000 chunks read · N new" |
| Size & cost | Step 3 numbers | `python -m graphbuilder.cli rag estimate --ws pdm --workers 4` | chunks, dedup %, tokens, hours |
| Pilot extraction | Step 3: *Pilot: 200 chunks* | `python -m graphbuilder.cli rag extract --ws pdm --max-chunks 200` | facts appear in **Review** |
| Check quality | **Review** tab | approve / fix a sample; set an auto-approve threshold you trust | |
| Full import | Step 2: *Sync all* | `python -m graphbuilder.cli rag sync --all` | no LLM cost, minutes per index |
| Full extraction | Step 3: *Extract latest versions* | `python -m graphbuilder.cli rag extract --ws pdm --latest --auto-approve 0.9` | runs on the workers |
| Large-scale entity search | Step 4: *Push entities to AI Search* (when `GB_ENTITY_SEARCH=azure_search`) | `python -m graphbuilder.cli rag index-entities --ws pdm` | entities pushed to `gb-entities` |

**Going faster:** raise `worker_replicas` (and `GB_EXTRACT_CONCURRENCY`) in `terraform.tfvars` and re-run
`./deploy/azure.sh`. Watch for HTTP 429 in the Foundry metrics (model quota) and in Cosmos DB → *Metrics* →
*Total requests by status code* (RU/s). For very large volumes, extract with an open model on your own GPUs:
[GPU guide](../../infra/azure/gpu/README.md).

---

## 8. Connect your chatbot

Your chatbot backend calls `POST <url>/api/workspaces/<workspace>/graph/context` with an Entra ID access token:

1. In the OntologyBuilder app registration:
   - **Expose an API**: set the Application ID URI (`api://<client-id>`).
   - **Manifest**: set `"requestedAccessTokenVersion": 2` under `"api"` (older editor: `"accessTokenAcceptedVersion": 2`).
   - **App roles**: give the `viewer` role allowed member type **Applications**.
2. Give the chatbot's managed identity (or its app registration) the **viewer** app role. Either:
   - Enterprise applications → OntologyBuilder → Users and groups, or
   - `az rest` / PowerShell `New-MgServicePrincipalAppRoleAssignment` for managed identities.
3. In the chatbot, get a token for scope `api://<client-id>/.default` and call:

```python
from azure.identity import DefaultAzureCredential
import httpx
token = DefaultAzureCredential().get_token("api://<client-id>/.default").token
ctx = httpx.post(f"{GB_URL}/api/workspaces/pdm/graph/context", headers={"Authorization": f"Bearer {token}"},
                 json={"question": q, "chunk_ids": [f"tc-2412-docs:{h['chunk_id']}" for h in hits],
                       "product": "PDM", "version": "2412"}).json()
```
Response fields are explained in the main README (section *Connect an existing RAG chatbot*).

---

## 8b. Deploy another service into the same environment (optional)

A retrieval service, chatbot backend or admin tool can run next to GraphBuilder in the same Container Apps
environment, sharing the managed identity, registry, Key Vault and logs. Describe it in the other project's own
tfvars with `extra_apps` (see `infra/azure/variables.tf`) and deploy everything with one command:

```bash
EXTRA_BUILDS="myservice=/path/to/myservice" \
EXTRA_VAR_FILES="/path/to/myservice.tfvars" \
TF_VAR_extra_app_secrets='{"myservice":{"SOME_API_KEY":"..."}}' \
./deploy/azure.sh
```

| `extra_apps` field | Meaning |
|---|---|
| `image` | Empty = `<name>:<tag>` built from `EXTRA_BUILDS`; `repo:tag` in this registry; or a full image reference |
| `port`, `external` | Ingress port; `external = true` makes it public (restricted by `allowed_cidrs`), default internal |
| `env` | Plain settings. GraphBuilder's API is `http://api` inside the environment |
| `random_secret_env` | Settings generated into Key Vault (e.g. an admin token); read them in Key Vault |
| `file_share` | Azure Files share mounted read-write; `seed_files` are uploaded once and never overwritten |
| `extra_search_service_ids` | More Azure AI Search services the identity may read (indexes spread over services) |

Each app gets only its own secrets, not GraphBuilder's. To call GraphBuilder with Entra ID, give the shared
identity (output `app_identity_client_id`) the `viewer` app role on GraphBuilder's app registration.

## 9. Run it

| Task | How |
|---|---|
| **Update** to a new version | `git pull && ./deploy/azure.sh` (new revision, no downtime for web/api) |
| **Scale** extraction | `worker_replicas`, `GB_EXTRACT_CONCURRENCY`; Cosmos `cosmos_max_throughput` |
| **Logs** | Portal → Container App → *Log stream*, or Log Analytics workspace `log-graphbuilder-…` |
| **Alerts** | Built-in monitor agent: set `alert_webhook_url` (Teams / Slack) in `terraform.tfvars` |
| **Backups** | PostgreSQL: automatic, 7 days point-in-time restore (raise in the portal). Graphs can be rebuilt from PostgreSQL at any time: `python -m graphbuilder.cli rebuild-graph --ws <ws>` |
| **Rotate secrets** | Terraform owns the Key Vault values, so rotate through Terraform (a value changed only in Key Vault is put back on the next deploy): API keys and the SSO secret: export the new `TF_VAR_...` value and re-run `deploy/azure.sh`; session key: `terraform apply -replace=random_password.session`; database password: `-replace=random_password.db`. Then restart the app revisions |
| **More secrets** | `TF_VAR_extra_secrets='{"GB_OPENAI_API_KEY":"...","GB_SOURCES":"..."}'`: each becomes a Key Vault secret referenced by api, worker and the sync jobs. Never put secrets in `extra_env` (plain app settings) |
| **Exports to Blob Storage** | `POST /api/workspaces/{ws}/export/okf/blob` and `rag profile --blob` write to the `graphbuilder-exports` container with the app's managed identity (Storage Blob Data Contributor) |
| **Hardening before prod** | Storage account and PostgreSQL are reachable from Azure services by default: move them behind private endpoints (implementation plan, change 10); keep Terraform state in a locked-down remote backend, because it contains the generated passwords and keys |
| **Add a product graph** | add it to `cosmos_graphs`, re-deploy, then [onboard-index.md](onboard-index.md) |
| **Remove everything** | `terraform -chdir=infra/azure destroy` (Key Vault is soft-deleted and recoverable for 7 days) |

### What drives cost

| Item | Driver | Tip |
|---|---|---|
| Model calls | tokens extracted (see `rag estimate`) | dedup across versions; latest version first; GPUs for huge volumes |
| Cosmos DB | provisioned RU/s (autoscale bills the hourly peak, minimum 10% of max) | `shared` throughput; lower `cosmos_max_throughput` after the bulk load |
| PostgreSQL | SKU + storage | `GP_Standard_D2ds_v5` is enough for most estates |
| Container Apps | vCPU-seconds of api / workers | set `worker_replicas = 0` between bulk builds |

### Security checklist (production)

- [ ] SSO on (OIDC or SAML), built-in admin unused, roles come from groups or app roles
- [ ] `allowed_cidrs` limited to corporate egress, or the environment put behind Front Door / Application Gateway with WAF
- [ ] **Private networking:** a VNet-integrated Container Apps environment, with private endpoints for PostgreSQL, Cosmos DB, Key Vault, AI Search and Foundry (the template uses public endpoints with Azure-services access for simplicity)
- [ ] Key Vault: purge protection on (`env = "prod"`), diagnostic logs to Log Analytics
- [ ] Cosmos DB: disable key-based **metadata** writes (`disableKeyBasedMetadataWriteAccess`), continuous backup if you need graph PITR
- [ ] PII redaction stays on (`GB_REDACT_PII=true`); check with security before sending internal docs to any external model API

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `MissingSubscriptionRegistration` | provider not registered | run the `az provider register` loop in step 1 |
| `403 Forbidden … vault` during deploy | role propagation delay | re-run `./deploy/azure.sh` |
| `AuthorizationFailed … roleAssignments/write` | you lack User Access Administrator | ask an Owner to run the deploy or grant the role |
| `/api/health` shows `graph: false` | Cosmos unreachable / wrong graph name | `cosmos-check` output; is the workspace in `cosmos_graphs`? Network rules on the Cosmos account |
| AI Search tab: "RAG sources file not found" | YAML not uploaded | step 6.3; the name must be exactly `rag-sources.yaml` |
| Sync: `access denied (403)` | AI Search RBAC off or role missing | checklist item 5; `az role assignment list --assignee <app_identity_client_id> --scope <search id>` |
| Sync stops at 100,000 chunks | no `order_by` | set `order_by` to a sortable, filterable field (often the key) |
| SSO: `AADSTS50011 redirect URI mismatch` | URI differs | copy `sso_redirect_uri` output exactly into the app registration (Web platform) |
| SSO works but "no OntologyBuilder role" | user/group not assigned an app role | Enterprise applications → OntologyBuilder → Users and groups |
| Extraction slow, 429s | model quota or RU/s | raise Foundry TPM quota / deployment capacity; raise `cosmos_max_throughput`; fewer `GB_EXTRACT_CONCURRENCY` |
