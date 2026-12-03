# Azure Data Factory: schedule the index → graph sync

ADF can't do the move itself: its Azure AI Search connector is sink-only (it can't read an index) and it has no
Cosmos DB Gremlin sink. OntologyBuilder does the work (read indexes with managed identity, build and validate graph
facts, write Cosmos, keep provenance in PostgreSQL); ADF only orchestrates.

## Option A: OntologyBuilder API (recommended), `graphbuilder-index-sync.pipeline.json`

`StartSync` → `POST /api/rag/sync` (one job per index; the gb-worker replicas run them in parallel)
→ `WaitForJobs` polls `GET /api/rag/jobs/summary?ids=…` until `finished`
→ the run fails with the failed jobs listed if any job failed.

1. Import the pipeline (Author → Pipelines → Import from JSON, or `az datafactory pipeline create`).
2. Replace `api://<graphbuilder-app-id>` with the Application ID URI of the OntologyBuilder API app registration.
3. Give the factory's managed identity the OntologyBuilder app role **admin** (starting a sync is an admin action):
   Entra ID → Enterprise applications → OntologyBuilder API → Users and groups → add the factory's managed identity
   (or `New-MgServicePrincipalAppRoleAssignment`).
4. Network: the OntologyBuilder API is internal to the Container Apps environment. Call it through your Front Door /
   Application Gateway URL, or run the pipeline on a self-hosted integration runtime inside the VNet.
5. Parameters: `graphbuilderUrl` (per environment: dev, int, uat, preprod, prod), `workspace` (one product line,
   empty = all), `pollSeconds`.
6. Trigger it after the index refresh pipeline (Execute Pipeline activity or a tumbling-window / event trigger).

## Option B: start the Container Apps Job directly (no OntologyBuilder API call)

Terraform creates `gb-sync-manual` (initial build) and `gb-sync-nightly` (cron, `sync_cron`). From ADF, a Web activity
with managed-identity auth (resource `https://management.azure.com/`) can start the job:

```
POST https://management.azure.com/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.App/jobs/gb-sync-manual/start?api-version=<current Microsoft.App api-version>
```
and poll the execution it returns until its status is no longer running. The factory identity needs a role on the
job that allows `Microsoft.App/jobs/start/action` and read (e.g. a custom role). To run one product line, override the
container command at start time with `python -m graphbuilder.cli rag sync --all --ws <workspace>`.
Check the api-version and response shape against the current Microsoft.App REST reference before relying on it.
