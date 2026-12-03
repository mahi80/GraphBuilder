# Company sign-in (SSO): OIDC or SAML

OntologyBuilder supports both enterprise sign-in standards. Pick the row that matches your identity provider (IdP):

| Your IdP | Use | Section |
|---|---|---|
| **Microsoft Entra ID** (Azure AD) | OIDC | [Entra ID](#microsoft-entra-id-recommended-on-azure) |
| Entra ID where users sign in through ADFS / Ping / Okta (federated domain) | OIDC with Entra: it already brokers your SAML IdP | [Entra ID](#microsoft-entra-id-recommended-on-azure) |
| **Okta**, **Ping**, **Keycloak**, **Google Workspace**, **ADFS 2016+** | OIDC (preferred), or SAML | [Other OIDC IdPs](#okta-ping-adfs-keycloak-oidc) |
| An IdP that only offers **SAML 2.0** | **Native SAML** | [SAML](#native-saml-20) |
| AWS shop with a SAML IdP | Native SAML, or Amazon Cognito federating the SAML IdP | [SAML](#native-saml-20) · [Cognito](#amazon-cognito-incl-saml-federation) |

**How roles work.** OntologyBuilder has four roles: `viewer` < `reviewer` < `editor` < `admin`. They come from the IdP:
either **app roles** whose values are exactly those words (recommended), or **groups** mapped with
`GB_OIDC_ROLE_MAP` / `oidc_role_map` (used for SAML too), e.g. `{"<group-object-id>": "editor"}`. A user with no
role is refused, unless you set a default role (`oidc_default_role = "viewer"`). Every sign-in and refusal goes to the
audit log. Once a role map is set, **only mapped values count**: a generic IdP group that happens to be called "Admin"
no longer grants admin. To use app roles and a group map together, add the app roles to the map
(`{"admin": "admin", "editor": "editor", …}`) or set `GB_OIDC_ROLE_PASSTHROUGH=true`.

**Where to put the settings.** Cloud deployments: in `infra/<cloud>/terraform.tfvars` (then re-run the deploy
script). Docker / local: in `.env` (`GB_*` variables). The redirect / reply URL to register at the IdP is printed by
`terraform -chdir=infra/<cloud> output sso_redirect_uri` (OIDC) or `saml_sp_metadata_url` (SAML). Behind your own
domain or a reverse proxy, set `public_url` / `GB_PUBLIC_URL` so those URLs use the external name.

---

## Microsoft Entra ID (recommended on Azure)

1. **Redirect URI:** `terraform -chdir=infra/azure output sso_redirect_uri`
   (looks like `https://web.<…>.azurecontainerapps.io/api/auth/oidc/callback`).
2. [Entra admin center](https://entra.microsoft.com) → **Identity → Applications → App registrations → New registration**:
   - Name: `OntologyBuilder`
   - Supported account types: **Accounts in this organizational directory only**
   - Redirect URI: platform **Web**, paste the URI from step 1 → **Register**
3. On the app's **Overview** page, copy the **Application (client) ID** and **Directory (tenant) ID**.
4. **Certificates & secrets → Client secrets → New client secret** → copy the **Value** now (it's shown only once).
5. **App roles → Create app role** four times:

   | Display name | Allowed member types | Value |
   |---|---|---|
   | Viewer | Users/Groups + Applications | `viewer` |
   | Reviewer | Users/Groups | `reviewer` |
   | Editor | Users/Groups | `editor` |
   | Admin | Users/Groups | `admin` |
6. **Enterprise applications → OntologyBuilder → Users and groups → Add user/group:** assign your groups to roles (e.g.
   *PLM-Doc-Reviewers → Reviewer*). Optional: *Properties → Assignment required = Yes*, so only assigned people get
   in.
7. **Manifest:** set `"requestedAccessTokenVersion": 2` under `"api"` (older manifest editor: `"accessTokenAcceptedVersion": 2`). Needed for service tokens, harmless otherwise.
8. In `infra/azure/terraform.tfvars`:
   ```hcl
   oidc_issuer        = "https://login.microsoftonline.com/<tenant-id>/v2.0"
   oidc_jwks_url      = "https://login.microsoftonline.com/<tenant-id>/discovery/v2.0/keys"
   oidc_client_id     = "<application (client) ID>"
   oidc_audience      = "<application (client) ID>"
   # oidc_client_secret: export TF_VAR_oidc_client_secret="<secret value>"  (goes to Key Vault; keep it out of tfvars)
   ```
   then `./deploy/azure.sh`. Open the app: **Sign in with SSO** → Microsoft sign-in → back in OntologyBuilder.

**Groups instead of app roles?** Token configuration → *Add groups claim* → Security groups (ID token), then
`oidc_role_map = { "<group-object-id>" = "editor", … }`. Prefer app roles: users in more than ~200 groups get no
groups claim at all.

**Service-to-service (your chatbot backend):**
- Expose an API → Application ID URI `api://<client-id>`.
- Assign the chatbot's identity the **Viewer** app role.
- The chatbot requests a token for `api://<client-id>/.default` and sends it as `Authorization: Bearer`.

See [azure.md §8](azure.md#8-connect-your-chatbot).

---

## Okta, Ping, ADFS, Keycloak (OIDC)

Create a **web** application (authorization code flow, confidential client) with:

| Setting at the IdP | Value |
|---|---|
| Sign-in redirect URI | `https://<your OntologyBuilder host>/api/auth/oidc/callback` |
| Grant type | Authorization Code (PKCE is used automatically) |
| Scopes | `openid profile email` (+ `groups` if your IdP needs it) |
| Groups/roles claim | Add a claim (e.g. `groups`) to the **ID token** |

OntologyBuilder settings:

| Setting | Okta (custom authorization server) | ADFS 2016+ | Keycloak |
|---|---|---|---|
| `oidc_issuer` | `https://<org>.okta.com/oauth2/default` | `https://<adfs-host>/adfs` | `https://<host>/realms/<realm>` |
| `oidc_jwks_url` | `<issuer>/v1/keys` | `https://<adfs-host>/adfs/discovery/keys` | `<issuer>/protocol/openid-connect/certs` |
| `oidc_client_id` / `oidc_client_secret` | from the app | from the application group | from the client |
| `oidc_roles_claim` (AWS var / `GB_OIDC_ROLES_CLAIM`) | `groups` | `role` or `group` (claim rule) | `groups` |
| `oidc_role_map` | `{"PLM-Admins": "admin", …}` | same | same |

OntologyBuilder reads the IdP's `/.well-known/openid-configuration`, so only the issuer must be exact. ADFS: create an
**Application Group → Server application** (gives the secret), and add issuance transform rules that put group
names into the ID token.

---

## Native SAML 2.0

For IdPs that only offer SAML (or where security mandates it). OntologyBuilder acts as a SAML **service provider**:

1. **Give your IdP admin OntologyBuilder's SP metadata URL:**
   `terraform -chdir=infra/<cloud> output saml_sp_metadata_url` (`https://<host>/api/auth/saml/metadata`). If they
   prefer typing it in:

   | IdP field | Value |
   |---|---|
   | Entity ID / Audience | `https://<host>/api/auth/saml/metadata` |
   | ACS / Reply URL (HTTP-POST) | `https://<host>/api/auth/saml/acs` |
   | Name ID | email address (or any stable id) |
   | Sign | the **assertion** (or the whole response), **SHA-256** |
   | Encrypt assertion | **off** (the connection is HTTPS) |
   | Attributes | email + a groups/role attribute |

2. **Ask them for the IdP's federation metadata URL**, e.g.:
   - Entra ID: Enterprise app → *Single sign-on → SAML* → **App Federation Metadata Url**
   - Okta: *Sign On* tab → **Metadata URL**
   - ADFS: `https://<adfs-host>/FederationMetadata/2007-06/FederationMetadata.xml`
3. Settings:
   ```hcl
   saml_idp_metadata_url = "<IdP federation metadata URL>"   # this switches the app to SAML
   saml_role_attribute   = ""                                  # optional; 'groups', 'role' and the Microsoft group claim are tried
   oidc_role_map         = { "PLM-Admins" = "admin", "PLM-Editors" = "editor", "PLM-Reviewers" = "reviewer" }
   ```
   (Docker: `GB_AUTH_MODE=saml`, `GB_SAML_IDP_METADATA=…`, `GB_OIDC_ROLE_MAP={"PLM-Admins":"admin"}`.)
4. Re-deploy, open the app → **Sign in with SSO**.

**What OntologyBuilder checks on every SAML response** before signing anyone in:
- the XML signature with the IdP certificate from its metadata. SHA-1 is refused, and only the signed assertion is
  read; responses with more than one assertion are rejected (prevents signature wrapping).
- issuer, audience, recipient / destination
- the validity window (2 minutes clock skew)
- `InResponseTo` matches the request OntologyBuilder sent
- the assertion ID was never used before (replay protection, shared by all API replicas)

Rejections are written to the audit log with the reason.

Notes:
- Sign-in starts from OntologyBuilder (SP-initiated). To allow the IdP's app tile (IdP-initiated), set
  `GB_SAML_ALLOW_IDP_INITIATED=true`.
- IdP certificate rollover: the metadata URL is re-read when the app restarts. Restart the API revision after the
  IdP switches certificates (or publish both certificates in the metadata ahead of time; OntologyBuilder accepts any
  signing certificate listed there).
- API calls from services in a SAML setup: also set `oidc_issuer` / `oidc_jwks_url` / `oidc_audience` (e.g. Entra
  ID); the API then accepts those bearer tokens alongside SAML browser sessions.

---

## Amazon Cognito (incl. SAML federation)

Cognito user pools can federate a SAML IdP and give OntologyBuilder plain OIDC:

1. User pool → **Sign-in experience → Federated identity provider sign-in → Add identity provider → SAML** →
   upload your IdP's metadata. In the IdP, set Cognito's ACS: `https://<domain>.auth.<region>.amazoncognito.com/saml2/idpresponse`.
2. **Attribute mapping:** email → `email`; the IdP's groups attribute → a custom attribute, e.g. `custom:groups`.
3. **App integration → App client:** confidential client, hosted UI on.
   - Allowed callback URL = `terraform -chdir=infra/aws output sso_redirect_uri`
   - Scopes `openid email profile`
   - Identity provider = your SAML IdP
4. `infra/aws/terraform.tfvars`:
   ```hcl
   oidc_issuer        = "https://cognito-idp.<region>.amazonaws.com/<user-pool-id>"
   oidc_client_id     = "<app client id>"
   oidc_client_secret = "<app client secret>"     # stored in Secrets Manager
   oidc_roles_claim   = "custom:groups"           # or cognito:groups if you manage Cognito groups
   oidc_role_map      = { "PLM-Admins" = "admin" }
   ```

---

## Troubleshooting

| Message | Meaning | Fix |
|---|---|---|
| `AADSTS50011` / redirect URI mismatch | URL registered at the IdP differs | copy `sso_redirect_uri` exactly; set `public_url` behind custom domains |
| "signed in, but you have no OntologyBuilder role" | no app role / mapped group | assign the user/group a role; check `oidc_role_map` keys (group **object IDs** for Entra) |
| "state mismatch" / "sign-in session expired" | the sign-in took > 10–15 minutes, or cookies are blocked | start again; allow cookies for the OntologyBuilder host |
| SAML "signature verification failed" | wrong / rolled certificate, or SHA-1 signing | update metadata URL / restart API; set the IdP to SHA-256 |
| SAML "encrypted assertions are not supported" | IdP encrypts the assertion | turn assertion encryption off for this app |
| SAML "assertion is for a different audience" | Entity ID differs | the IdP's Audience must equal `…/api/auth/saml/metadata` (or set `GB_SAML_SP_ENTITY_ID`) |
| Sign-in loops back to the login page | cookie not set over HTTP | use HTTPS (Container Apps / ALB with a certificate); `public_url` must start with `https://` |
