# yomo MCP server

A remote [MCP](https://modelcontextprotocol.io) server that lets an AI agent (Trae, Claude Code, Cursor, VS Code, …) query and manage your TiDB databases.

- **Endpoint:** `https://mcp.tidbkit.com/sse`
- **Login:** your own account on `https://auth.tidbkit.com` (realm `mcp`), with 2FA
- **Credentials:** registered at `https://mcp-admin.tidbkit.com` and encrypted — see [§4](#4-how-your-credentials-are-stored-safely)

Pick a path:

| Client | Method | Section |
| --- | --- | --- |
| Trae (local desktop), Claude Code, Cursor, VS Code | OAuth **PKCE** in the browser | [§1](#1-connect-with-pkce-browser-login) |
| Trae on a remote / headless host | **device-code script** + stdio bridge | [§2](#2-connect-from-a-remote-host-script) |

---

## 1. Connect with PKCE (browser login)

### 1.1 Save your TiDB credential (web)

1. Open **https://mcp-admin.tidbkit.com** and sign in — **MFA (OTP) is required**.
2. **Add connection**: host, port, database, username, password — it is tested before saving.
3. Set your **master passphrase**. It protects the stored credential and **cannot be recovered** if you forget it.

### 1.2 Configure the MCP server

Add a **remote / SSE** MCP server to your client:

```
https://mcp.tidbkit.com/sse
```

| Client | How |
| --- | --- |
| Trae | Settings → MCP → Add → transport **SSE** |
| Claude Code (VS Code) | [§3](#3-claude-code-in-vs-code) |
| Cursor / VS Code | add an SSE MCP server |

### 1.3 Use the MCP server

The client opens the Keycloak login in a browser; after you approve, the tools appear:

`use_connection` · `list_db_info` · `list_db_users` · `show_databases` · `switch_database` · `show_tables` · `db_query` · `db_execute` · `db_create_user` · `db_remove_user`

Then just ask, e.g. *“list my databases”* or *“run `SELECT count(*) FROM orders`”*.

---

## 2. Connect from a remote host (script)

Use this when Trae runs over SSH / in a container and cannot reach a browser callback.

### 2.1 Save your TiDB credential (web)

Same as [§1.1](#11-save-your-tidb-credential-web).

### 2.2 Download the scripts

```bash
mkdir -p ~/.yomo-mcp/bin && cd ~/.yomo-mcp/bin
curl -fsSLO https://raw.githubusercontent.com/luyomo/mcp-tidb/main/scripts/sse_bridge.py
curl -fsSLO https://raw.githubusercontent.com/luyomo/mcp-tidb/main/scripts/device_code_login.py
```

Keep both files in the same directory. `uv` provisions their dependencies automatically ([install uv](https://docs.astral.sh/uv/)).

### 2.3 Configure the MCP server

Add a **stdio** MCP server to Trae:

```json
{
  "mcpServers": {
    "tidb": {
      "command": "uv",
      "args": ["run", "/home/<you>/.yomo-mcp/bin/sse_bridge.py"]
    }
  }
}
```

### 2.4 Get the device-code login

```bash
uv run ~/.yomo-mcp/bin/device_code_login.py --output ~/.yomo-mcp/tokens.json
```

Open the printed URL on any device (a phone works) and approve.

### 2.5 Start the MCP service

Enable the server in Trae. The bridge refreshes the token on its own; if the refresh token expires, the approval URL is written to `~/.yomo-mcp/login-url.txt`:

```bash
cat ~/.yomo-mcp/login-url.txt
```

---

## 3. Claude Code in VS Code

1. Install the **Claude Code** extension in VS Code (and the `claude` CLI).
2. Add the server and log in from the VS Code terminal:

```bash
claude mcp add --transport sse tidb https://mcp.tidbkit.com/sse
claude mcp login tidb
claude mcp list
```

Claude Code runs the OAuth (PKCE) flow itself — no bridge needed. Cursor and the VS Code Copilot agent work the same way: add `https://mcp.tidbkit.com/sse` as an SSE server.

---

## 4. How your credentials are stored safely

Your database password is **never stored in plaintext at rest**. Credentials are protected with **two-layer encryption** (`Argon2id` → `HKDF-SHA256` + `AES-256-GCM` for the inner user-bound layer, plus a versioned `AES-256-GCM` outer layer under `K_server` for passphrase-free server-key rotation), **Keycloak** authorization (`Client Scopes ∩ User Roles` + MFA), and **transient in-memory session delivery** to the MCP service you select.

```mermaid
flowchart TB
    subgraph Z1["Zone 1: Admin Page (Browser) — passphrase never leaves"]
        P["Master passphrase"]
        SVC["Select MCP service<br/>(TiDB / TiDB Lake / Starter)"]
        ARG["Argon2id<br/>64 MiB · t=3 · p=1"]
        P --> ARG
        ARG --> KU["K_user (32 B)"]
    end

    SALT["argon2_salt (16 B)<br/>from meta DB · GET /api/argon2-salt"] --> ARG

    subgraph Z2["Zone 2: Central Credential & Auth Hub (EKS)"]
        SM["AWS Secrets Manager<br/>(via IRSA / Pod Identity)<br/>K_server (V1, V2, …)"]
        INNER["Inner Layer (User-Bound)<br/>HKDF-SHA256 → DEK → AES-256-GCM<br/>C_inner + inner AAD"]
        OUTER["Outer Layer (Server-Key)<br/>AES-256-GCM under K_server<br/>C_outer + outer AAD + key_version"]
        KU -->|"Sent over TLS on save/unlock<br/>kept in RAM only · never persisted"| INNER
        INNER --> OUTER
        SM -->|"Fetched on-demand · zeroized after use<br/>supports V1 → V2 batch re-wrap"| OUTER
    end

    OUTER --> DB[("Zone 4: Meta Database<br/>argon2_salt · C_outer · key_version<br/>connection metadata only")]

    subgraph Z3["Zone 3: Selected MCP Service (EKS)"]
        MEM["Transient RAM Only<br/>scoped to (sub, mcp_service_id, session_id, epoch)<br/>wiped on LOCK / idle timeout (30m) / restart"]
    end

    Z1 -->|"UNLOCK / LOCK + mcp_service_id + Keycloak token"| Z2
    Z2 -->|"Internal mTLS: scoped session payload<br/>(target + decrypted password in RAM)"| MEM
    MEM -->|"TLS DB connection"| Z5[("Zone 5: Target Databases")]
```

The sealed blob in the meta database is the only credential material persisted at rest—the database password, the master passphrase, and K_user are never written to disk or logs (only the non-secret argon2_salt, non-secret connection metadata, and the sealed blob are stored).

The sealed blob in the meta database is the only credential material persisted at rest—the database password, the master passphrase, and `K_user` are never written to disk or logs (only the non-secret `argon2_salt`, non-secret connection metadata, and the sealed blob are stored).

* **Two-layer encryption with separate rotation paths.**
  * **Inner layer (user-bound):** In your browser, `K_user` is derived from your master passphrase and `argon2_salt` (16 B) using **Argon2id** (`64 MiB`, `t=3`, `p=1`). Your passphrase never leaves the browser. On save or unlock, `K_user` is used with **HKDF-SHA256** and **AES-256-GCM** to produce the user-bound inner ciphertext (`C_inner`), binding your identity (`sub`), `cred_id`, and connection target in `AAD`.
  * **Outer layer (server-key rotation):** Zone 2 wraps `C_inner` (plus `AAD` and `server_key_version`) in an outer **AES-256-GCM** layer using `K_server` (`K_SERVER_V1`, `V2`, …) fetched on-demand from **AWS Secrets Manager** via **IRSA** or **EKS Pod Identity** (not retained long-term in memory). Because the outer layer is separate, Zone 2 can rotate `K_server` (`V1` → `V2`) by re-wrapping `C_outer` in batches with fresh nonces **without** needing every user's passphrase—while an attacker without `K_user` still cannot decrypt the inner layer.
* **Context-bound integrity (`AAD`).** Authenticated additional data binds the encrypted record to `sub`, `cred_id`, `key_version`, and the target connection details (`db_type`, `endpoint`, `port`, `db_name`, `user_name`). Moving or tampering with a record causes decryption to fail rather than silently redirecting traffic.
* **Verified without being stored.** Your passphrase is validated against a verification marker sealed under the inner key derivation path, so it is checked without ever being saved.
* **Target MCP service selection & scoped session push.** In Zone 1, you choose which MCP service to unlock or lock (such as **TiDB**, **TiDB Lake**, or **Starter**). Zone 2 validates your Keycloak token and unlocks only the credentials mapped to that `mcp_service_id`, pushing a short-lived session payload (`sub`, `session_id`, `mcp_service_id`, `epoch`, `expires_at`, and the target connection fields + decrypted `password`) over **internal mTLS** to that specific Zone 3 MCP service.
* **Strict transient memory in Zone 3.** Zone 3 holds active session credentials strictly in **RAM** (never on disk, swap, or logs), never receives `K_server`, `K_user`, or your passphrase, and immediately zeroizes and evicts them on `LOCK`, idle timeout (`30 min` default), lease expiration, or pod restart. Nothing is written back to the meta database on unlock or lock.
* **MFA + Keycloak `Client Scopes ∩ User Roles`.** Keycloak enforces MFA at login, and Zone 2 / Zone 3 verify token signature, expiration, audience, **MFA** status, **User Roles** (what you are permitted to do), and **Client Scopes** (the ceiling allowed for that client application)—for example `creds:read`, `creds:write`, `creds:unlock`, and `mcp:read` / `mcp:write`.

A forgotten master passphrase cannot be recovered—re-register the credential to reset it.

<!--
TODO (not yet implemented) — Deployment hardening with EKS + IRSA + KMS.

Plan for holding the wrapping key outside the app. Supersedes the RAM-only,
per-unlock KEK described in §4 above.

- Host the MCP server on EKS with no workstation access: no SSH/SSM to nodes and
  no `kubectl exec/attach` for normal users (break-glass only, audited); block
  privileged / hostPID / hostNetwork via admission policy.
- Grant the pod AWS permissions with IRSA (or EKS Pod Identity) — no static
  credentials. Pin the trust to the exact namespace:serviceaccount (`sub`) and
  `aud=sts.amazonaws.com`; scope the role to one KMS key and only
  Encrypt/Decrypt (never CreateGrant / ReEncrypt* / ScheduleKeyDeletion).
- Use a non-exportable KMS key as the KEK: store `kms:Encrypt(DEK)` with
  `EncryptionContext {sub, cred_id, version}` (the same fields as the AAD), and
  on reconnect call `kms:Decrypt -> DEK -> decrypt the password`, then release
  the key. `K_user` still gates the unlock (user passphrase).
- Enforce the EncryptionContext in the key/IAM policy; enable key rotation,
  CloudTrail data events for Decrypt, and MFA-gated key deletion.
- Bind decryption to the end user's session (Pod Identity session tags or a
  short-lived grant) so a bare pod compromise cannot decrypt other users' rows.
- Shrink the in-use window: decrypt at use and release, keep the idle TTL short,
  evict idle connectors, and prefer short-lived DB credentials.
- Runtime hardening: distroless + read-only rootfs + non-root + dropped caps +
  seccomp; disable core dumps and swap; encrypted node volumes; network policy
  with VPC endpoints for KMS/STS and default-deny egress; GuardDuty EKS + EKS
  audit logs + Falco to detect memory dumps and token theft.

Residual risk (accepted until/unless the below is done): an in-use connection
still needs the plaintext password in memory, so a dump during an active
connection yields it. The only way to avoid that is to keep the DB credential
out of the MCP process entirely (a broker/proxy, ideally in a Nitro Enclave) or
to use short-lived DB credentials.
-->
