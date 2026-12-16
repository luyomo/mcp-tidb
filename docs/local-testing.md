# Testing tidb-mcp locally (no image build, no ECS)

Three levels, fastest first. Use ECS only for the final release check.

| Level | What it proves | Time per change | Needs |
|---|---|---|---|
| 1. pytest, in process | Tool logic, auth rules, ownership checks, protocol behaviour | seconds | nothing external |
| 2. Local processes + real Keycloak | The full flow: Claude Code / Trae sign-in, unlock in the admin UI, queries | restart one process (~5 s) | a local TiDB, your Mac's browser |
| 3. `docker compose` | The Dockerfile and image start correctly | 1–3 min | Docker |
| ECS | Network, Service Connect, PrivateLink, Cloudflare | 10+ min | AWS |

## Level 1: pytest

Already in place: `tests/test_regional_deployment.py` (56+ tests) stubs the meta DB and Keycloak keys.

```bash
PYTHONPATH=$(pwd) uv run pytest tests/test_regional_deployment.py -q
```

Add tests here for every tool change. Two kinds matter most now:

- **Two users (R35):** sign tokens for sub A and sub B with the stub key; B must get "not found" for A's `user_id` / `db_id`, even while A's credential is unlocked.
- **New MCP protocol (R34):** send two separate `POST /mcp` requests with the modern `MCP-Protocol-Version` header (each one is a fresh connection in mcp 2.3.0), and check each works with `user_id` and none relies on earlier calls.

## Level 2: run the real processes locally

Run on the Mac (OAuth callbacks go to `localhost` in your browser). If you run on jay-ws instead, forward the ports: `ssh -L 8080:localhost:8080 -L 8081:localhost:8081 -L 8000:localhost:8000 -L 5173:localhost:5173 aws`.

The shared audience makes this easy: a token for `https://mcp.tidbkit.com` from the real Keycloak is accepted by a local server too, and `http://localhost:5173` is already a redirect URI and web origin of `mcp-admin-web`. No Keycloak change is needed.

### 1. A local meta DB (never the production one)

```bash
tiup playground --tag mcp-local      # or: docker run -d -p 4000:4000 pingcap/tidb
mysql -h 127.0.0.1 -P 4000 -u root < docs/ddl/yomo_mcp_meta.sql
mysql -h 127.0.0.1 -P 4000 -u root -e "INSERT INTO yomo_mcp_meta.deployment_info (id, region) VALUES (1, 'local')"
```

The same local TiDB can be the *target* database you register in the admin UI.

### 2. A local `.env` (gitignored; dev values only)

```bash
# meta DB
TIDB_HOST=127.0.0.1
TIDB_PORT=4000
TIDB_USERNAME=root
TIDB_PASSWORD=
YOMO_MCP_META_DATABASE=yomo_mcp_meta
# a DEV server key, never the production K_SERVER_V1:  python3 -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"
K_SERVER_V1=<dev key>
ACTIVE_SERVER_KEY_VERSION=1
# MCP server
YOMO_MCP_REGION=local
YOMO_MCP_RESOURCE_URL=http://localhost:8080
YOMO_MCP_AUDIENCE=https://mcp.tidbkit.com
YOMO_MCP_REQUIRED_SCOPES=tidb-mcp:read
YOMO_MCP_INTERNAL_PORT=8081
YOMO_MCP_UNLOCK_AUDIENCE=tidb-mcp-unlock
YOMO_MCP_UNLOCK_MFA_AMR=otp
YOMO_MCP_UNLOCK_MAX_AUTH_AGE=600
YOMO_MCP_ADMIN_WEB_URL=http://localhost:5173
```

### 3. Start the three processes (one terminal each)

```bash
# MCP server: public :8080, internal :8081
set -a; . ./.env; set +a
uv run --extra mcp yomo-mcp-server --transport streamable-http --host 127.0.0.1 --port 8080
```

The `.env` above sets `YOMO_MCP_RESOURCE_URL`, so the server runs authenticated and enforces
the per-user ownership gate. To run `streamable-http` **without** authentication (local tests
only) drop `YOMO_MCP_RESOURCE_URL` and add `--insecure-no-auth`; without that flag the server
refuses to start when the URL is unset.

```bash
# admin backend :8000 (same .env plus the admin settings)
cd admin-web/backend && set -a; . ../../.env; set +a
MCP_ADMIN_REGION=local MCP_ADMIN_MCP_SERVER_URL=http://localhost:8081 \
MCP_ADMIN_AUDIENCE=tidb-mcp-unlock MCP_ADMIN_REQUIRE_MFA=true MCP_ADMIN_MFA_AMR=otp \
MCP_ADMIN_UNLOCK_MAX_AUTH_AGE=600 \
MCP_ADMIN_OIDC_DISCOVERY_URL=https://auth.tidbkit.com/realms/mcp/.well-known/openid-configuration \
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

```bash
# admin SPA :5173 (proxies /api to :8000; frontend/.env has the VITE_OIDC_* values)
cd admin-web/frontend && npm run dev
```

After a Python change, restart only the MCP server (unlock state is in memory, so unlock again). The admin backend reloads by itself and the SPA hot-reloads.

### 4. Connect a client

```bash
claude mcp add --transport http -s user tidb-mcp-local http://localhost:8080/mcp --client-id tidb-mcp --callback-port 8765
```

Or click through the tools without an AI client:

```bash
npx @modelcontextprotocol/inspector
```

Then: open http://localhost:5173, add a connection to the local TiDB, unlock it, and call the tools from Claude Code (`/mcp` → `tidb-mcp-local`) or the Inspector.

### Level 2 checklist before building an image

- [ ] Sign-in from Claude Code with the fixed client works.
- [ ] Locked credential → `unlock_connection` link → unlock in the admin UI → query works.
- [ ] Two calls in a row with `user_id` both work (no `use_connection`).
- [ ] A second Keycloak user cannot see or use the first user's connections.
- [ ] `db_query` rejects a write statement.

## Level 3: the image, still local

```bash
docker compose up --build
```

`docker-compose.yml` already maps the MCP server to `:18083` and the internal listener to `127.0.0.1:18084`. Use it only to check the Dockerfile; everything else is faster at level 2.

## Then ECS

Build and push the tagged images, update `terraform.tfvars`, `terraform plan`, `terraform apply`, and repeat the level-2 checklist against `https://tidb-mcp-us-east-1.tidbkit.com/mcp`.
