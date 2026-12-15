# Keycloak `mcp` Realm — Resource Inventory

Inventory of the resources configured in the live Keycloak realm **`mcp`**
(`https://auth.tidbkit.com`, admin console `/admin/mcp/console`), captured from
the Keycloak Admin REST API and the realm export in
`/home/ubuntu/workspace/mcp/kc-export/`.

This document lists the **manually created** resources and distinguishes them
from Keycloak's built-in defaults. No secrets are recorded here — client
secrets, IdP client secrets, admin passwords, and TOTP seeds are intentionally
omitted.

---

## 1. Access

| Item | Value |
| :--- | :--- |
| Realm name | `mcp` |
| Base URL | `https://auth.tidbkit.com` |
| Admin REST base | `https://auth.tidbkit.com/admin/realms/mcp` |
| Admin auth | master realm, `client_id=admin-cli`, user `admin` (password from `mcp/.env`, not stored here) |
| Container | `keycloak-dev` (`quay.io/keycloak/keycloak:latest`, `start-dev`) |
| Backing DB | TiDB (`KC_DB=mysql`), database `keycloak` |
| Enabled features | `step-up-authentication`, `db-tidb` |

Example token fetch (replace the password with the value from `.env`):

```bash
TOKEN=$(curl -s -X POST \
  "https://auth.tidbkit.com/realms/master/protocol/openid-connect/token" \
  -H "Content-Type: application/x-www-form-urlencoded" \
  -d "grant_type=password" -d "client_id=admin-cli" \
  -d "username=admin" -d "password=<KC_BOOTSTRAP_ADMIN_PASSWORD>" \
  | python3 -c "import sys,json;print(json.load(sys.stdin)['access_token'])")

curl -s "https://auth.tidbkit.com/admin/realms/mcp/clients" \
  -H "Authorization: Bearer $TOKEN"
```

---

## 2. Manually created resources (summary)

| Category | Resource | Notes |
| :--- | :--- | :--- |
| Realm | `mcp` | custom realm |
| Clients | `mcp-admin-web` | admin web UI (SPA) |
| Clients | `tidb-mcp-trae` | TiDB MCP (Trae / VS Code) |
| Clients | `016cf9dd-…`, `292b101a-…`, `7fe7609d-…`, `ff0a9e07-…` | dynamically registered MCP clients (Trae / Claude Code) |
| Client scopes | `tidb-mcp:read` | default scope on all MCP clients |
| Client scopes | `tidb-mcp:write` | defined, not assigned |
| Client scopes | `tidb-mcp:admin` | defined, not assigned |
| Client scope | `tidb-mcp-unlock` | admin SPA only; adds the internal unlock audience |
| Authentication flows | `browser-stepup` | bound as the realm **browser flow** |
| Authentication flows | `google-post-login-otp` | bound as Google IdP **post login flow** |
| Identity provider | `google` | OIDC social login |
| Role | `default-roles-mcp` | auto-created composite realm role (realm default) |
| User | `syunka.tyo@gmail.com` | single federated user |
| Client registration | Allowed Client Scopes policy | restricts DCR to `openid`, `tidb-mcp:read` |

---

## 3. Clients

### 3.1 Manually created clients

**`mcp-admin-web`** — the admin web UI.

| Setting | Value |
| :--- | :--- |
| Client ID | `mcp-admin-web` |
| Access type | public (PKCE `S256`) |
| Standard flow | enabled |
| Redirect URIs | `http://localhost:5173/*`, `https://mcp-admin-us-east-1.tidbkit.com/*`, `https://mcp-admin-ap-northeast-1.tidbkit.com/*` |
| Web origins | `http://localhost:5173`, `https://mcp-admin-us-east-1.tidbkit.com`, `https://mcp-admin-ap-northeast-1.tidbkit.com` |
| Post-logout redirects | `http://localhost:5173/*`, plus both regional admin hosts |
| Default scopes | `web-origins acr profile roles basic email tidb-mcp-unlock` |
| Custom mappers | `amr` (`oidc-amr-mapper`), `auth_time` on access tokens, and the unlock audience mapper |

The admin SPA uses the current origin for redirect and post-logout URLs; do not
hard-code a regional URL into its frontend build. The admin-client-only
`tidb-mcp-unlock` audience mapper adds `aud=tidb-mcp-unlock` to its access
tokens so the backend can forward the user's token to that region's private MCP
listener. Also ensure its access tokens include numeric `auth_time`, and retain
the existing `amr` mapper for MFA verification.

**`tidb-mcp-trae`** — the TiDB MCP client for Trae / VS Code.

| Setting | Value |
| :--- | :--- |
| Client ID | `tidb-mcp-trae` |
| Name | `TiDB MCP (Trae / VS Code)` |
| Access type | public (PKCE `S256`) |
| Standard flow | enabled |
| Redirect URIs | `http://127.0.0.1:*`, `http://localhost:*`, `http://localhost/*`, `http://127.0.0.1/*` |
| Web origins | `+` |
| Default scopes | `web-origins acr tidb-mcp:read mcp-resource-audience profile roles basic email` |
| Audience | via the realm default client scope `mcp-resource-audience` (see §3.4) |

> MCP clients get their `aud` from the realm-wide default client scope
> `mcp-resource-audience` (§3.4), not from a per-client mapper, so dynamically
> registered clients are covered too. MCP clients must not receive
> `tidb-mcp-unlock`.

### 3.2 Dynamically registered clients

Four public clients were created through dynamic client registration (MCP OAuth
flow). They use a UUID as `clientId`, are `localhost` redirect + `standard` flow
only, and inherit the realm default scopes `tidb-mcp:read` and
`mcp-resource-audience` (§3.4, §4.1) — the latter carries the regional audience
mappers, so DCR tokens get the regional `aud` without any per-client mapper:

| clientId | Name | Redirect URI |
| :--- | :--- | :--- |
| `016cf9dd-abbd-4c37-9195-227fd2bfa018` | Trae | `http://localhost:56507/callback` |
| `292b101a-c115-41f6-a834-279efe21338d` | Claude Code (tidb-mcp) | `http://localhost:60518/callback` |
| `7fe7609d-a591-4617-9726-7affc17566bb` | Claude Code (tidb-mcp) | `http://localhost:51253/callback` |
| `ff0a9e07-10b0-4189-a142-d2f719b8dcbf` | Claude Code (tidb-mcp) | `http://localhost:55651/callback` |

### 3.3 Built-in clients (for contrast — not manually created)

`account`, `account-console`, `admin-cli`, `broker`, `realm-management`,
`security-admin-console`.

### 3.4 Per-region MCP audiences (regional deployment)

Every region serves its own public MCP resource URL (e.g.
`https://mcp-us-east-1.tidbkit.com` / `https://mcp-ap-northeast-1.tidbkit.com`)
and sets `YOMO_MCP_AUDIENCE` to that URL. Keycloak must issue access tokens
whose `aud` contains it, or the region's public verifier rejects every call with
401. The old `yomo-mcp-resource-audience` mapper pinned
`aud=https://mcp.tidbkit.com` on `tidb-mcp-trae` **only**, so it never matched
the regional hostnames and dynamically registered clients got no audience at
all — every call from Claude Code / Trae returned 401.

**Implemented approach: one realm-wide default client scope.** Create a client
scope `mcp-resource-audience` that carries one `oidc-audience-mapper` per
regional resource URL, and add it to the realm's `defaultDefaultClientScopes`
(§12 scripts this). Because it is a *realm default* scope, every client —
`tidb-mcp-trae` and each dynamically registered (UUID) MCP client alike —
receives it automatically, so no per-client mapper is needed. This is what fixes
the DCR gap: the Allowed Client Scopes policy allows default scopes
(`allow-default-scopes=true`), so DCR clients inherit `mcp-resource-audience`
without the scope having to appear in the registration allow-list.

Trade-off: a token then carries the audience of **every** region, so it is valid
against any region's public listener, not just the one it was issued from. That
is acceptable here (all regions share one realm and one user base) and is
strictly better than the previous state, where the audience matched nothing.

**Stricter alternative (per-region scoping).** If tokens must be valid in one
region only, drop the realm default scope and add a single per-region mapper to
each MCP client instead. Dynamically registered clients inherit no custom
mappers and Keycloak's DCR API cannot attach protocol mappers after the fact, so
each DCR client would need a mapper patched in by an admin — which is why the
shared default scope is preferred.

MCP clients must never receive `tidb-mcp-unlock`: that scope stays a
client-specific default on `mcp-admin-web` and is never a realm default (§4.1).

The legacy hostname `tidb-mcp-<region>.tidbkit.com` stays routed through
`extra_hostnames`, but must be served with the **same** resource URL the client
uses: either keep it as `YOMO_MCP_RESOURCE_URL` until clients migrate, or add a
matching audience mapper and update the metadata. Never serve it with
`/.well-known/oauth-protected-resource` naming a different host than the one
the client reached.

---

## 4. Client scopes

### 4.1 Manually created scopes

| Scope | Protocol | In token scope | Mappers | Assigned as default |
| :--- | :--- | :--- | :--- | :--- |
| `tidb-mcp:read` | openid-connect | yes | none | yes (all MCP clients) |
| `tidb-mcp:write` | openid-connect | yes | none | no |
| `tidb-mcp:admin` | openid-connect | yes | none | no |
| `mcp-resource-audience` | openid-connect | no | one `oidc-audience-mapper` per regional MCP resource URL | yes (realm-wide, §3.4) |
| `tidb-mcp-unlock` | openid-connect | yes | audience mapper for `tidb-mcp-unlock` | admin SPA only |

`tidb-mcp:read` and `mcp-resource-audience` are also listed in the realm's
`defaultDefaultClientScopes`, so any newly registered client receives them
automatically. `mcp-resource-audience` is a pure audience container (it is not
added to the token's `scope` claim).

`tidb-mcp-unlock` must not be a realm default scope or be allowed by dynamic
client registration. Attach it only to `mcp-admin-web` (as a client-specific
default scope or mapper). The SPA requests ordinary `openid profile email`
scopes; the dedicated audience is added by the admin-client mapper.

> `tidb-mcp:write` and `tidb-mcp:admin` are defined but not currently attached
> to any client. They appear to be reserved for finer-grained access.

### 4.2 Built-in scopes (for contrast)

`profile`, `email`, `address`, `phone`, `roles`, `web-origins`, `acr`,
`basic`, `offline_access`, `microprofile-jwt`, `organization`,
`service_account`, `kc-admin-api`, plus the SAML scopes `role_list`,
`AuthnContextClassRef`, `saml_organization`.

---

## 5. Authentication flows

Two custom (non-built-in) flows:

### 5.1 `browser-stepup` (realm browser flow)

Bound as the realm `browserFlow` (replacing the default `browser`).

| Level | Execution | Requirement |
| :--- | :--- | :--- |
| 0 | Cookie (`auth-cookie`) | ALTERNATIVE |
| 0 | Kerberos (`auth-spnego`) | DISABLED |
| 0 | Identity Provider Redirector (`identity-provider-redirector`) | ALTERNATIVE |
| 0 | browser-stepup forms | ALTERNATIVE |
| 1 | Username Password Form (`auth-username-password-form`) | REQUIRED |

### 5.2 `google-post-login-otp` (Google IdP post-login flow)

Bound as the `postBrokerLoginFlowAlias` of the `google` identity provider, so a
TOTP step is enforced after Google login.

| Level | Execution | Requirement | Notes |
| :--- | :--- | :--- | :--- |
| 0 | OTP Form (`auth-otp-form`) | REQUIRED | uses the `otp-form` authenticator config |

---

## 6. Identity provider

| Setting | Value |
| :--- | :--- |
| Alias | `google` |
| Provider | `google` (OIDC) |
| Enabled | yes |
| Trust email | no |
| First broker login flow | (default) |
| Post broker login flow | `google-post-login-otp` |
| Sync mode | `IMPORT` |
| Issuer | `https://accounts.google.com` |
| Show in account console | `ALWAYS` |
| Client ID | present (`…apps.googleusercontent.com`) — **client secret omitted** |

---

## 7. Realm settings (selected)

| Setting | Value |
| :--- | :--- |
| `enabled` | true |
| `sslRequired` | `external` |
| `registrationAllowed` | false |
| `loginWithEmailAllowed` | true |
| `duplicateEmailsAllowed` | false |
| `resetPasswordAllowed` | false |
| `bruteForceProtected` | false |
| `accessTokenLifespan` | 300 s |
| `ssoSessionIdleTimeout` | 1800 s |
| `ssoSessionMaxLifespan` | 36000 s |
| OTP policy | `totp` / `HmacSHA1` / 6 digits / 30 s |
| `browserFlow` | `browser-stepup` |
| `directGrantFlow` | `direct grant` (default) |
| `clientAuthenticationFlow` | `clients` (default) |

Admin browser logins must continue to require OTP. The admin access token must
carry both the unlock audience and the `amr`/`auth_time` claims; the MCP's
internal listener enforces OTP and a maximum authentication age independently.

Realm `attributes` of note:

| Attribute | Value |
| :--- | :--- |
| `acr.loa.map` | `{"silver":"1","gold":"2"}` |
| `realmReusableOtpCode` | `false` |
| `oauth2DeviceCodeLifespan` | `600` |

---

## 8. Client registration policies (DCR restrictions)

Set on the realm to constrain dynamically registered clients:

| Policy | Type | Config |
| :--- | :--- | :--- |
| Allowed Client Scopes | `allowed-client-templates` (anonymous) | `allowed-client-scopes: [tidb-mcp:read, openid]`, `allow-default-scopes: true` |
| Allowed Client Scopes | `allowed-client-templates` (authenticated) | `allowed-client-scopes: [openid, tidb-mcp:read]`, `allow-default-scopes: true` |
| Max Clients Limit | `max-clients` (anonymous) | `max-clients: 200` |
| Trusted Hosts | `trusted-hosts` (anonymous) | hosts `127.0.0.1`, `localhost`; `client-uris-must-match: true` |
| Allowed Registration Web Origins | `registration-web-origins` | (default) |
| Allowed Protocol Mapper Types | `allowed-protocol-mappers` | default OIDC/SAML mapper whitelist |
| Consent Required / Full Scope Disabled / Default Roles Disabled | `consent-required` / `scope` / `default-roles` | (default) |

---

## 9. Roles

| Role | Composite | Origin |
| :--- | :--- | :--- |
| `default-roles-mcp` | yes | Keycloak default (auto-created with the realm) |
| `offline_access` | no | Keycloak default |
| `uma_authorization` | no | Keycloak default |

No custom realm roles beyond the auto-created defaults.

---

## 10. Users

| Field | Value |
| :--- | :--- |
| Username / email | `syunka.tyo@gmail.com` |
| User ID | `2ef855fb-6bb6-4e9a-8066-9f28f5b30164` |
| Name | 張 春華 |
| Enabled | yes |
| Email verified | no |
| TOTP | configured (6-digit, HmacSHA1, 30 s) — **seed omitted** |
| Federated identity | `google` (userId `107570744243700387056`) |
| Realm roles | `default-roles-mcp` |
| Client consents | `016cf9dd-…` and `tidb-mcp-trae` (scopes `profile`, `email`, `tidb-mcp:read`, `roles`) |

---

## 11. Notes & observations

- The realm-wide **browser flow is customized** (`browser-stepup`); the built-in
  `browser` flow is left untouched.
- **Audience binding** is realm-wide: the `mcp-resource-audience` default client
  scope carries one audience mapper per regional MCP resource URL
  (`https://mcp-us-east-1.tidbkit.com`, `https://mcp-ap-northeast-1.tidbkit.com`),
  so every MCP client — `tidb-mcp-trae` and each dynamically registered client —
  receives the regional `aud`. The legacy per-client
  `yomo-mcp-resource-audience` mapper (`aud=https://mcp.tidbkit.com`) is
  superseded. The admin-only `tidb-mcp-unlock` audience stays a client-specific
  scope on `mcp-admin-web`; the `tidb-mcp:read` scope itself has no mappers.
- `tidb-mcp:write` and `tidb-mcp:admin` scopes exist but are unused.
- The realm relies on **Google federation + TOTP**; there is no local password
  registration (`registrationAllowed=false`).
- Encryption key providers present: `rsa-generated`, `rsa-enc-generated`,
  `hmac-generated-hs512`, `aes-generated`.
- `clientProfiles` and `clientPolicies` are empty.
- There are **no groups**.

---

*Source: live Keycloak Admin REST API (`https://auth.tidbkit.com/admin/realms/mcp`)
and the realm export `mcp-realm.json` / `mcp-users-0.json` in
`/home/ubuntu/workspace/mcp/kc-export/`. Secrets are intentionally excluded.*

---

## 12. Recreate the manually created resources (fresh Keycloak)

The script below recreates **only the manually created resources** from
sections 2–8 on a freshly started Keycloak (empty database). It deliberately
omits everything Keycloak generates automatically:

- the built-in clients (`account`, `admin-cli`, `broker`, `realm-management`,
  `security-admin-console`, `account-console`);
- the built-in client scopes (`profile`, `email`, `roles`, `web-origins`, `acr`,
  `basic`, `offline_access`, `address`, `phone`, `microprofile-jwt`,
  `organization`, `service_account`, `kc-admin-api`, …);
- the built-in realm roles (`default-roles-mcp`, `offline_access`,
  `uma_authorization`) — `default-roles-mcp` is created with the realm;
- the default encryption key providers, the default `browser` / `clients` /
  `direct grant` / `registration` / `reset credentials` flows;
- the dynamically registered (UUID) MCP clients — those are created by the MCP
  OAuth dynamic client registration flow, not by this script.

Not recreated (must be handled separately, because they contain secrets or
live state):

- the **user** `syunka.tyo@gmail.com` and its TOTP seed / federated identity —
  re-enroll by logging in through Google;
- the **Google OAuth client secret** (`GOOGLE_CLIENT_SECRET`) — supplied as an
  environment variable at run time.

> **Validation note:** this script could not be end-to-end validated against the
> current live instance because that TiDB-backed deployment cannot create new
> realms (`Table 'keycloak.re1_0' doesn't exist` → HTTP 400
> `Database operation failed`). Run it against a freshly restarted Keycloak.

Save the content below as `recreate-mcp-realm.sh` and run it:

```bash
export KC_ADMIN_PASSWORD='<master-realm admin password>'
export GOOGLE_CLIENT_ID='<google oauth client id>'
export GOOGLE_CLIENT_SECRET='<google oauth client secret>'
bash recreate-mcp-realm.sh
```

Optional overrides: `KC_URL` (default `https://auth.tidbkit.com`),
`KC_ADMIN_USER` (default `admin`), `REALM` (default `mcp`).

```bash
#!/usr/bin/env bash
#
# Recreate the manually created resources of the Keycloak "mcp" realm.
# Intended for a freshly restarted Keycloak (empty database).
#
# Usage:
#   export KC_ADMIN_PASSWORD='<master-realm admin password>'
#   export GOOGLE_CLIENT_ID='<google oauth client id>'
#   export GOOGLE_CLIENT_SECRET='<google oauth client secret>'
#   bash recreate-mcp-realm.sh
#
# Optional overrides: KC_URL (https://auth.tidbkit.com), KC_ADMIN_USER (admin),
# REALM (mcp).

set -euo pipefail

KC_URL="${KC_URL:-https://auth.tidbkit.com}"
KC_ADMIN_USER="${KC_ADMIN_USER:-admin}"
REALM="${REALM:-mcp}"
: "${KC_ADMIN_PASSWORD:?export KC_ADMIN_PASSWORD}"
: "${GOOGLE_CLIENT_ID:?export GOOGLE_CLIENT_ID}"
: "${GOOGLE_CLIENT_SECRET:?export GOOGLE_CLIENT_SECRET}"

echo ">> Authenticating to $KC_URL ..."
TOKEN=$(curl -sf -X POST "$KC_URL/realms/master/protocol/openid-connect/token" \
  -H "Content-Type: application/x-www-form-urlencoded" \
  -d "grant_type=password" -d "client_id=admin-cli" \
  -d "username=$KC_ADMIN_USER" -d "password=$KC_ADMIN_PASSWORD" \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

api() { curl -sf -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" "$@"; }
realm_id() { api "$KC_URL/admin/realms/$REALM" | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])'; }
client_id() { api "$KC_URL/admin/realms/$REALM/clients?clientId=$1" \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)[0]["id"])'; }

# --- 1. Realm ----------------------------------------------------------------
echo ">> Creating realm $REALM ..."
api -X POST "$KC_URL/admin/realms" -d @- <<JSON
{
  "realm": "$REALM",
  "enabled": true,
  "sslRequired": "external",
  "registrationAllowed": false,
  "loginWithEmailAllowed": true,
  "duplicateEmailsAllowed": false,
  "resetPasswordAllowed": false,
  "bruteForceProtected": false,
  "accessTokenLifespan": 300,
  "ssoSessionIdleTimeout": 1800,
  "ssoSessionMaxLifespan": 36000,
  "otpPolicyType": "totp",
  "otpPolicyAlgorithm": "HmacSHA1",
  "otpPolicyDigits": 6,
  "otpPolicyPeriod": 30,
  "attributes": {"acr.loa.map": "{\"silver\":\"1\",\"gold\":\"2\"}", "realmReusableOtpCode": "false", "oauth2DeviceCodeLifespan": "600"}
}
JSON

# --- 2. Client scopes --------------------------------------------------------
echo ">> Creating client scopes ..."
for S in "tidb-mcp:read" "tidb-mcp:write" "tidb-mcp:admin" "tidb-mcp-unlock"; do
  api -X POST "$KC_URL/admin/realms/$REALM/client-scopes" -d @- <<JSON
{"name": "$S", "protocol": "openid-connect", "attributes": {"include.in.token.scope": "true"}}
JSON
done

# Region-wide MCP audience scope (§3.4): a realm *default* client scope carrying
# one audience mapper per regional resource URL, so every client (incl. each
# dynamically registered one) gets the regional `aud` without a per-client mapper.
api -X POST "$KC_URL/admin/realms/$REALM/client-scopes" -d @- <<'JSON'
{"name": "mcp-resource-audience", "protocol": "openid-connect", "attributes": {"include.in.token.scope": "false"}}
JSON
AUD_SCOPE_ID=$(api "$KC_URL/admin/realms/$REALM/client-scopes?name=mcp-resource-audience" \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)[0]["id"])')
for REGION in "us-east-1" "ap-northeast-1"; do
  api -X POST "$KC_URL/admin/realms/$REALM/client-scopes/$AUD_SCOPE_ID/protocol-mappers/models" -d @- <<JSON
{
  "name": "mcp-resource-audience-$REGION",
  "protocol": "openid-connect",
  "protocolMapper": "oidc-audience-mapper",
  "config": {
    "included.custom.audience": "https://mcp-$REGION.tidbkit.com",
    "id.token.claim": "false",
    "access.token.claim": "true",
    "introspection.token.claim": "true",
    "userinfo.token.claim": "false"
  }
}
JSON
done

# Give only the admin SPA's client-specific scope the unlock audience.
UNLOCK_SCOPE_ID=$(api "$KC_URL/admin/realms/$REALM/client-scopes?name=tidb-mcp-unlock" \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)[0]["id"])')
api -X POST "$KC_URL/admin/realms/$REALM/client-scopes/$UNLOCK_SCOPE_ID/protocol-mappers/models" -d @- <<'JSON'
{
  "name": "tidb-mcp-unlock-audience",
  "protocol": "openid-connect",
  "protocolMapper": "oidc-audience-mapper",
  "config": {
    "included.custom.audience": "tidb-mcp-unlock",
    "id.token.claim": "false",
    "access.token.claim": "true",
    "introspection.token.claim": "true",
    "userinfo.token.claim": "false"
  }
}
JSON

# Make tidb-mcp:read a realm-wide default scope (added on top of the built-ins).
READ_ID=$(api "$KC_URL/admin/realms/$REALM/client-scopes?name=tidb-mcp%3Aread" \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)[0]["id"])')
api -X PUT "$KC_URL/admin/realms/$REALM/default-default-client-scopes/$READ_ID"

# Make the regional MCP audience scope a realm default too, so all clients --
# including dynamically registered ones -- receive the regional `aud`. It is not
# added to the DCR allow-list; the Allowed Client Scopes policy grants realm
# defaults (allow-default-scopes=true), which covers dynamically registered clients.
api -X PUT "$KC_URL/admin/realms/$REALM/default-default-client-scopes/$AUD_SCOPE_ID"

# --- 3. Clients --------------------------------------------------------------
echo ">> Creating client mcp-admin-web ..."
api -X POST "$KC_URL/admin/realms/$REALM/clients" -d @- <<'JSON'
{
  "clientId": "mcp-admin-web",
  "publicClient": true,
  "standardFlowEnabled": true,
  "directAccessGrantsEnabled": false,
  "serviceAccountsEnabled": false,
  "redirectUris": ["http://localhost:5173/*", "https://mcp-admin-us-east-1.tidbkit.com/*", "https://mcp-admin-ap-northeast-1.tidbkit.com/*"],
  "webOrigins": ["http://localhost:5173", "https://mcp-admin-us-east-1.tidbkit.com", "https://mcp-admin-ap-northeast-1.tidbkit.com"],
  "attributes": {
    "pkce.code.challenge.method": "S256",
    "post.logout.redirect.uris": "http://localhost:5173/*##https://mcp-admin-us-east-1.tidbkit.com/*##https://mcp-admin-ap-northeast-1.tidbkit.com/*",
    "logout.confirmation.enabled": "false",
    "display.on.consent.screen": "false"
  },
  "defaultClientScopes": ["web-origins", "acr", "profile", "roles", "basic", "email", "tidb-mcp-unlock"]
}
JSON
api -X POST "$KC_URL/admin/realms/$REALM/clients/$(client_id mcp-admin-web)/protocol-mappers/models" -d @- <<'JSON'
{
  "name": "amr",
  "protocol": "openid-connect",
  "protocolMapper": "oidc-amr-mapper",
  "config": {"id.token.claim": "false", "lightweight.claim": "false", "access.token.claim": "true", "introspection.token.claim": "true", "userinfo.token.claim": "false"}
}
JSON
api -X POST "$KC_URL/admin/realms/$REALM/clients/$(client_id mcp-admin-web)/protocol-mappers/models" -d @- <<'JSON'
{
  "name": "auth_time",
  "protocol": "openid-connect",
  "protocolMapper": "oidc-usersessionmodel-note-mapper",
  "config": {
    "user.session.note": "AUTH_TIME",
    "claim.name": "auth_time",
    "jsonType.label": "long",
    "id.token.claim": "true",
    "access.token.claim": "true",
    "introspection.token.claim": "true",
    "userinfo.token.claim": "false"
  }
}
JSON

echo ">> Creating client tidb-mcp-trae ..."
api -X POST "$KC_URL/admin/realms/$REALM/clients" -d @- <<'JSON'
{
  "clientId": "tidb-mcp-trae",
  "name": "TiDB MCP (Trae / VS Code)",
  "publicClient": true,
  "standardFlowEnabled": true,
  "directAccessGrantsEnabled": false,
  "serviceAccountsEnabled": false,
  "redirectUris": ["http://127.0.0.1:*", "http://localhost:*", "http://localhost/*", "http://127.0.0.1/*"],
  "webOrigins": ["+"],
  "attributes": {
    "pkce.code.challenge.method": "S256",
    "oauth2.device.authorization.grant.enabled": "true",
    "post.logout.redirect.uris": "+"
  },
  "defaultClientScopes": ["web-origins", "acr", "tidb-mcp:read", "mcp-resource-audience", "profile", "roles", "basic", "email"]
}
JSON
# No per-client audience mapper: the regional `aud` comes from the realm default
# scope `mcp-resource-audience` (created in section 2), so dynamically registered
# clients inherit it too. See §3.4.

# --- 4. Authentication flows -------------------------------------------------
echo ">> Creating authentication flows ..."
# 4.1 browser-stepup
api -X POST "$KC_URL/admin/realms/$REALM/authentication/flows" -d @- <<'JSON'
{"alias": "browser-stepup", "providerId": "basic-flow", "topLevel": true, "builtIn": false,
 "description": "Browser flow: password only; OTP is enforced via the Google post-login flow."}
JSON
for P in auth-cookie auth-spnego identity-provider-redirector; do
  api -X POST "$KC_URL/admin/realms/$REALM/authentication/flows/browser-stepup/executions/execution" -d "{\"provider\":\"$P\"}"
done
api -X POST "$KC_URL/admin/realms/$REALM/authentication/flows/browser-stepup/executions/flow" -d @- <<'JSON'
{"alias": "browser-stepup forms", "type": "basic-flow", "provider": "registration-page-form",
 "description": "Username, password and other auth forms."}
JSON
api -X POST "$KC_URL/admin/realms/$REALM/authentication/flows/browser-stepup/executions/execution" \
  -d '{"provider":"auth-username-password-form","flowAlias":"browser-stepup forms"}'
api "$KC_URL/admin/realms/$REALM/authentication/flows/browser-stepup/executions" | python3 -c '
import sys, json
want = {"Cookie": "ALTERNATIVE", "Kerberos": "DISABLED", "Identity Provider Redirector": "ALTERNATIVE",
        "browser-stepup forms": "ALTERNATIVE", "Username Password Form": "REQUIRED"}
for e in json.load(sys.stdin):
    r = want.get(e["displayName"])
    if r:
        print(e["id"], r)
' | while read -r ID REQ; do
  api -X PUT "$KC_URL/admin/realms/$REALM/authentication/flows/browser-stepup/executions" \
    -d "{\"id\":\"$ID\",\"requirement\":\"$REQ\"}"
done

# 4.2 google-post-login-otp
api -X POST "$KC_URL/admin/realms/$REALM/authentication/flows" -d @- <<'JSON'
{"alias": "google-post-login-otp", "providerId": "basic-flow", "topLevel": true, "builtIn": false,
 "description": "Enforce TOTP after Google login."}
JSON
api -X POST "$KC_URL/admin/realms/$REALM/authentication/flows/google-post-login-otp/executions/execution" \
  -d '{"provider":"auth-otp-form"}'
api "$KC_URL/admin/realms/$REALM/authentication/flows/google-post-login-otp/executions" | python3 -c '
import sys, json
for e in json.load(sys.stdin):
    if e["displayName"] == "OTP Form":
        print(e["id"])
' | while read -r ID; do
  api -X PUT "$KC_URL/admin/realms/$REALM/authentication/flows/google-post-login-otp/executions" \
    -d "{\"id\":\"$ID\",\"requirement\":\"REQUIRED\"}"
done

# Bind the custom flow as the realm browser flow.
api -X PUT "$KC_URL/admin/realms/$REALM" -d '{"browserFlow": "browser-stepup"}'

# --- 5. Identity provider ----------------------------------------------------
echo ">> Creating google identity provider ..."
api -X POST "$KC_URL/admin/realms/$REALM/identity-provider/instances" -d @- <<JSON
{
  "alias": "google",
  "providerId": "google",
  "enabled": true,
  "trustEmail": false,
  "postBrokerLoginFlowAlias": "google-post-login-otp",
  "config": {
    "clientId": "$GOOGLE_CLIENT_ID",
    "clientSecret": "$GOOGLE_CLIENT_SECRET",
    "issuer": "https://accounts.google.com",
    "syncMode": "IMPORT",
    "showInAccountConsole": "ALWAYS"
  }
}
JSON

# --- 6. Client registration policy: Allowed Client Scopes --------------------
echo ">> Creating client registration policy ..."
# allow-default-scopes=true is what lets dynamically registered clients inherit
# the realm defaults (tidb-mcp:read and, crucially, mcp-resource-audience with
# its regional audience mappers -- see §3.4). Those defaults are deliberately
# NOT repeated in allowed-client-scopes: that list only governs scopes a client
# may *request*, and adding mcp-resource-audience there is unnecessary. Never add
# tidb-mcp-unlock here.
RID="$(realm_id)"
for SUB in anonymous authenticated; do
  api -X POST "$KC_URL/admin/realms/$REALM/components" -d @- <<JSON
{
  "name": "Allowed Client Scopes",
  "providerId": "allowed-client-templates",
  "providerType": "org.keycloak.services.clientregistration.policy.ClientRegistrationPolicy",
  "parentId": "$RID",
  "subType": "$SUB",
  "config": {"allow-default-scopes": ["true"], "allowed-client-scopes": ["openid", "tidb-mcp:read"]}
}
JSON
done

echo ">> Done. Realm '$REALM' recreated."
```

After the script completes, finish the remaining manual steps:

1. **Re-enroll the user.** Log in through Google once so Keycloak imports
   `syunka.tyo@gmail.com` and the federated identity; then set up TOTP in the
   account console.
2. **Verify the admin-only unlock mapper and numeric `auth_time` claim** on the
   `mcp-admin-web` access token. Never add `tidb-mcp-unlock` to realm defaults
   or the dynamic-registration allowed scopes.
3. **Register the MCP clients** (`tidb-mcp-trae` is created by the script; the
   UUID clients are created on demand by the MCP dynamic client registration).
4. **Verify the regional audience on an MCP token** (§3.4 acceptance). Decode a
   `tidb-mcp-trae` token and one from a dynamically registered (UUID) client and
   confirm both carry `"aud": [..., "https://mcp-<region>.tidbkit.com"]`. Then
   hit that region's `/.well-known/oauth-protected-resource` and confirm it names
   the same host the client used.
