# MCP Admin (`mcp-admin.tidbkit.com`)

Web UI + API for managing the per-user database connection profiles and
credentials that the yomo MCP server reads from its meta schema
(`yomo_mcp_meta`, see [`docs/ddl/yomo_mcp_meta.sql`](../docs/ddl/yomo_mcp_meta.sql)).

It replaces the interim `yomo-mcp-admin` CLI: register / edit / delete connection
profiles and their credentials, with a live connection test before anything is
persisted. Credentials are sealed with the same two-layer envelope cipher
(`K_SERVER_V1` / `ACTIVE_SERVER_KEY_VERSION`) as the MCP server.

It also proxies the MCP server's `/unlock` endpoint: after a restart the MCP
server holds no inner key in memory, so the SPA sends the client-derived `K_user`
through `POST /api/unlock` (this backend) to `POST /unlock` (the MCP server),
replaying the caller's own access token so the browser never talks to the MCP
origin directly.

## Layout

```
admin-web/
├── backend/     FastAPI service (reuses pytidb.ext.mcp.store)
└── frontend/    Vite + React + TypeScript SPA (OAuth2 PKCE via auth.tidbkit.com)
```

## How it works

- The SPA logs in against the Keycloak realm `mcp`
  (`https://auth.tidbkit.com/realms/mcp`) using Authorization Code + PKCE.
- It calls the backend with `Authorization: Bearer <access_token>`.
- The backend validates the token against the realm JWKS and treats the `sub`
  claim as the owner identity for every row it reads or writes.

## Keycloak client

Create a public client (Standard Flow, PKCE) in realm `mcp`:

| Setting | Value |
| --- | --- |
| Client ID | `mcp-admin-web` |
| Valid redirect URIs | `https://mcp-admin.tidbkit.com/` and `http://localhost:5173/` |
| Web origins | `https://mcp-admin.tidbkit.com` and `http://localhost:5173` |

Also assign the **`tidb-mcp:read`** client scope to this client. Its audience
mapper attaches `aud=https://mcp.tidbkit.com`, which the MCP server's `/unlock`
endpoint requires. The SPA requests this scope at login
(`VITE_OIDC_MCP_SCOPE`, default `tidb-mcp:read`) so the same token works for both
the admin API and the unlock proxy.

## Backend

```bash
cd backend
cp .env.example .env       # fill in TIDB_* + K_SERVER_V1
uv sync
uv run python -m app.main  # or: uv run uvicorn app.main:app --port 8000
```

Config is read from the environment; the meta-database variables (`TIDB_*`,
`YOMO_MCP_META_DATABASE`) and the sealing keys (`K_SERVER_V1`,
`ACTIVE_SERVER_KEY_VERSION`) are shared with the MCP server so both target the
same registry.

Set `MCP_ADMIN_MCP_SERVER_URL` (e.g. `https://mcp.tidbkit.com`) to enable the
unlock proxy (`POST /api/unlock`); leaving it empty disables that endpoint.

### Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/healthz` | Liveness (no auth) |
| GET | `/api/me` | Authenticated `sub` |
| GET | `/api/connections` | List the caller's profiles |
| POST | `/api/connections` | Register a profile + first credential (tests first) |
| GET | `/api/connections/{db_id}` | Get one profile |
| PUT | `/api/connections/{db_id}` | Update a profile |
| DELETE | `/api/connections/{db_id}` | Delete a profile (cascades its users) |
| GET | `/api/connections/{db_id}/users` | List credentials |
| POST | `/api/connections/{db_id}/users` | Add a credential (tests first) |
| PUT | `/api/users/{user_id}` | Update a credential |
| DELETE | `/api/users/{user_id}` | Delete a credential |
| POST | `/api/connections/test` | Test credentials without saving |
| POST | `/api/unlock` | Proxy `K_user` to the MCP server's `/unlock` (replays the caller's token) |

## Frontend

```bash
cd frontend
cp .env.example .env
npm install
npm run dev                # http://localhost:5173, proxies /api to :8000
npm run build              # production bundle in dist/
```

## Production

The SPA and the API are served from the **same origin** (port `8000`), so a
single Cloudflare tunnel hostname is enough and there are no CORS round-trips.

1. Build the SPA — the backend serves `frontend/dist/` automatically when it
   exists:

   ```bash
   cd frontend && npm run build
   ```

2. Start the backend on port `8000`, bound to all interfaces (leaving
   `VITE_API_BASE_URL` empty so the SPA calls `/api` on its own origin). Binding
   `127.0.0.1` only would make it unreachable from the container:

   ```bash
   cd backend && uv run uvicorn app.main:app --host 0.0.0.0 --port 8000
   ```

3. In the Cloudflare dashboard (**Networks → Tunnels → your tunnel → Public
   Hostnames → Add a public hostname**), add:

   | Field | Value |
   | --- | --- |
   | Subdomain | `mcp-admin` |
   | Domain | `tidbkit.com` |
   | Service Type | `HTTP` |
   | URL | `host.docker.internal:8000` |

   The origin URL is resolved **from inside the `cloudflared` container**, where
   `localhost` means the container itself — not the host. When cloudflared runs
   in Docker Compose, give its service the host gateway:

   ```yaml
   services:
     cloudflared:
       extra_hosts:
         - "host.docker.internal:host-gateway"
   ```

   (If cloudflared ever runs directly on the host, use `localhost:8000` instead.)

4. In Keycloak, add `https://mcp-admin.tidbkit.com/*` to the client's valid
   redirect URIs and web origins (see the Keycloak client table above).

> If `frontend/dist/` is absent the backend still runs, but `/` returns 404 —
> only the API is served.

### Alternative: two services

Instead of serving the SPA from the backend, point the tunnel at the Vite
preview server and path-route `/api` to the backend:

- `mcp-admin.tidbkit.com` → `http://localhost:4173` (`npm run preview`)
- `mcp-admin.tidbkit.com` path `/api` → `http://localhost:8000`
- set `MCP_ADMIN_CORS_ORIGINS=https://mcp-admin.tidbkit.com`
