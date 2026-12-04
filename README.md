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

Your database password is **never stored in plaintext**.

- **Two keys, not one.** `K_user` is derived from your master passphrase with **Argon2id**; `K_server` lives in the server's environment. Only the combination produces a usable key.
- **Combination via HKDF-SHA256** → one unique data-encryption key (DEK) per credential.
- **AES-256-GCM** encryption, with the ciphertext bound (AAD) to your identity (`sub`), the credential id and the key version — a blob cannot be moved to another user or row.
- **Neither side can decrypt alone.** The server never sees your passphrase, and a client without the server key cannot open the blob; leaking one key is not enough.
- **Verified without being stored.** The passphrase is checked against a sealed marker blob, so it is validated but never saved.
- **Unlocked in memory only.** To reconnect without retyping the passphrase, the server derives each DEK once, immediately re-wraps it under a **fresh random key generated just for that unlock** (never `K_server`), and keeps it **only in the server's RAM**, scoped to you. It expires after an idle timeout and is wiped on expiry, lock, or restart — nothing is ever written to the database.
- **MFA on every credential write.** Saving or changing a credential requires a **second factor (OTP)**. Keycloak forces MFA at login, and the API rejects any credential write whose token lacks it (`mfa_required`) — a stolen password alone cannot alter your stored credentials.
- **Scoped access.** Every row belongs to your OIDC `sub`, and each tool checks your permissions (`tidb-mcp:read` / `:write` / `:admin`).

A forgotten master passphrase cannot be recovered — re-register the credential to reset it.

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
