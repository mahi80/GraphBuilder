# Admin console: connect, build, run and schedule without editing files

Open OntologyBuilder, sign in as an admin, click **⚙ Connections** (top right). Everything below happens in that
page. Nothing you do here can change or delete your search indexes: OntologyBuilder only reads them.

| Tab | What you do there | Takes |
|---|---|---|
| **Setup** | A checklist of 11 steps with a status for each; every step has a button that opens the tab that fixes it | — |
| **Connections** | Tell OntologyBuilder where your indexes are and test the connection | 5 min |
| **Mapping** | Choose which fields are titles, chapters and books; turn on text extraction; preview the graph | 10 min |
| **Checks** | Preflight (will the import work?) and Profile (how big, which fields are empty) | 5 min |
| **Runs** | Start a sync for one index, a product line or everything; watch progress; retry failed runs | minutes to hours |
| **Evaluate** | Upload test questions and see whether Azure + graph beats Azure alone | 10 min |
| **Schedule & ADF** | See the nightly schedule, run a sync now, download the Data Factory pipeline, copy the retrieval API call | 15 min |
| **Settings** | Read-only view of retries, timeouts, the judge and which secrets are set | — |

## Step by step (first time)

**1. Connections**
1. *Search service endpoint*: `https://<your-search-service>.search.windows.net`.
2. *Sign-in*: leave **Managed identity** (recommended; the Terraform deployment gives OntologyBuilder read access).
   Use *API key* only if your admin put a key in Key Vault, and type the setting name, not the key.
3. Click **Add index** for each index: index name or alias (e.g. `techdocs-alm-2612`), product (`ALM`),
   version (`2612`), product line (`alm`: one graph per product line, all versions inside).
4. Click **Test connection**. Green = OntologyBuilder can read it and shows the number of chunks and the field list.
   Red shows what to fix in plain words (for example "give the managed identity Search Index Data Reader").
   Yellow warnings, such as "chunk_id is not sortable", mean the import works but has a limit until the index
   owners change it.

**2. Mapping** (once for all indexes with the same fields)
1. Pick the index to preview.
2. Choose the fields: *title* (`title`), *topic id* (`topic_id`), *topic type* (`topic_type`), *book*
   (`book_title`, grouped by `book_id`), *chapter* (`chapter_title`).
3. Keep **Extract from text** on: it finds standards (21 CFR Part 11, ISO 26262), menu paths, UI names and
   cross-references in the chunk text. This is what builds the graph for products whose application / command
   fields are empty (ALM).
4. Click **Preview**: you see how full each field is and the first entities and links the graph would get.
   Nothing is written. Click **Save mapping** when it looks right.

**3. Checks**: run **Preflight** for all indexes (must be green or yellow), then **Profile** (size, empty
fields, estimated graph, time to sync). Download the CSV if you want to share it.

**4. Runs**: click **Sync a product line** (or *Sync everything*). Progress updates on its own. A second click
while a sync runs does not start a duplicate: you get the running one back. If a run fails, the error is shown
in the history; fix the cause and click **Retry**.

**5. Evaluate**: no questions yet? Click **Generate questions**: the app writes questions from the index (each one
labelled with the chunk it came from) plus a few the documentation should *not* answer. Review a sample, then
**Use in the evaluation**, or upload your own file of 30-50 real questions. Click **Run**. The table compares *index only*, *fused* (with the graph) and *fused + Cohere*;
the best is highlighted. **Download A/B report** gives a Markdown report per question (better / worse with the
graph), the **silent errors** to fix first (answered with the wrong chunk, or answered when the docs don't
cover it) and questions the documentation doesn't cover. **Save as regression set**: from then on every change
to the catalog is checked against these questions first (Connections shows the result, or blocks the change
when the platform team set `GB_CHANGE_GATE=block`; *Save anyway* is recorded in the audit log).

**6. Schedule & ADF**
- The nightly sync time is shown in plain words (set by your platform team in Terraform `sync_cron`).
- **Run now** starts a sync immediately.
- **Data Factory**: click *Download pipeline*: the file already contains your OntologyBuilder URL and sign-in
  audience. Follow the numbered steps on the page: import it in Data Factory Studio, give the factory's managed
  identity the OntologyBuilder `admin` app role, run it once, then add a trigger after your index refresh.
- **Retrieval API**: copy the URL and example request for your existing retrieval pipeline.

## Good to know

| Question | Answer |
|---|---|
| Can I break something? | Every save is a new version: **Connections → History → Restore** puts any earlier version back. The search indexes are never written to |
| Who can open the console? | Admins only (role `admin`). Every change is in the audit log |
| Where are passwords and keys? | In Key Vault. The console never shows or accepts them; *Settings* only says whether each one is set |
| Does the YAML file still work? | Yes: until the first save in the console, OntologyBuilder reads `rag-sources.yaml`. After that the console is the source; **Download YAML** exports it, **Upload YAML** imports one |
| Retries and timeouts? | Built in (see *Settings*): search and Cohere calls retry on throttling and errors, Cosmos calls time out and retry, a stuck job is recovered and fails after 3 lost workers |
