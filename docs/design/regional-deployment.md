# Regional Deployment: Specification

Status: proposed · 2026-12-15 · Scope: `pytidb/ext/mcp`, `admin-web`, `docs/ddl`, `deploy/terraform`, Keycloak realm `mcp`

This document is the implementation brief. It assumes the credential scheme in
[credential-protection.md](credential-protection.md) (Argon2id `K_user`, two-layer
AES-GCM with versioned `K_server`, RAM-only unlock store) and does **not** change it.

Key words MUST / SHOULD / MAY are used as in RFC 2119.

---

## 1. Decisions (already made)

| # | Decision |
|---|---|
| D1 | **One full stack per AWS region**: admin frontend + admin backend + MCP server + meta DB. No component calls another region. |
| D2 | **Keycloak is shared** (`https://auth.tidbkit.com/realms/mcp`). Identity (`sub`) is the same in every region. |
| D3 | **Meta DB per region**, in the same region, reached over a **private endpoint** (no public firewall rule). |
| D4 | **`K_SERVER_V*` differs per region.** A region's ciphertext is useless in another region. |
| D5 | Admin backend → MCP server traffic stays **inside the region's VPC** (ECS Service Connect) on an **internal-only port** never published through Cloudflare. |
| D6 | Unlock calls are authorized by the **end user's own access token** (forwarded by the admin backend), with a **dedicated unlock audience**, MFA, and a fresh `auth_time`. The owner `sub` always comes from the verified token. |
| D7 | Hostnames are **one level** under `tidbkit.com` (free Universal SSL): `mcp-<region>.tidbkit.com`, `mcp-admin-<region>.tidbkit.com`. |
| D8 | MCP server runs **exactly one task** per region (unlock state is per process). |

Rationale (short): `K_user` never leaves its region; no cross-region networking;
a region's outage or compromise is contained; connection profiles are region-bound
anyway (private endpoints are only reachable in-region).

## 2. Target architecture (per region)

```
                         Cloudflare (tunnel mcp-<short>)
 Claude / MCP client ──► mcp-<region>.tidbkit.com ─────────────┐
 Browser ──────────────► mcp-admin-<region>.tidbkit.com ──┐    │
                                                          ▼    ▼
 VPC mcp-<short> (private subnets, ECS cluster mcp-<short>)    cloudflared (2 tasks)
                                                          │    │
                     http://mcp-admin:8000  ◄─────────────┘    └──► http://tidb-mcp:8080   (public port: /mcp, /.well-known/*)
                     admin backend + SPA                            MCP server (1 task)
                          │  http://tidb-mcp-internal:8081  (internal port: /unlock, /unlock-status,
                          └─────────────────────────────────►        /test-connection, /healthz)
                          │                                         │
                          └────────── meta DB private endpoint ◄────┘   (TiDB Cloud Starter, same region, :4000)

 Shared: Keycloak auth.tidbkit.com   ·   Per region: Secrets Manager <short>/mcp, <short>/mcp-admin
```

Region codes: `us-east-1` → short `use1`; `ap-northeast-1` → short `apne1`.

## 3. MCP server (`pytidb/ext/mcp`)

### M1. Two listeners: public and internal (MUST)

- **Public listener** (existing, `0.0.0.0:8080`): serves the MCP transport (`/mcp`)
  and `/.well-known/oauth-protected-resource`. It MUST NOT serve `/unlock`,
  `/unlock-status`, `/test-connection`; requests to those paths return `404`.
- **Internal listener** (new, `0.0.0.0:${YOMO_MCP_INTERNAL_PORT}`, default `8081`):
  serves only
  - `POST /unlock`
  - `GET  /unlock-status`
  - `POST /test-connection`
  - `GET  /healthz` (no auth; returns `{"ok": true}`; used by the ECS health check;
    MUST NOT touch the meta DB or reveal state)
- Both listeners run in the **same process** so they share the in-memory
  `UnlockStore`. Implementation hint: a second Starlette app with these routes,
  served by a second `uvicorn.Server` in the same event loop (`asyncio.gather`), or
  `uvicorn.Config(...)` ×2. The existing `@mcp.custom_route` registrations for these
  paths move to the internal app.
- If `YOMO_MCP_INTERNAL_PORT` is set to `0`/empty, the internal listener is disabled
  (local dev) and the routes are not served at all (they MUST NOT fall back to the
  public listener).

### M2. Authorization on internal routes (MUST)

`/unlock`, `/unlock-status`, `/test-connection` verify the bearer token with a
**separate verifier** from the public `/mcp` one:

| Check | Setting | Failure |
|---|---|---|
| Signature via issuer JWKS, `iss`, `exp`, `nbf` | existing `YOMO_MCP_OIDC_DISCOVERY_URL` | 401 |
| `aud` contains the unlock audience | `YOMO_MCP_UNLOCK_AUDIENCE` (e.g. `tidb-mcp-unlock`) — **required**; server refuses to start the internal listener without it | 401 |
| MFA: `amr` contains one of the accepted methods | `YOMO_MCP_UNLOCK_MFA_AMR` (default `otp`) | 403 |
| Freshness: `now - auth_time ≤ max age` | `YOMO_MCP_UNLOCK_MAX_AUTH_AGE` (default `600` s) | 403 |
| Owner | `sub` from the token; never from the body (already true) | — |

- The public verifier (`YOMO_MCP_AUDIENCE`) MUST NOT accept a token whose only
  audience is the unlock audience, and the internal verifier MUST NOT accept a
  token that lacks it. (Net effect: a token an MCP client holds for `/mcp` cannot
  call `/unlock`.)
- `/test-connection` requires the same token but MAY skip the MFA/freshness checks
  (it stores nothing). Keep it on the internal port regardless.

### M3. Region binding (MUST)

- New env `YOMO_MCP_REGION` (e.g. `us-east-1`), required when the internal listener
  is enabled.
- New meta table `deployment_info` (§6). At startup the server reads its single
  row and MUST refuse to start if `region` ≠ `YOMO_MCP_REGION` (log a clear error).
  This prevents pointing a region at another region's meta DB.
- `list_db_info` returns only connections whose `region` equals
  `YOMO_MCP_REGION` **or** `is_public = 1`. (With per-region meta DBs this is a
  safety net, not a routing mechanism.)

### M4. `unlock_connection` limits (MUST)

- Clamp `wait_seconds` to `[0, 60]`; default `45`. Reason: Cloudflare closes an
  origin response after ~100 s (seen as HTTP 504). Document the clamp in the tool
  description.
- The approval URL stays `${YOMO_MCP_ADMIN_WEB_URL}/?unlock=1&user_ids=…`, where
  `YOMO_MCP_ADMIN_WEB_URL` is the **same region's** admin
  (`https://mcp-admin-<region>.tidbkit.com`).

### M5. Logging (MUST)

- Never log request bodies, `k_user`, passwords or tokens on any route.
- Log unlock outcomes as: `unlock sub=<sub> creds=<n> ttl=<s> result=ok|denied|error`.

### M6. Bound approvals with end-to-end key encryption (SHOULD; phase 2)

Goal: the admin backend relays `K_user` only as ciphertext it cannot read, and an
approval is valid only for a request this server issued.

1. `unlock_connection` creates a pending request: `request_id` (128-bit random),
   an ephemeral X25519 key pair, target `user_ids`, `sub`, expiry (≤ 10 min). Kept in RAM.
2. Approval URL adds `&req=<request_id>`. New internal route
   `GET /unlock-request/{request_id}` returns `{public_key, user_ids, expires_at}`
   only to the same `sub` (token checks per M2).
3. Browser derives `K_user`, then seals it with HPKE (X25519, HKDF-SHA256,
   AES-256-GCM; `info = "yomo-mcp-unlock-v1" ‖ request_id ‖ sub`) to that public key.
4. `POST /unlock` body gains `{"request_id", "enc", "ciphertext"}`; server opens it
   with the ephemeral private key, deletes the pending request (single use), and
   zeroizes. Plain `k_user` in the body is then rejected when
   `YOMO_MCP_UNLOCK_REQUIRE_E2E=true`.

Phase 1 ships without M6 (plain `k_user` over the private internal port).

## 4. Admin backend (`admin-web/backend`)

### A1. Single regional MCP (MUST)

- `MCP_ADMIN_MCP_SERVER_URL` = the internal Service Connect URL,
  `http://tidb-mcp-internal:8081`. All proxied calls (`/unlock`, `/unlock-status`,
  `/test-connection`) go there.
- Remove multi-MCP fan-out: `_unlock_groups`, `_aggregate_unlock_status` and
  region→URL routing collapse to the single configured server. The
  `mcp_endpoints` table and its routes are **removed**: nothing reads it and the
  DDL no longer defines it.
- Proxy timeout stays 15 s.

### A2. Region (MUST)

- New env `MCP_ADMIN_REGION` (e.g. `us-east-1`), required.
- Startup check against `deployment_info.region` exactly as M3.
- Creating/updating a connection: `region` is **set by the server** to
  `MCP_ADMIN_REGION` (ignore any client-sent value). `is_public` stays user-settable.
- `GET /api/config` (new or extended) returns `{ "region": "<region>" }` for the UI.

### A3. Token handling (MUST)

- The admin SPA's access token MUST carry both the admin audience (if used) and
  `tidb-mcp-unlock` (Keycloak audience mapper, §7). The backend forwards the
  **user's token unchanged** as `Authorization: Bearer` to the internal MCP routes.
- The backend keeps its own checks (`MCP_ADMIN_REQUIRE_MFA`, `MCP_ADMIN_MFA_AMR`)
  and MUST reject unlock requests whose token is older than
  `MCP_ADMIN_UNLOCK_MAX_AUTH_AGE` (default 600 s) with a response that tells the
  SPA to re-authenticate (`prompt=login` / `max_age`), so the MCP-side check (M2)
  rarely fails.

### A4. Per-region secrets (MUST)

- Meta DB: `TIDB_HOST` = the region's meta DB **private endpoint** hostname, plus
  `TIDB_PORT`, `TIDB_USERNAME`, `TIDB_PASSWORD`, `YOMO_MCP_META_DATABASE`.
- `K_SERVER_V*` / `ACTIVE_SERVER_KEY_VERSION`: the **region's** key, the same value
  the region's MCP server uses (both seal/open the outer layer).
- `MCP_ADMIN_CHAT_API_KEY` etc. unchanged.

### A5. One container, same origin (MUST)

- Ship `admin-web` as one image (`yomo-mcp-admin`): multi-stage Dockerfile builds
  the SPA and the backend serves the static files and `/api/*` on `0.0.0.0:8000`.
  Same origin → no CORS (`MCP_ADMIN_CORS_ORIGINS` empty).
- `MCP_ADMIN_HOST=0.0.0.0` in the container.
- `GET /healthz` (no auth) for the ECS health check.
- Image MUST run as a non-root user.

## 5. Admin frontend (`admin-web/frontend`)

- F1: Show the region (from `/api/config`) in the header; remove the region
  dropdown from the connection form (region is implied by the site).
- F2: OIDC client redirect URI = current origin; nothing region-specific is
  hard-coded. `VITE_API_BASE_URL` stays empty (same origin).
- F3: On an `auth too old` response from `/api/unlock`, re-authenticate with
  `max_age=0` (or `prompt=login`) and retry once.
- F4 (with M6): implement HPKE sealing of `K_user` (e.g. `hpke-js`), fetching the
  public key via the backend proxy of `GET /unlock-request/{id}`.

## 6. Meta DB (`docs/ddl/yomo_mcp_meta.sql`)

- New table, exactly one row per database:

```sql
CREATE TABLE IF NOT EXISTS deployment_info (
    id          TINYINT      NOT NULL PRIMARY KEY DEFAULT 1 COMMENT 'Always 1: single row',
    region      VARCHAR(64)  NOT NULL                COMMENT 'AWS region this meta DB serves, e.g. us-east-1',
    created_at  TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT ck_deployment_info_single CHECK (id = 1)
) COMMENT 'Binds this meta DB to one region; servers refuse to start on mismatch';
-- Per region, once:  INSERT INTO deployment_info (id, region) VALUES (1, 'us-east-1');
```

- `connections.region`: keep; always equals the meta DB's region for private
  endpoints (set by the admin backend, A2).
- `mcp_endpoints`: removed (A1).
- Each region: its own TiDB Cloud **Starter** cluster in that region, database
  `yomo_mcp_meta`, schema from this file, `deployment_info` row inserted, a
  dedicated SQL user for the app.

### Migration

| Region | Action |
|---|---|
| ap-northeast-1 | Keep the existing meta DB (cluster `10465316962164538737`). Insert `deployment_info(region='ap-northeast-1')`. Reach it via a private endpoint from VPC `mcp-apne1`. |
| us-east-1 | New Starter cluster in us-east-1, new `K_SERVER_V1`. Users **re-save** their us-east-1 connections and passwords via `mcp-admin-us-east-1` (no row copy: the outer layer is under another region's `K_server`). Then remove us-east-1-only rows from the Tokyo meta DB. |

## 7. Keycloak (realm `mcp`)

- K1: Client scope/audience mapper adds `tidb-mcp-unlock` to the **admin SPA
  client's** access tokens only. MCP clients (dynamic registration, scope
  `tidb-mcp:*`) MUST NOT receive it.
- K2: Admin client valid redirect URIs / web origins: one entry per regional admin
  host (`https://mcp-admin-us-east-1.tidbkit.com/*`, `https://mcp-admin-ap-northeast-1.tidbkit.com/*`).
- K3: OTP required for admin logins; `amr` (and `auth_time`) present in access
  tokens (protocol mappers).
- K4: Update [keycloak-mcp-realm.md](../keycloak-mcp-realm.md) with the above.

## 8. Terraform (`deploy/terraform`)

Existing layout: `modules/mcp-network`, `modules/mcp-region`, `modules/mcp-service`,
`envs/<region>`. Changes:

### T1. `mcp-service`: optional internal port

New variables:

```hcl
internal_port             = optional(number)       # e.g. 8081; null = none
internal_discovery_suffix = optional(string, "-internal")
public                    = optional(bool, true)   # false = no tunnel route / DNS (internal-only service)
hostname_prefix           = optional(string)       # default = service key; e.g. "mcp" → mcp-<region>.tidbkit.com
```

- Task definition: second port mapping `{name = "internal", containerPort = internal_port, appProtocol = "http"}`.
- Service Connect: second `service` block, `port_name = "internal"`,
  `discovery_name = client_alias.dns_name = "<name><suffix>"` (→ `tidb-mcp-internal`).
- Security group: the internal port gets **no** ingress inside the module; output
  `security_group_id` and let the environment add rules (T2).
- Health check: when set, use `GET /healthz` on the internal port (MCP) or 8000
  (admin), via a Python one-liner (no curl in the image).

### T2. Allow admin → MCP internal port (env level)

In `envs/<region>/main.tf`, new optional field in `services`:
`internal_clients = optional(list(string), [])` on the service that owns
`internal_port`, naming the services allowed to call it. For each (server, client) pair, create

```hcl
resource "aws_vpc_security_group_ingress_rule" "internal" {
  for_each = { for p in local.internal_pairs : "${p.client}->${p.server}" => p }
  security_group_id            = module.service[each.value.server].security_group_id
  referenced_security_group_id = module.service[each.value.client].security_group_id
  from_port = each.value.port
  to_port   = each.value.port
  ip_protocol = "tcp"
}
```

(Outside the `for_each` module, so there is no dependency cycle.)

### T3. Hostnames

- Route hostname = `"${coalesce(s.hostname_prefix, name)}-${region}.${base_domain}"`;
  services with `public = false` get no route/DNS.
- Target: `tidb-mcp` with `hostname_prefix = "mcp"` → `mcp-us-east-1.tidbkit.com`;
  `mcp-admin` → `mcp-admin-us-east-1.tidbkit.com`. The ECS service names stay
  `tidb-mcp` / `mcp-admin` (renaming the key would recreate the service).
- Keep `tidb-mcp-us-east-1.tidbkit.com` as an extra route until clients move
  (optional `extra_hostnames`), then drop it.

### T4. `mcp-network`: meta DB private endpoint

New optional inputs: `meta_db_endpoint_service_name` (from the TiDB Cloud console,
per region) and `meta_db_client_security_group_ids`. Creates:

- `aws_vpc_endpoint` (Interface, `private_dns_enabled` as TiDB Cloud documents for
  Starter, subnets = private subnets),
- SG allowing TCP 4000 from the given client SGs (MCP + admin),
- output `meta_db_endpoint_dns`.

The endpoint must be accepted/registered on the TiDB Cloud side (console step);
document it in the README.

### T5. `services` entries per region (example, us-east-1)

```hcl
services = {
  tidb-mcp = {
    image           = "<registry>/yomo-mcp-server:<tag>"
    hostname_prefix = "mcp"
    stateful        = true
    internal_port    = 8081
    internal_clients = ["mcp-admin"] # services allowed to reach internal_port
    environment = {
      YOMO_MCP_REGION         = "us-east-1"
      YOMO_MCP_INTERNAL_PORT  = "8081"
      YOMO_MCP_RESOURCE_URL   = "https://mcp-us-east-1.tidbkit.com"
      YOMO_MCP_ADMIN_WEB_URL  = "https://mcp-admin-us-east-1.tidbkit.com"
      YOMO_MCP_UNLOCK_AUDIENCE = "tidb-mcp-unlock"
      TIDB_HOST               = "<meta DB private endpoint host>"
      # … existing non-secret settings
    }
    secrets = { TIDB_PASSWORD = "<use1/mcp ARN>:TIDB_PASSWORD::", K_SERVER_V1 = "<use1/mcp ARN>:K_SERVER_V1::" }
  }
  mcp-admin = {
    image            = "<registry>/yomo-mcp-admin:<tag>"
    container_port   = 8000
    stateful         = false
    environment = {
      MCP_ADMIN_REGION         = "us-east-1"
      MCP_ADMIN_MCP_SERVER_URL = "http://tidb-mcp-internal:8081"
      MCP_ADMIN_HOST           = "0.0.0.0"
      # … OIDC / MFA settings, meta DB host
    }
    secrets = { TIDB_PASSWORD = "…", K_SERVER_V1 = "…", MCP_ADMIN_CHAT_API_KEY = "…" }
  }
}
```

`internal_clients` is declared on the **server** side: it lists which services may call its `internal_port`.

### T6. Remove the public firewall dependency

Once the private endpoint works, remove the NAT IP firewall rule from the meta DB
(TiDB Cloud console) and keep only the private endpoint.

## 9. Acceptance criteria (per region)

1. `curl https://mcp-<region>.tidbkit.com/unlock` → `404`; same for
   `/unlock-status`, `/test-connection`. `POST /mcp` without a token → `401`.
2. From inside the VPC (ECS Exec into the admin task):
   - `/unlock` with a `/mcp`-audience token → `401`;
   - with an unlock-audience token lacking `otp` in `amr` → `403`;
   - with `auth_time` older than the max age → `403`;
   - with a valid token → `200`, and `list_db_info` then works for that `sub` only.
3. The MCP task's SG allows the internal port only from the admin SG (check SG rules).
4. Starting the MCP server or admin backend against a meta DB whose
   `deployment_info.region` differs → process exits with a clear error.
5. `unlock_connection(wait_seconds=600)` returns within ~60 s (clamped), never a 504.
6. End to end: Claude Code → `mcp-<region>` → tool hits a locked credential →
   approval link opens `mcp-admin-<region>` → OTP login → passphrase → the next
   tool call succeeds without restarting anything.
7. Meta DB traffic goes through the private endpoint (the meta DB has no public
   firewall rule for the NAT IP, and tools still work).
8. No `k_user`, password or token appears in CloudWatch logs (grep the log groups).

## 10. Out of scope

- Multi-task MCP servers (shared unlock state across tasks).
- Moving Keycloak to ECS.
- A global admin UI that spans regions.
- Service Connect TLS with AWS Private CA (deferred; revisit if M6 is not done).

## 11. Suggested order of work

1. MCP server M1–M5 + DDL §6 + admin backend A1–A5 + frontend F1–F3 (one PR per component).
2. Keycloak K1–K4.
3. Terraform T1–T5, deploy us-east-1 with a new meta DB; run §9.
4. Tokyo: apply the same `envs/ap-northeast-1`, private endpoint to the existing meta DB; run §9.
5. Phase 2: M6 + F4, then set `YOMO_MCP_UNLOCK_REQUIRE_E2E=true`.
