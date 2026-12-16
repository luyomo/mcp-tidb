# yomo MCP server — Release Notes

**Release:** `main` branch (unreleased — no tag yet; the code is still being stabilized)
**Repository:** https://github.com/luyomo/mcp-tidb
**Date:** 2026-12-02
**Covers:** everything after the previous upstream tag `v0.0.14` (the whole `yomo` MCP server line of work)

---

## Highlights

This release turns `pytidb`'s MCP support into a deployable, multi-tenant **`yomo` MCP server**:

- An MCP server (Streamable HTTP + stdio) exposed as the `yomo-mcp-server` console script, containerized with a `Dockerfile` and `docker-compose.yml`.
- **OAuth 2.0 resource-server authentication** (RFC 9728) backed by Keycloak — clients discover the realm from the server's `401` challenge and run the login themselves.
- A **per-user connection registry**: each user owns connection profiles and database users, scoped by the OIDC `sub` claim.
- **Two-layer credential protection** (Argon2id + HKDF-SHA256 + AES-256-GCM) with a per-user master passphrase.
- An **admin web portal** (`admin-web/`) for registering connections, with a FastAPI backend and a React (OIDC + PKCE) SPA.
- Client-side **login tooling** for clients without native remote-MCP OAuth: a device-code login helper and a stdio ↔ Streamable HTTP bridge.

---

## What's new

### yomo MCP server

- Migrated the server from FastMCP to `MCPServer` and bumped the `mcp` dependency to 2.x ([1ca88ac](file:///home/ubuntu/workspace/tidb-mcp/pytidb/ext/mcp/server.py)).
- Added the `yomo-mcp-server` CLI with `--transport {stdio,streamable-http}`, `--host`, `--port`, `--path`, `--insecure-no-auth`.
- Added `Dockerfile` and `docker-compose.yml` for running the Streamable HTTP server.
- Renamed the server/tooling to **yomo MCP**.

### Authentication & authorization

- The Streamable HTTP transport can run as an **OAuth 2.0 resource server** (RFC 9728). Set `YOMO_MCP_RESOURCE_URL` to enable it; unauthenticated requests get `401` + a `WWW-Authenticate` header pointing at the protected-resource metadata, so OAuth-capable clients start the PKCE flow automatically.
- The Streamable HTTP transport **fails closed**: without `YOMO_MCP_RESOURCE_URL` the server refuses to start unless `--insecure-no-auth` is passed (local tests only), and with the guard on a request that carries no subject cannot resolve any credential.
- Access tokens are verified against a Keycloak realm (`iss` / `aud` / scopes).
- **Per-tool permissions** via OAuth scopes and Keycloak roles: reads (`show_databases`, `switch_database`, `show_tables`, `db_query`) require `tidb-mcp:read`; `db_execute` requires `tidb-mcp:write`/`tidb-mcp:admin`; `db_create_user`/`db_remove_user` require `tidb-mcp:admin`.

### Per-user connection registry

- Connection profiles and database users are scoped to the OIDC `sub`, giving multi-user isolation.
- 9 tools are exposed (see [Tools](#tools-exposed)); every database operation takes an optional `user_id`, used automatically when you own exactly one database user and otherwise shown as a candidate list to choose from.

### Credential protection (two-layer envelope)

- Credentials are sealed with a **two-layer envelope** (`Argon2id → HKDF-SHA256 → AES-256-GCM`): an inner layer bound to the user's `K_user` is wrapped by an outer layer under the server-side `K_server`, so `K_server` can be rotated without the passphrase. The AES-GCM AAD binds `sub`, `cred_id`, endpoint, port and user name (and, for the outer layer, the key version).
- The **master passphrase** is tied to the user's OIDC `sub`; one passphrase protects all of that user's credentials.
- Passphrase verification uses a **sealed marker blob** (`MCP-PASS-CHECK-v1`) in the `user_keys.k_user_check` column, requiring both the client-derived `K_user` and the server-side `K_server`.
- **Unlock TTL**: when unlocking via the admin portal you pick an absolute window — **5 minutes / 1 hour / 1 day / forever** (default *forever*). The MCP server keeps the credential in RAM only until the window elapses and then auto-locks it (a background sweeper drops and zeroizes expired sessions); a live session also never survives a process restart.

### Admin web portal

- New `admin-web/` app: a FastAPI backend plus a React/TypeScript SPA (Authorization Code + PKCE via `auth.tidbkit.com`) for managing connections and credentials.

### Client login tooling (for clients without native OAuth)

- `scripts/device_code_login.py` — OAuth 2.0 Device Authorization Grant (RFC 8628) helper, stdlib-only, for headless/remote hosts where a localhost redirect is unreachable. Caches tokens (chmod 600) and refreshes them without a browser.
- `scripts/http_bridge.py` — a **stdio ↔ Streamable HTTP bridge** so a client that only launches a local process can talk to the remote, OAuth-protected Streamable HTTP server. It manages token refresh and, when the refresh token expires, writes the pending approval URL to `~/.yomo-mcp/login-url.txt`.
- See [scripts/README.md](file:///home/ubuntu/workspace/tidb-mcp/scripts/README.md) for the full setup guide.

---

## Get the code

Everything lives in the public repo **https://github.com/luyomo/mcp-tidb** (`main` branch). Clone it, or grab just the two bridge files:

```bash
mkdir -p ~/.yomo-mcp/bin && cd ~/.yomo-mcp/bin
curl -fsSLO https://raw.githubusercontent.com/luyomo/mcp-tidb/main/scripts/http_bridge.py
curl -fsSLO https://raw.githubusercontent.com/luyomo/mcp-tidb/main/scripts/device_code_login.py
```

> Both files must sit in the **same directory** — `http_bridge.py` imports `device_code_login.py` from its own folder. `uv run` provisions the MCP SDK from the scripts' inline metadata, so no virtualenv or `pip install` is needed.

---

## How to connect

Requirements for all clients: network access to `auth.tidbkit.com` and `mcp.tidbkit.com`, the Streamable HTTP endpoint `https://mcp.tidbkit.com/mcp`, and a browser (or a phone) to approve the login.

### 1. Trae — local desktop (PKCE)

On a machine where a browser can reach `localhost`, Trae's built-in remote-MCP connector performs the OAuth **Authorization Code + PKCE** flow directly:

1. In Trae, add an MCP server with transport **Streamable HTTP** and URL `https://mcp.tidbkit.com/mcp`.
2. Trae opens a browser for the Keycloak login (`auth.tidbkit.com`, realm `mcp`) and completes the PKCE redirect on a localhost callback.
3. After approval, the 10 `yomo_mcp` tools appear and Trae refreshes the token on its own.

No script is needed for this case.

### 2. Trae — remote / headless host (device-code bridge)

When Trae runs over SSH / in a container, the localhost redirect cannot be reached, so log in with the **device-code script** and proxy Streamable HTTP through the stdio bridge.

One-time login (approve on any device — a phone is fine):

```bash
mkdir -p ~/.yomo-mcp
uv run scripts/device_code_login.py --output ~/.yomo-mcp/tokens.json
```

Configure Trae (Settings → MCP → add server, transport **stdio**):

```json
{
  "mcpServers": {
    "yomo-test-db": {
      "command": "uv",
      "args": ["run", "/home/ubuntu/workspace/tidb-mcp/scripts/http_bridge.py"]
    }
  }
}
```

The bridge refreshes the short-lived access token automatically. If the refresh token expires (~30 min idle), the approval URL is written to `~/.yomo-mcp/login-url.txt`:

```bash
cat ~/.yomo-mcp/login-url.txt
```

### 3. Claude Code / Cursor / VS Code (native remote-MCP OAuth)

These clients support remote-MCP OAuth, so they discover the Keycloak realm from the server's `401` challenge and run the same **PKCE** flow themselves — no bridge required.

```bash
# Add the server
claude mcp add --transport http yomo-test-db https://mcp.tidbkit.com/mcp

# Start the login (opens a browser for the Keycloak PKCE flow)
claude mcp login yomo-test-db

# Confirm the connection
claude mcp list
```

Cursor / VS Code: register `https://mcp.tidbkit.com/mcp` as a Streamable HTTP/remote MCP server and complete the browser login the client prompts for.

---

## Tools exposed

| Tool | Parameters | Purpose |
| --- | --- | --- |
| `list_db_info` | — | List the connection profiles you own |
| `list_db_users` | `db_id` | List a profile's database users (`id` = `user_id`), with descriptions and unlock state |
| `show_databases` | `user_id` | List reachable databases |
| `switch_database` | `db_name`, `user_id` | Switch the current database |
| `show_tables` | `user_id` | List tables in the user's database |
| `db_query` | `sql_stmt`, `user_id` | Read-only SQL: one SELECT / SHOW / DESCRIBE / DESC / EXPLAIN / WITH ... SELECT statement |
| `db_execute` | `sql_stmts`, `user_id` | INSERT / UPDATE / DELETE / CREATE / DROP (single transaction) |
| `db_create_user` | `username`, `password`, `user_id` | Create a database user |
| `db_remove_user` | `username`, `user_id` | Remove a database user |

---

## Upgrade / operator notes

- The `use_connection` tool was removed: the sessionless Streamable HTTP protocol cannot keep a per-session selection, so pass `user_id` to each database tool (it is used automatically when you own exactly one database user).
- Apply `docs/ddl/yomo_mcp_meta.sql` before first use; it now creates the `connection_users` envelope columns and the `user_keys` table in one pass (there are no separate migration files).
- Set identical `K_SERVER_V1` and `ACTIVE_SERVER_KEY_VERSION` on both the admin API and the MCP server, and keep the `K_SERVER_V*` keys stable, or stored credentials can no longer be decrypted.
- `stdio` runs unauthenticated by design (it cannot carry credentials); authentication is enforced on `streamable-http` only. To run `streamable-http` without authentication locally (for tests), pass `--insecure-no-auth`; without it the server refuses to start when `YOMO_MCP_RESOURCE_URL` is unset.
