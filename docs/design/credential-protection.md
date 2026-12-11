# MCP Database Credential Protection — Design

Status: **draft** — the two-layer **encryption core** (§5) is implemented; the
memory-lifetime hardening of the decrypted password (§2.4 / §7.3) and the
AWS Secrets Manager path (§9) are still open.

Model: **Two-layer envelope encryption** — `Argon2id` + `HKDF-SHA256` +
`AES-256-GCM`, with an **inner** layer bound to `K_user` and an **outer** layer
bound to the versioned `K_server`. This is the **only** scheme; the earlier
single static AES-256-GCM key has been removed (the project is pre-production, so
no data backfill was needed).

This document describes (a) the current design, (b) the gaps that remain, and
(c) the cryptography.

---

## 1. Scope & Goals

**Goal**

- No single component or secret can decrypt a stored DB credential alone.
- Bound the residency of plaintext secrets and key material in memory.
- Support `K_server` rotation and a cold recovery path.

**Non-goals**

- Replacing transport security. Rely on **TLS 1.3**; do not invent app-layer
  crypto beyond the primitives specified here.
- No custom cryptographic primitives — use vetted libraries
  (`cryptography`/`Argon2`/`HKDF`).
- Never log secrets, passphrases, DSNs, or ciphertext.

---

## 2. Current Design

### 2.1 Components

| Component | Location | Role |
| :--- | :--- | :--- |
| MCP server | `pytidb/ext/mcp/server.py` | Streamable HTTP + stdio transport; OAuth 2.0 resource server (RFC 9728) |
| MCP auth | `pytidb/ext/mcp/auth.py` | Keycloak token verification + per-tool permissions |
| Meta store | `pytidb/ext/mcp/store.py` | Reads/writes the meta tables; seals/opens credentials |
| Admin API | `admin-web/backend` (FastAPI) | Writes meta rows scoped to the caller's `sub` |
| Admin SPA | `admin-web/frontend` (React, OIDC+PKCE) | Connection registration UI |
| Admin CLI | `pytidb/ext/mcp/admin.py` | `yomo-mcp-admin` stop-gap |
| IdP | Keycloak realm `mcp` (`auth.tidbkit.com`) | Issues access tokens; OTP/2FA configured here |
| Meta DB | `yomo_mcp_meta` (`docs/ddl/yomo_mcp_meta.sql`) | `connections`, `connection_users` |

### 2.2 Credential storage

- A credential is stored as a **two-layer** envelope in `connection_users`
  (`cred_key_version`, `hkdf_salt`, `aes_nonce`, `ciphertext`) — see §5 for the
  exact construction and §6 for the columns.
- `K_server` is a versioned 32-byte key read from the environment (`K_SERVER_V*`,
  active selected by `ACTIVE_SERVER_KEY_VERSION`) and held by **both** the MCP
  server and the admin API.
- `K_user` is derived from the user's master passphrase (`Argon2id`, per-`sub`
  `argon2_salt`) and is **never stored**.
- `sub` (owner) lives on `connections`; the credential row has no `sub` of its own.

### 2.3 Authorization

- Every row is scoped to the caller's OIDC `sub` (ownership check in
  `admin-web/backend/app/service.py` and `list_db_info` in the MCP server).
- A tool is allowed when the caller holds at least one permission, where
  permissions = **union of OAuth scopes and Keycloak roles**
  (`realm_access` / `resource_access`). The defaults are
  `tidb-mcp:read`, `tidb-mcp:write`, `tidb-mcp:admin`.
- TOTP/2FA is **not** implemented in the app; it is provided by Keycloak.

### 2.4 Runtime

- `ConnectionRegistry` (`pytidb/ext/mcp/server.py`) caches one connector per
  `user_id` for the lifetime of the process — no TTL, no eviction.
- The decrypted password is held as a Python `str` in `TargetConnection.password`
  (immutable → cannot be zeroized).

### 2.5 Deployment

- Docker image built from the repo `Dockerfile` (`make docker_build VERSION=...`),
  run via `docker-compose.yml` with `.env` injection; reachable through a
  cloudflared tunnel. Secrets are environment variables today.

---

## 3. Gaps → Decisions

| Gap | Risk | Decision | Status |
| :--- | :--- | :--- | :--- |
| One static key shared by server and admin | a single leak decrypts every row | Two-layer envelope (§5) | ✔ Done |
| No version marker on rows or blobs | rotation is impossible | `cred_key_version` column | ✔ Done |
| No AAD | ciphertext is not bound to its row/version | per-layer AAD = `sub ‖ cred_id ‖ …` (§5) | ✔ Done |
| Password kept as `str`, no TTL | long residency, no zeroization | `bytearray` buffers + absolute-TTL eviction (§7.3) | ⚠️ **Partial** — the unlock cache has an absolute TTL + zeroization, but `TargetConnection.password` is still a Python `str` (§2.4) |
| `K_user` unavailable on the MCP tool path | target model cannot run as written | Token-verified `POST /unlock` + RAM-only owner-scoped key cache (§7.2) | ✔ Done |

---

## 4. Architecture

```text
[Admin SPA (OIDC + Keycloak OTP)] --TLS 1.3--> [Admin API]  --write two-layer envelope--> [meta DB]
[LLM / MCP client]                 --OIDC----> [MCP server] --read  two-layer envelope--> [meta DB]

K_server source:
  today   : environment variable (injected via .env / compose / K8s Secret)
  on EKS  : AWS Secrets Manager + IRSA / Pod Identity (optional hardening)
```

Environment variables:

| Variable | Purpose |
| :--- | :--- |
| `K_SERVER_V1`, `K_SERVER_V2`, ... | Versioned server keys |
| `ACTIVE_SERVER_KEY_VERSION` | Version used for new writes |
| `YOMO_MCP_META_DATABASE` | Meta schema name |

---

## 5. Cryptography (normative)

**Two-layer envelope (current).** The inner layer is bound to the user, the
outer layer to the server key, so the two rotate independently.

| Step | Definition |
| :--- | :--- |
| `K_user` | `Argon2id(passphrase, argon2_salt)` — m=64 MiB, t=3, p=1, salt=16 B, out=32 B (browser/WASM) |
| `K_inner` | `HKDF-SHA256(ikm = K_user, salt = hkdf_salt(16 B), info = "db-cred-inner-v1")` — **no** `key_version`, so it survives `K_server` rotation |
| Inner seal | `C_inner = AES-256-GCM(K_inner, nonce_inner(12 B), plaintext, inner_aad)`; tag = 16 B |
| Outer seal | `C_outer = AES-256-GCM(K_server, nonce_outer(12 B), nonce_inner ‖ C_inner, outer_aad)` |
| Inner AAD | `sub ‖ cred_id ‖ db_type ‖ endpoint ‖ port ‖ db_name ‖ user_name` (no `server_key_version`) |
| Outer AAD | `sub ‖ cred_id ‖ server_key_version ‖ db_type ‖ endpoint ‖ port ‖ db_name ‖ user_name` |
| Stored columns | `cred_key_version`(K_server) ‖ `hkdf_salt`(inner salt) ‖ `aes_nonce`(outer nonce) ‖ `ciphertext`(`C_outer`) |

Notes:

- The **inner** layer requires `K_user`; the **outer** layer requires `K_server`.
  Recovering the password needs **both**; knowing either key alone is insufficient.
- Because `K_inner` and `inner_aad` carry no `key_version`, `K_server` can be
  rotated (`V1` → `V2`) by re-wrapping `C_inner` alone — no passphrase needed
  (`yomo-mcp-admin rewrap`).
- `hkdf_salt`, the two nonces, and the `info` label are distinct per record,
  giving domain separation and freshness.
- `K_user` is sent to the backend only over TLS 1.3 and must be zeroized
  immediately after `K_inner` derivation.

---

## 6. Data Model

There are no migration files: the two-layer envelope columns and the `user_keys`
table are part of the single base schema
(`docs/ddl/yomo_mcp_meta.sql`). The relevant parts of `connection_users`:

```sql
CREATE TABLE IF NOT EXISTS connection_users (
    id               BIGINT       NOT NULL AUTO_INCREMENT,
    pt_id            BIGINT       NOT NULL,          -- -> connections.id
    user_name        VARCHAR(255) NOT NULL,
    description      VARCHAR(255)     NULL,
    cred_key_version INT              NULL,          -- K_server version
    hkdf_salt        BINARY(16)       NULL,          -- inner HKDF salt
    aes_nonce        BINARY(12)       NULL,          -- OUTER AES-GCM nonce
    ciphertext       VARBINARY(1024)  NULL,          -- C_outer
    PRIMARY KEY (id)
);
```

The column mapping is `cred_key_version` = `K_server` version, `hkdf_salt` =
inner salt, `aes_nonce` = **outer** nonce, `ciphertext` = `C_outer` (§5).

`argon2_salt` is **per `sub`**, not per credential, and `sub` currently lives on
`connections`, so it is stored once in a small table (also created by the base
schema):

```sql
CREATE TABLE IF NOT EXISTS user_keys (
    sub          VARCHAR(255)   NOT NULL,
    argon2_salt  BINARY(16)     NOT NULL,
    k_user_check VARBINARY(256)     NULL,   -- sealed passphrase marker (§5)
    created_at   TIMESTAMP      NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (sub)
);
```

Mapping to the original design table: `cred_id` → `connection_users.id`;
`sub` → resolved via `connections.sub`; `server_key_version` →
`connection_users.cred_key_version`.

---

## 7. Core Flows

### 7.1 Enrollment / Save (admin API)

1. User authenticates in the SPA (OIDC + Keycloak OTP), establishing `sub`.
2. Client fetches or generates the per-`sub` `argon2_salt` and derives
   `K_user = Argon2id(passphrase, argon2_salt)`.
3. Client sends `(K_user, db_password)` over TLS 1.3.
4. Backend derives `K_inner = HKDF-SHA256(K_user, hkdf_salt, "db-cred-inner-v1")`,
   seals the password as `C_inner`, then wraps `nonce_inner ‖ C_inner` as
   `C_outer` under the active `K_server` (§5).
5. Backend persists the row bound to `sub` (`cred_key_version`, the envelope
   columns), then zeroizes `K_user`, `K_inner`, and plaintext buffers.

### 7.2 Unlock / Reconnect (MCP server)

1. A user `POST`s their `K_user` to `/unlock` on the MCP server with an OIDC
   bearer token; the server takes `sub` from the **verified** token, never from
   the request body, so a caller can only unlock their own credentials.
2. The request carries an optional **`ttl_seconds`**. The SPA offers **5 minutes /
   1 hour / 1 day / forever** (default) and passes seconds (`0` = forever).
   For every credential `sub` owns the server derives its **inner key** from
   `K_user` (with the row's `hkdf_salt`); the outer layer is applied from
   `K_server` only at read time, so a later `K_server` rotation does not
   invalidate a live unlock. Each key is immediately re-wrapped under a **fresh
   random key generated for this unlock** (never `K_server`) and the
   `{kek, wrapped keys}` pair is kept **only in its own RAM**, keyed by `sub`.
3. On a tool call the server unwraps the key it needs (and zeroizes the copy
   right after use), peels the outer layer with `K_server`, decrypts the
   credential, and opens or reuses the DB connection pool — no passphrase prompt
   for the life of the unlock.
4. The unlock is owner-scoped and lapses after its TTL; it never touches the
   meta database.

### 7.3 Memory Lifecycle

- Unlock sessions live **only in the MCP server's RAM**, keyed by `sub` (owner).
  The TTL is **absolute**: the deadline is fixed at unlock time (5 min / 1 hour /
  1 day / forever) and is **not refreshed by reads**, so a session auto-locks once
  its window elapses. `forever` stays unlocked until a manual lock or process
  exit.
- A background sweeper thread in the MCP server calls `evict_expired()` roughly
  every 30 s, and the read path also lazily drops an expired session, so an
  expired unlock is zeroized promptly rather than only when next touched.
- Each session holds a per-unlock random wrapping key (`kek`) plus the wrapped
  user-gated inner keys. A key exists as plaintext only for the instant it is
  needed and is zeroized immediately after.
- On TTL expiry, explicit lock, or process exit: drop the session and zero the
  `kek` and every wrapped-key buffer. No key is ever persisted.
- Never log DSNs, passwords, key material, or ciphertext.

---

## 8. Rotation & Recovery

### 8.1 Rotating `K_server` (periodic, or on incident)

1. Add the new version in the secret store and expose `K_SERVER_V1`,
   `K_SERVER_V2`, and `ACTIVE_SERVER_KEY_VERSION=2`.
2. New/updated credentials are written with `K_SERVER_V2` (`cred_key_version = 2`).
3. Existing rows decrypt using `K_SERVER_V{row.cred_key_version}`.
4. Re-wrap (`v1` → `v2`) with `yomo-mcp-admin rewrap --to-version 2`: only the
   **outer** layer is rewritten, so `C_inner` (and its salt) is carried over
   untouched and **no passphrase is needed**. Retire `K_SERVER_V1` once no rows
   reference it.

### 8.2 Database passwords

Prefer **event-driven** rotation (access/role changes, suspected exposure,
environment changes) over rigid calendar rotation, unless compliance requires
otherwise.

### 8.3 Cold recovery (SSS) — correction

`K_user` is *derived* from the passphrase via Argon2id, so it **cannot be
"reconstructed" after passphrase loss** — there is nothing to split unless it is
escrowed. The recovery mechanism must be defined explicitly:

- At enrollment, split a **recovery key that wraps `K_user`** (or the
  passphrase-equivalent secret) into offline Shamir shares (e.g. 2-of-3 held by
  designated custodians).
- Reconstruct to re-wrap under a new passphrase when a user loses access.
- **Trade-off:** this is passphrase-equivalent escrow and weakens the "server
  never holds the passphrase" property. Shares must be held offline / in an HSM.

---

## 9. Operational Controls

- **Secrets:** environment variables today; use AWS Secrets Manager with read
  access granted to the EKS workload `ServiceAccount` via IRSA / Pod Identity
  only when the deployment moves to EKS.
- **Transport:** enforce TLS 1.3 at the tunnel/ingress.
- **Authorization:** per-tool role checks (`tidb-mcp:read|write|admin`) plus
  `sub` ownership verification on every credential access.
- **Zeroization:** wipe `bytearray`/`[]byte` secret buffers after use.
- **Logging:** disable dumping environment variables in logs and crash reports.
- **Known failure mode:** rotating or losing a `K_server` version makes rows
  sealed under it undecryptable, so keep retired versions available until the
  `rewrap` migration completes; the versioned `K_server` (§6) is what makes
  rotation possible without the passphrase.

---

## 10. Rollout

The project is pre-production with no data to preserve, so there is **no
migration path**: the two-layer envelope and the `user_keys` table are simply part
of the base schema (`docs/ddl/yomo_mcp_meta.sql`). Deploy the schema, register
credentials afresh, and the earlier single-layer scheme (and its key
`YOMO_MCP_CREDENTIAL_KEY`) no longer exists in the code.

---

## 11. Open Questions

- **Q1 (resolved) — How does the MCP server obtain `K_user` at tool-call
  time?** Decision: the MCP server hosts a token-verified `POST /unlock` and
  keeps a **RAM-only, owner-scoped** cache of user-gated inner keys. A user
  delivers `K_user` once; the server derives each **inner key**, immediately
  re-wraps it under a **fresh random per-unlock key** (never `K_server`), and
  holds the result only in process memory with an **absolute TTL**
  (`§7.2`/`§7.3`). Nothing is persisted, so a DB-only breach — even with
  `K_server` — yields nothing. A host operator can still read a running process's
  memory; the window is bounded and owner-scoped.
- **Q2 — TOTP enforcement:** confirm 2FA is enforced via Keycloak OTP step-up
  (`acr`/`amr` claims) rather than an app-implemented Google Authenticator
  (recommended; matches the current IdP).
- **Q3 — Deployment target:** is EKS + AWS Secrets Manager an actual target, or
  should Docker/compose + `.env` remain the primary path with EKS as future work?
