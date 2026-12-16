# Keycloak `mcp` Realm — Resource Inventory

Inventory of the resources configured in the live Keycloak realm **`mcp`**
(`https://auth.tidbkit.com`, admin console `/admin/mcp/console`), captured from
the Keycloak Admin REST API and the realm export in
`/home/ubuntu/workspace/mcp/kc-export/`.

This document lists the **manually created** resources and distinguishes them
from Keycloak's built-in defaults. No secrets are recorded here — client
secrets, IdP client secrets, admin passwords, and TOTP seeds are intentionally
omitted.

> **TODO (maintainer): confirm the live client list.** `mcp-admin-web` is
> confirmed live. The fixed public MCP clients `tidb-mcp` / `tidb-mcp-trae` are
> the recommended setup (see §3.1) but were **not verified against the live
> realm** when this inventory was written, so they are marked **"to create"**
> below. Either confirm they exist, or create them from the settings in §3.1.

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
| Clients | `tidb-mcp`, `tidb-mcp-trae` | fixed public MCP clients (PKCE `S256`, localhost redirects) — **to create**, see §3.1 |
| Client scopes | `tidb-mcp:read` | default scope on all MCP clients |
| Client scopes | `tidb-mcp:write` | defined, not assigned |
| Client scopes | `tidb-mcp:admin` | defined, not assigned |
| Client scope | `tidb-mcp-unlock` | admin SPA only; adds the internal unlock audience |
| Authentication flows | `browser-stepup` | bound as the realm **browser flow** |
| Authentication flows | `google-post-login-otp` | bound as Google IdP **post login flow** |
| Identity provider | `google` | OIDC social login |
| Role | `default-roles-mcp` | auto-created composite realm role (realm default) |
| User | `syunka.tyo@gmail.com` | single federated user |
| Client registration | Trusted Hosts policy (anonymous) | DCR effectively disabled: it matches no host (`192.0.2.1`) and the DCR clients were deleted |

---

## 3. Clients

### 3.1 Manually created clients

**`mcp-admin-web`** — the admin web UI.

| Setting | Value |
| :--- | :--- |
| Client ID | `mcp-admin-web` |
| Access type | public (PKCE `S256`) |
| Standard flow | enabled |
| Redirect URIs | `http://localhost:5173/*`, `https://mcp-admin.tidbkit.com/*`, `https://mcp-admin-us-east-1.tidbkit.com/*`, `https://mcp-admin-ap-northeast-1.tidbkit.com/*` |
| Web origins | `http://localhost:5173`, `https://mcp-admin.tidbkit.com`, `https://mcp-admin-us-east-1.tidbkit.com`, `https://mcp-admin-ap-northeast-1.tidbkit.com` (**bare origins, no path**) |
| Post-logout redirects | `http://localhost:5173/*`, `https://mcp-admin.tidbkit.com/*`, plus both regional admin hosts (`https://mcp-admin-<region>.tidbkit.com/*`) |
| Default scopes | `web-origins acr profile roles basic email tidb-mcp-unlock` |
| Custom mappers | `amr` (`oidc-amr-mapper`), `auth_time`, and `tidb-mcp-unlock` (`oidc-audience-mapper`, **access token on, ID token off**) |

The admin SPA uses the current origin for redirect and post-logout URLs; do not
hard-code a regional URL into its frontend build. `https://mcp-admin.tidbkit.com`
is the non-regional host of the live deployment; the two per-region hosts are
kept for direct regional access. The admin-client-only
`tidb-mcp-unlock` audience mapper adds `aud=tidb-mcp-unlock` to its **access**
tokens so the backend can forward the user's token to that region's private MCP
listener. Without this mapper the regional admin rejects every token with
`InvalidAudienceError` (R25). Turn the mapper on for the access token only (ID
token off). Also ensure its access tokens include numeric `auth_time`, and
retain the existing `amr` mapper for MFA verification.

> **Web origins must be bare origins.** Use `https://mcp-admin-<region>.tidbkit.com`
> with **no path**. An entry such as `https://mcp-admin-<region>.tidbkit.com/*`
> never matches, so the browser's token (CORS) request gets no
> `Access-Control-Allow-Origin` header and login fails before the API is even
> called. Redirect and post-logout URIs *do* take the `/*` wildcard; web origins
> must not.

**`tidb-mcp` / `tidb-mcp-trae`** — fixed public MCP clients (Trae / VS Code / Claude Code). **Status: to create** — not confirmed to exist in the live realm (see the TODO at the top); create them with the settings below before use.

Every MCP tool now uses a **fixed, manually created public client** instead of a
dynamically registered one (DCR is disabled, §3.2). Create one client per tool
you onboard; the settings are the same.

| Setting | Value |
| :--- | :--- |
| Client ID | `tidb-mcp` (and/or `tidb-mcp-trae`) — **create before use** |
| Name | `TiDB MCP` |
| Access type | public (PKCE `S256`) |
| Standard flow | enabled |
| Redirect URIs | `http://127.0.0.1:*`, `http://localhost:*`, `http://localhost/*`, `http://127.0.0.1/*` |
| Web origins | `+` |
| Default scopes | `web-origins acr tidb-mcp:read profile roles basic email` |
| Audience | `oidc-audience-mapper`, `included.custom.audience=https://mcp.tidbkit.com` (access token on, ID token off) |

The `aud` is the single shared MCP resource URL `https://mcp.tidbkit.com` — the
same value every region sets as `YOMO_MCP_AUDIENCE` (§3.4). Onboard the tool by
creating the client with that mapper, then point the tool at it (Claude Code
example):

```bash
claude mcp add --transport http tidb-mcp https://mcp-us-east-1.tidbkit.com/mcp \
  --client-id tidb-mcp --callback-port 8765
```

`--client-id` skips registration entirely (DCR is disabled) and `--callback-port`
must fall inside the client's `http://localhost:*` redirect pattern. Trae / VS
Code use the equivalent "fixed client id + localhost callback" settings.

> MCP clients must **never** receive `tidb-mcp-unlock`: it is a client-specific
> scope on `mcp-admin-web` only and is never a realm default (§4.1).

### 3.2 Dynamically registered clients — disabled

Dynamic client registration is **off**. The anonymous Trusted Hosts registration
policy (host check on) is configured with a host that never occurs (`192.0.2.1`,
a reserved TEST-NET-1 address), so any `POST /clients` registration is rejected;
the four UUID MCP clients that had been created through DCR were deleted.
Onboard MCP tools with the fixed public clients above instead. Do not delete the
other anonymous registration policies (Max Clients Limit, Allowed Registration
Web Origins, …): the Trusted Hosts host list is the DCR on/off switch.

### 3.3 Built-in clients (for contrast — not manually created)

`account`, `account-console`, `admin-cli`, `broker`, `realm-management`,
`security-admin-console`.

### 3.4 One shared MCP audience for every region (regional deployment)

Every region serves its own public MCP resource URL (e.g.
`https://mcp-us-east-1.tidbkit.com` / `https://mcp-ap-northeast-1.tidbkit.com`),
but all regions share **one** audience: `https://mcp.tidbkit.com` (root, no
region). Each region sets `YOMO_MCP_AUDIENCE=https://mcp.tidbkit.com`, and every
fixed MCP client carries an `oidc-audience-mapper` for that same value (§3.1).
Because the audience is region-independent, adding a region only means pointing
its `YOMO_MCP_AUDIENCE` at the shared value — **no** Keycloak change per region
and no per-region mappers.

This replaced the earlier per-region design (a realm default client scope with
one audience mapper per region, inherited by DCR clients). That design is gone
and DCR is disabled: do **not** recreate it, and do not add per-region MCP
audiences.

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
| `tidb-mcp-unlock` | openid-connect | yes | audience mapper for `tidb-mcp-unlock` | admin SPA only (never an MCP client, never a realm default) |

`tidb-mcp:read` is listed in the realm's `defaultDefaultClientScopes`, so a newly
created client receives it automatically. There is no shared MCP-audience client
scope any more: each fixed MCP client carries its own `oidc-audience-mapper` for
`https://mcp.tidbkit.com` (§3.1).

`tidb-mcp-unlock` must never be a realm default scope, must never be attached to
an MCP client, and must never be granted by dynamic client registration (DCR is
disabled anyway, §3.2). Attach it only to `mcp-admin-web`. The SPA requests
ordinary `openid profile email` scopes; the dedicated audience is added by the
admin-client mapper.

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
| Trusted Hosts | `trusted-hosts` (anonymous) | hosts `192.0.2.1` (a host that never matches); `client-uris-must-match: true` |
| Allowed Registration Web Origins | `registration-web-origins` | (default) |
| Allowed Protocol Mapper Types | `allowed-protocol-mappers` | default OIDC/SAML mapper whitelist |
| Consent Required / Full Scope Disabled / Default Roles Disabled | `consent-required` / `scope` / `default-roles` | (default) |

**DCR is disabled by the Trusted Hosts policy above:** its only allowed host is
`192.0.2.1`, which no real registration request uses, so Keycloak rejects every
`POST /clients`. Do not add `127.0.0.1` / `localhost` back; onboard MCP tools
with fixed clients (§3.1). The other policies are left at their values purely as
defence in depth.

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
- **Audience binding** uses one shared MCP audience, `https://mcp.tidbkit.com`,
  added by an `oidc-audience-mapper` on each fixed MCP client (§3.1). Every
  region sets `YOMO_MCP_AUDIENCE` to that same value, so a new region needs no
  Keycloak change. The old realm-wide regional-audience default scope and the
  legacy per-client audience mapper are gone, and dynamic client registration
  (which used to mint per-region clients) is disabled. The admin-only
  `tidb-mcp-unlock` audience stays a client-specific scope on `mcp-admin-web`;
  the `tidb-mcp:read` scope itself has no mappers.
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
- the dynamically registered (UUID) MCP clients — those were created by the MCP
  OAuth dynamic client registration flow, which is now **disabled** (§3.2);
  onboard MCP tools with the fixed client this script creates (§3.1).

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

echo ">> Creating client tidb-mcp (fixed MCP client) ..."
api -X POST "$KC_URL/admin/realms/$REALM/clients" -d @- <<'JSON'
{
  "clientId": "tidb-mcp",
  "name": "TiDB MCP",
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
  "defaultClientScopes": ["web-origins", "acr", "tidb-mcp:read", "profile", "roles", "basic", "email"]
}
JSON
# Shared MCP audience (§3.4): one per-client audience mapper with the single
# value every region sets as YOMO_MCP_AUDIENCE. Access token on, ID token off.
api -X POST "$KC_URL/admin/realms/$REALM/clients/$(client_id tidb-mcp)/protocol-mappers/models" -d @- <<'JSON'
{
  "name": "tidb-mcp-audience",
  "protocol": "openid-connect",
  "protocolMapper": "oidc-audience-mapper",
  "config": {
    "included.custom.audience": "https://mcp.tidbkit.com",
    "id.token.claim": "false",
    "access.token.claim": "true",
    "introspection.token.claim": "true",
    "userinfo.token.claim": "false"
  }
}
JSON
# Onboard the tool with the fixed client id (DCR is disabled, §3.2):
#   claude mcp add --transport http tidb-mcp https://mcp-us-east-1.tidbkit.com/mcp \
#     --client-id tidb-mcp --callback-port 8765
# MCP clients must never receive the tidb-mcp-unlock audience.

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

# --- 6. Disable dynamic client registration ---------------------------------
echo ">> Disabling dynamic client registration ..."
# The anonymous Trusted Hosts policy's host check is the DCR on/off switch: with
# only 192.0.2.1 (a reserved TEST-NET-1 address no request uses) allowed, every
# POST /clients is rejected. Do not add 127.0.0.1 / localhost back; onboard MCP
# tools with the fixed client created above (§3.1, §3.2). Leave the other
# anonymous policies (Max Clients Limit, Allowed Registration Web Origins, ...)
# at their defaults -- only this host list disables DCR.
RID="$(realm_id)"
api -X POST "$KC_URL/admin/realms/$REALM/components" -d @- <<JSON
{
  "name": "Trusted Hosts",
  "providerId": "trusted-hosts",
  "providerType": "org.keycloak.services.clientregistration.policy.ClientRegistrationPolicy",
  "parentId": "$RID",
  "subType": "anonymous",
  "config": {
    "trusted-hosts": ["192.0.2.1"],
    "host-sending-registration-request-must-match": ["true"],
    "client-uris-must-match": ["true"]
  }
}
JSON

echo ">> Done. Realm '$REALM' recreated."
```

After the script completes, finish the remaining manual steps:

1. **Re-enroll the user.** Log in through Google once so Keycloak imports
   `syunka.tyo@gmail.com` and the federated identity; then set up TOTP in the
   account console.
2. **Verify the admin-only unlock mapper and numeric `auth_time` claim** on the
   `mcp-admin-web` access token. Never add `tidb-mcp-unlock` to realm defaults,
   to an MCP client, or to the dynamic-registration allowed scopes.
3. **Register each MCP tool** by creating a fixed public client with the shared
   audience mapper (the script creates `tidb-mcp`; add more as needed) and
   pointing the tool at it with `--client-id <id> --callback-port 8765`. DCR is
   disabled, so tools cannot self-register.
4. **Verify the shared audience on an MCP token** (§3.4 acceptance). Decode a
   `tidb-mcp` token and confirm its `"aud"` contains `https://mcp.tidbkit.com`
   (the shared value). Then hit a region's
   `/.well-known/oauth-protected-resource` and confirm it names the host the
   client reached.
