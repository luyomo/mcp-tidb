# Using the yomo MCP server from Trae (stdio ↔ Streamable HTTP bridge)

The `yomo-test-db` MCP server is a **remote Streamable HTTP server protected by
OAuth 2.0** (Keycloak). Trae's MCP connector can only speak **stdio** with
**static headers** — it cannot run the OAuth device-flow or refresh a
5-minute token. This bridge fills that gap: Trae launches it as a normal local
(stdio) MCP server, and the bridge opens the authenticated Streamable HTTP
session upstream, refreshing tokens on its own.

```
Trae  ──stdio (JSON-RPC)──▶  http_bridge.py  ──HTTPS + Bearer──▶  https://mcp.tidbkit.com/mcp
                                     │
                                     └── Keycloak device-flow / refresh ──▶  https://auth.tidbkit.com
```

* `scripts/http_bridge.py` — the bridge (stdio on stdin/stdout, Streamable HTTP upstream).
* `scripts/device_code_login.py` — one-time browser login that caches tokens.

Both scripts declare their own dependencies inline (PEP 723), so **`uv run …` is the
only thing users need** — no virtualenv, no `pip install`. The two files must live in
the same directory.

stdout carries **only** JSON-RPC (one message per line); every human-facing
message (login URL, errors) goes to **stderr**, which Trae shows in the MCP
server log.

---

## 1. Prerequisites

- **`uv`** (the only requirement):

  ```bash
  curl -LsSf https://astral.sh/uv/install.sh | sh
  ```

  On first `uv run`, uv reads the inline metadata in the script and provisions
  the MCP SDK into a cached environment automatically.
- Network access to `auth.tidbkit.com` and `mcp.tidbkit.com`.
- A browser on any device to approve the login (a phone is fine).

> A plain `python3` works too, *if* the `mcp` package is already installed for it
> (e.g. the project venv). `uv` just removes that setup step.

---

## 2. First login (cache the tokens)

The bridge stores its tokens in `~/.yomo-mcp/tokens.json`. Create the directory and
run the device-code login once:

```bash
mkdir -p ~/.yomo-mcp
uv run scripts/device_code_login.py --output ~/.yomo-mcp/tokens.json
```

It prints on stderr:

```
To approve this login, open this URL on any device:
  https://auth.tidbkit.com/realms/mcp/device?user_code=XXXX-XXXX
  user code: XXXX-XXXX
```

Open the URL in a browser, sign in as **yourself**, and approve. The script polls
until approved, then writes `~/.yomo-mcp/tokens.json` (permissions `600`) and exits.

> Login uses Keycloak's **device authorization** flow because this is a headless
> host where a `localhost` redirect cannot be reached. Only the standard library
> is used for login, so it runs anywhere.

---

## 3. Smoke-test the bridge (no Trae yet)

Pipe a few JSON-RPC lines in and confirm you get JSON-RPC lines back:

```bash
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"smoke","version":"0"}}}' \
  '{"jsonrpc":"2.0","method":"notifications/initialized"}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
| uv run scripts/http_bridge.py
```

Expected: stderr shows `[http-bridge] connected to …`, stdout shows the
`initialize` result (server `yomo_mcp`) and a `tools/list` result listing the
10 tools. If you see a `401`/`invalid_token` error instead, re-run step 2.

---

## 4. Configure Trae

In Trae, open **Settings → MCP → Add (or Edit) server**, choose transport
**stdio**, and use the values below. If you edit the JSON config directly, paste
this snippet (adjust the path if your checkout lives elsewhere):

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

- `command` — `uv` (Trae ships `uv` on its PATH). If Trae can't find it, use the
  absolute path from `which uv`.
- `args` — the bridge script. Add `--url …` only if your Streamable HTTP endpoint
  differs from the default `https://mcp.tidbkit.com/mcp`.

Save, then enable/restart the server. Trae spawns the bridge, the bridge
re-attaches with the cached token, and the tools appear as usual.

> **Tip:** do step 2 *before* enabling the server. On the very first launch, if no
> valid token exists, the bridge starts a device login and blocks while polling —
> Trae's startup may time out before you finish approving. Pre-seeding the tokens
> avoids that.

---

## 5. Token lifecycle (why it keeps working)

| Token | TTL | Refreshed by |
| ----- | --- | ------------ |
| access token | ~300 s | the bridge, automatically, before each request |
| refresh token | ~1800 s | used by the bridge to mint new access tokens without a browser |

- The Streamable HTTP transport issues one HTTP request per MCP message, and the
  bridge re-derives the bearer **per request** (via an httpx auth flow), so the
  session stays alive across the short-lived access token's rotations. A `401`
  from the server triggers one forced refresh-and-retry.
- When the refresh token finally expires (after ~30 min idle), the next request
  triggers a **new device login**. The approval URL and code are written to
  `~/.yomo-mcp/login-url.txt` so you never have to dig through client logs:

  ```bash
  cat ~/.yomo-mcp/login-url.txt
  ```

  Open the URL, approve, and the session continues. The file is deleted
  automatically once the login succeeds.
- To refresh proactively / re-login from a terminal:

  ```bash
  # New access token from the cached refresh token (writes it back):
  uv run scripts/device_code_login.py --refresh ~/.yomo-mcp/tokens.json \
      --output ~/.yomo-mcp/tokens.json

  # Full re-login (browser needed):
  uv run scripts/device_code_login.py --output ~/.yomo-mcp/tokens.json
  ```

---

## 6. Troubleshooting

| Symptom | Cause / fix |
| ------- | ----------- |
| `command not found: uv` | Install `uv` (step 1), or set `command` to its absolute path (`which uv`). |
| `fatal: ModuleNotFoundError: No module named 'mcp'` | You ran it with a `python3` that lacks the MCP SDK — use `uv run`, or install `mcp` for that interpreter. |
| `fatal: HTTPStatusError: … 401` at startup | Token missing/expired. Re-run step 2. |
| `token refresh failed (…); starting a new login` then a long pause | Refresh token expired — read the URL from `~/.yomo-mcp/login-url.txt` and approve it. |
| Can't find the approval URL in the client | It's in `~/.yomo-mcp/login-url.txt` (and on stderr). `cat ~/.yomo-mcp/login-url.txt`. |
| Bridge exits immediately, no tools | Check Trae's MCP server log (stderr). The first line says why. |
| Tools list is stale (missing `use_connection`) | You are talking to a different/older server. Confirm the `--url` value. |

Watch stderr for diagnostics; the bridge logs `connected to …`,
`refreshed access token`, `upstream rejected the token; refreshing and retrying`,
and the device-login URL when re-authentication is needed.

---

## 7. Security notes

- `~/.yomo-mcp/tokens.json` holds a **refresh token** — treat it like a password;
  keep it `chmod 600` (the login script sets this) and out of version control.
- `~/.yomo-mcp/login-url.txt` holds a **pending approval URL** (anyone with it can
  approve the login), so it is written `chmod 600` and removed once login completes.
- The bridge only ever holds the short-lived access token in memory and sends it
  to `mcp.tidbkit.com` over HTTPS.
- No secrets are written to stdout; stdout is reserved for the MCP protocol.

---

## 8. All options

```bash
uv run scripts/http_bridge.py --help
```

| Flag | Default | Meaning |
| ---- | ------- | ------- |
| `--url` | `https://mcp.tidbkit.com/mcp` | MCP Streamable HTTP endpoint |
| `--tokens` | `~/.yomo-mcp/tokens.json` | cached tokens file |
| `--login-file` | `~/.yomo-mcp/login-url.txt` | where the pending device-login approval URL is written |
| `--issuer` | `https://auth.tidbkit.com/realms/mcp` | Keycloak realm issuer |
| `--client-id` | `tidb-mcp-trae` | public client id |
| `--client-secret` | — | only for confidential clients |
| `--refresh-skew` | `30` | refresh the token this many seconds before expiry |

---

## 9. Rolling this out to other users

The two files are published in the public repo
**https://github.com/luyomo/mcp-tidb** (`main`). Give each user these files
(both in the same directory) — or the whole repo:

```bash
mkdir -p ~/.yomo-mcp/bin && cd ~/.yomo-mcp/bin
curl -fsSLO https://raw.githubusercontent.com/luyomo/mcp-tidb/main/scripts/http_bridge.py
curl -fsSLO https://raw.githubusercontent.com/luyomo/mcp-tidb/main/scripts/device_code_login.py
```

Then each user:

1. installs `uv`,
2. runs the one-time login (step 2),
3. pastes the Trae snippet (step 4) with their own path.

Each user logs in as **themselves**, so they get their own Keycloak identity and
per-tool permissions (`tidb-mcp:read` / `:write` / `:admin`) — never share a token
file between users.

**Clients that support remote-MCP OAuth** (Claude, Cursor, VS Code, …) don't need
the bridge at all: the server advertises RFC 9728 protected-resource metadata, so
those clients can connect to `https://mcp.tidbkit.com/mcp` directly and run the
browser login themselves. Trae does not support that yet, so Trae users need the
bridge above.
