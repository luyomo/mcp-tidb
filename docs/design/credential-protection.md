# MCP Database Credential Protection — Design

Status: **draft**. Target model: **Split-Key Envelope Encryption**
(`Argon2id` + `HKDF-SHA256` + `AES-256-GCM`).
Current model: a single static AES-256-GCM key shared by the MCP server and the
admin API.

This document describes (a) what the repository does today, (b) the gaps against
the target model, (c) the target design, and (d) how to migrate without breaking
stored credentials.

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

## 2. Current State (as-is)

### 2.1 Components

| Component | Location | Role |
| :--- | :--- | :--- |
| MCP server | `pytidb/ext/mcp/server.py` | SSE + stdio transport; OAuth 2.0 resource server (RFC 9728) |
| MCP auth | `pytidb/ext/mcp/auth.py` | Keycloak token verification + per-tool permissions |
| Meta store | `pytidb/ext/mcp/store.py` | Reads/writes the meta tables; seals/opens credentials |
| Admin API | `admin-web/backend` (FastAPI) | Writes meta rows scoped to the caller's `sub` |
| Admin SPA | `admin-web/frontend` (React, OIDC+PKCE) | Connection registration UI |
| Admin CLI | `pytidb/ext/mcp/admin.py` | `yomo-mcp-admin` stop-gap |
| IdP | Keycloak realm `mcp` (`auth.tidbkit.com`) | Issues access tokens; OTP/2FA configured here |
| Meta DB | `yomo_mcp_meta` (`docs/ddl/yomo_mcp_meta.sql`) | `connections`, `connection_users` |

### 2.2 Credential storage

- `connection_users.masked_credentials` is `VARBINARY(1024)` holding
  `base64( nonce(12) ‖ AES-256-GCM ct+tag )` — see `CredentialCipher` in
  `pytidb/ext/mcp/store.py`.
- The key is `YOMO_MCP_CREDENTIAL_KEY`: a base64-encoded 32-byte value read from
  the environment and shared by **both** the MCP server and the admin API.
- There is **no AAD**, **no per-record salt**, and **no key/version marker**.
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

| Gap | Risk | Decision |
| :--- | :--- | :--- |
| One static key shared by server and admin | a single leak decrypts every row | Split-key envelope (§5) |
| No version marker on rows or blobs | rotation is impossible | `cred_key_version` column + blob version byte |
| No AAD | ciphertext is not bound to its row/version | AAD = `sub ‖ cred_id ‖ server_key_version` |
| Password kept as `str`, no TTL | long residency, no zeroization | `bytearray` buffers + TTL eviction (§7.3) |
| `K_user` unavailable on the MCP tool path | target model cannot run as written | Token-verified `POST /unlock` + RAM-only owner-scoped DEK cache (§7.2) |

---

## 4. Target Architecture

```text
[Admin SPA (OIDC + Keycloak OTP)] --TLS 1.3--> [Admin API]  --write v2 envelope--> [meta DB]
[LLM / MCP client]                 --OIDC----> [MCP server] --read  v2 envelope--> [meta DB]

K_server source:
  today   : environment variable (injected via .env / compose / K8s Secret)
  on EKS  : AWS Secrets Manager + IRSA / Pod Identity (optional hardening)
```

Environment variables:

| Variable | Purpose |
| :--- | :--- |
| `YOMO_MCP_CREDENTIAL_KEY` | Legacy single key; read-only after migration |
| `K_SERVER_V1`, `K_SERVER_V2`, ... | Versioned server keys |
| `ACTIVE_SERVER_KEY_VERSION` | Version used for new writes |
| `YOMO_MCP_META_DATABASE` | Meta schema name |

---

## 5. Cryptography (normative)

| Step | Definition |
| :--- | :--- |
| `K_user` | `Argon2id(passphrase, argon2_salt)` — m=64 MiB, t=3, p=1, salt=16 B, out=32 B (browser/WASM) |
| `DEK` | `HKDF-SHA256(ikm = K_user ‖ K_SERVER_V{n}, salt = hkdf_salt(16 B), info = "db-cred-dek-v1" ‖ server_key_version)` |
| Seal | `AES-256-GCM(DEK, nonce, plaintext, aad)`; nonce = 12 B random per record; tag = 16 B |
| AAD | `sub ‖ cred_id ‖ server_key_version` |
| Blob | `version_byte ‖ nonce(12) ‖ ct+tag` (v2). Legacy blobs (no version byte) are read-only. |

Notes:

- `HKDF` is used as an **extract-then-expand secret combiner**
  (NIST SP 800-56Cr2): `DEK` requires **both** `K_user` and `K_server`. Knowing
  either key alone is insufficient.
- `hkdf_salt`, `aes_nonce`, and the `info` label are distinct per record, giving
  domain separation and freshness.
- `K_user` is sent to the backend only over TLS 1.3 and must be zeroized
  immediately after `DEK` derivation.

---

## 6. Data Model (delta DDL)

Apply on `connection_users` in `yomo_mcp_meta`:

```sql
ALTER TABLE connection_users
    ADD COLUMN cred_key_version INT       NOT NULL DEFAULT 1,
    ADD COLUMN hkdf_salt        BINARY(16) NOT NULL,
    ADD COLUMN aes_nonce        BINARY(12) NOT NULL,
    ADD COLUMN ciphertext       VARBINARY(1024) NOT NULL;
-- masked_credentials is retained for legacy reads, then dropped in phase 3.
```

`argon2_salt` is **per `sub`**, not per credential, and `sub` currently lives on
`connections`, so store it in a small table:

```sql
CREATE TABLE IF NOT EXISTS user_keys (
    sub         VARCHAR(255) NOT NULL,
    argon2_salt BINARY(16)   NOT NULL,
    created_at  TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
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
3. Client sends `(K_user, hkdf_salt, db_password)` over TLS 1.3.
4. Backend derives `DEK = HKDF-SHA256(K_user ‖ K_SERVER_ACTIVE, hkdf_salt, "db-cred-dek-v1" ‖ version)`.
5. Backend seals `db_password` with AES-256-GCM, persists the row bound to `sub`
   with `cred_key_version`, then zeroizes `K_user`, `DEK`, and plaintext buffers.

### 7.2 Unlock / Reconnect (MCP server)

1. A user `POST`s their `K_user` to `/unlock` on the MCP server with an OIDC
   bearer token; the server takes `sub` from the **verified** token, never from
   the request body, so a caller can only unlock their own credentials.
2. For every credential `sub` owns the server derives its `DEK` from
   `K_user` + `K_server`, then immediately re-wraps that `DEK` under a **fresh
   random key generated for this unlock** (never `K_server`) and keeps the
   `{kek, wrapped DEKs}` pair **only in its own RAM**, keyed by `sub`.
3. On a tool call the server unwraps the `DEK` it needs (and zeroizes the copy
   right after use), decrypts the credential, and opens or reuses the DB
   connection pool — no passphrase prompt for the life of the unlock.
4. The unlock is owner-scoped and lapses after the idle TTL; it never touches the
   meta database.

### 7.3 Memory Lifecycle

- Unlock sessions live **only in the MCP server's RAM**, keyed by `sub` (owner),
  with a bounded **idle TTL** (15–30 min) that refreshes each time a DEK is used.
- Each session holds a per-unlock random wrapping key (`kek`) plus the wrapped
  DEKs. A `DEK` exists as plaintext only for the instant it is needed and is
  zeroized immediately after.
- On TTL expiry, explicit lock, or process exit: drop the session and zero the
  `kek` and every wrapped-DEK buffer. No DEK is ever persisted.
- Never log DSNs, passwords, key material, or ciphertext.

---

## 8. Rotation & Recovery

### 8.1 Rotating `K_server` (periodic, or on incident)

1. Add the new version in the secret store and expose `K_SERVER_V1`,
   `K_SERVER_V2`, and `ACTIVE_SERVER_KEY_VERSION=2`.
2. New/updated credentials are written with `K_SERVER_V2` (`cred_key_version = 2`).
3. Existing rows decrypt using `K_SERVER_V{row.cred_key_version}`.
4. Re-encrypt (`v1` → `v2`) lazily during unlock/use with a **fresh `hkdf_salt`
   and `aes_nonce`**, then retire `K_SERVER_V1` once no rows reference it.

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
- **Known failure mode:** regenerating `YOMO_MCP_CREDENTIAL_KEY` today makes all
  stored rows undecryptable; the version column (§6) is what removes this.

---

## 10. Migration & Rollout

| Phase | Action |
| :--- | :--- |
| P0 | Add columns + key-version plumbing; implement **dual-read** (legacy blob vs v2 envelope). |
| P1 | Write v2 for all new/updated credentials. |
| P2 | Lazily re-wrap legacy rows on access (fresh `hkdf_salt` + `aes_nonce`). |
| P3 | Drop `masked_credentials` / retire `YOMO_MCP_CREDENTIAL_KEY` once no rows reference it. |

Rollback: keep the legacy key available and the dual-read path until P3.

---

## 11. Open Questions

- **Q1 (resolved) — How does the MCP server obtain `K_user`/`DEK` at tool-call
  time?** Decision: the MCP server hosts a token-verified `POST /unlock` and
  keeps a **RAM-only, owner-scoped** DEK cache. A user delivers `K_user` once;
  the server derives each `DEK`, immediately re-wraps it under a **fresh random
  per-unlock key** (never `K_server`), and holds the result only in process
  memory with an idle TTL (`§7.2`/`§7.3`). Nothing is persisted, so a DB-only
  breach — even with `K_server` — yields nothing. A host operator can still read
  a running process's memory; the window is bounded and owner-scoped.
- **Q2 — TOTP enforcement:** confirm 2FA is enforced via Keycloak OTP step-up
  (`acr`/`amr` claims) rather than an app-implemented Google Authenticator
  (recommended; matches the current IdP).
- **Q3 — Deployment target:** is EKS + AWS Secrets Manager an actual target, or
  should Docker/compose + `.env` remain the primary path with EKS as future work?
