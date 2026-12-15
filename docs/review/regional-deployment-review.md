# Review: regional deployment implementation

- Spec: [`docs/design/regional-deployment.md`](../design/regional-deployment.md); base commit `6913692`
- Verdict: **approved_with_followups** (round 3, 2026-12-15)
- Machine-readable source: [`regional-deployment-review.json`](regional-deployment-review.json). **The JSON file is authoritative**; this page is generated from it.

## Round history

- **Round 2** (changes_requested): 13 of 16 claimed fixes verified (2 only in code: R09 browser, R17 docker build). Reopened: R08 (its fix causes new blocker R18), R10 (script and dynamic clients still use the old audience), R07 partly (R19). New: R18 high, R19 medium, R20 low. Reviewer re-ran tests/test_regional_deployment.py: 34 passed.
- **Round 3** (approved_with_followups): All six round-2 findings verified. R18/R08 confirmed with a real process and real SIGTERM (exit 0). Reviewer re-ran tests/test_regional_deployment.py (45 passed) and terraform fmt/validate for both envs (clean). Code is ready; one medium rollout gap remains in the Keycloak migration (R21), and R11 is the maintainer's decision.

| ID | Severity | Status | Latest review | Title |
|---|---|---|---|---|
| R11 | medium | needs_discussion | needs_discussion | An unrelated API-keys feature is mixed into the regional change |
| R21 | medium | open | new | Keycloak audience change does not migrate existing clients or the legacy audience |
| R01 | high | fixed | verified | TIDB_HOST is overwritten with the VPC endpoint DNS name, which disables TLS to TiDB Cloud |
| R02 | high | fixed | verified | Blocking DB calls inside async internal routes freeze the whole process, public MCP included |
| R03 | high | fixed | verified | Existing connections get region='' and vanish from MCP and admin once the region filter is on |
| R04 | high | fixed | verified | The default container health check now applies to every service and will kill the live us-east-1 MCP task |
| R18 | high | fixed | verified | _NoSignalServer.capture_signals returns None, so the regional MCP server crashes at startup |
| R05 | medium | fixed | verified | /test-connection lets any unlock-audience token probe arbitrary hosts and ports inside the VPC |
| R06 | medium | fixed | verified | User-initiated lock was removed; passphrase change or reset no longer clears unlocked keys |
| R07 | medium | fixed | verified | New startup requirements break existing deployments; dev mode can no longer unlock |
| R08 | medium | fixed | verified | A normal SIGTERM shutdown raises 'listener stopped unexpectedly' |
| R09 | medium | fixed | verified_in_code | Re-authentication on auth_too_old uses signinPopup outside a user gesture |
| R10 | medium | fixed | verified_with_followup | The per-region MCP audience and resource URL are not provisioned in Keycloak; the legacy hostname mismatches |
| R12 | medium | fixed | verified | No tests cover the new security-critical behavior |
| R19 | medium | fixed | verified | docker-compose publishes the internal unlock listener on every host interface |
| R13 | low | fixed | verified | The public verifier still accepts admin tokens when YOMO_MCP_AUDIENCE is unset |
| R14 | low | fixed | verified | The admin API accepts any realm token because MCP_ADMIN_AUDIENCE is empty (pre-existing) |
| R15 | low | fixed | verified | The unhandled-exception handler still returns exception text to the client |
| R16 | low | fixed | verified | Stray files in the working tree |
| R17 | low | fixed | verified_in_code | The admin Dockerfile hard-codes dependencies instead of using the backend's pyproject |
| R20 | low | fixed | verified | Probe target checks only literal IPs; an empty user_ids list on /lock locks everything |

### R11 · medium · needs_discussion · An unrelated API-keys feature is mixed into the regional change

- **Location:** `pytidb/ext/mcp/store.py:836`; also `pytidb/ext/mcp/crypto.py`, `docs/ddl/yomo_mcp_meta.sql (api_keys)`, `admin-web/backend/app/routes/api_keys.py`, `admin-web/frontend/src/components/ApiKeyPanel.tsx`
- **Problem:** The api_keys table, the AAD scheme, the routes, the UI and the rotation and passphrase-change handling are not part of the spec. Bundled with this change, review and rollback get harder, and the new DDL ships with the regional migration.
- **Failure scenario:** Rolling back the regional change also removes API keys (or the reverse).
- **Fix:** Split it into its own commit or PR with its own tests and spec section. Keep this change limited to the spec.
- **Done when:** The git history has separate commits: regional deployment and API keys.
- **Implementer resolution:** The api_keys table/routes/UI/crypto are still present and working and were not removed; splitting them into a separate commit or PR is a repository-process decision for the maintainer (and would change git history), so this is left as needs_discussion rather than an autonomous code change.
- **Round 2 (needs_discussion):** Agreed this is the maintainer's decision. Reviewer recommendation: commit API keys as a separate commit before or after the regional commit; no history rewrite is needed because nothing is committed yet.
- **Round 3 (needs_discussion):** Unchanged; maintainer decision. Recommend committing API keys as a separate commit.

### R21 · medium · open · Keycloak audience change does not migrate existing clients or the legacy audience

- **Location:** `docs/keycloak-mcp-realm.md:472`; also `deploy/terraform/envs/us-east-1/terraform.tfvars (live: YOMO_MCP_AUDIENCE=https://mcp.tidbkit.com)`
- **Spec:** K1, §6 Migration
- **Problem:** (1) Realm default-default client scopes apply only to clients created afterwards. The four existing dynamically registered clients (including the current Claude Code / Trae registrations) will not get mcp-resource-audience, so their tokens carry no regional aud and get 401 on mcp-<region>. (2) The doc says the legacy yomo-mcp-resource-audience mapper (aud=https://mcp.tidbkit.com) is superseded, but the live deployments still verify that audience: jay-ws (mcp.tidbkit.com) and the running us-east-1 ECS task (YOMO_MCP_AUDIENCE=https://mcp.tidbkit.com). Removing it before those move breaks them.
- **Failure scenario:** Apply the new realm script: Claude Code's existing tidb-mcp-use1 connection starts failing with 401, and new registrations work only against mcp-<region> hosts.
- **Fix:** In the doc and script: add an explicit step that attaches mcp-resource-audience as a default scope to every existing client (loop over clients from the admin API, or document re-registration). Keep an https://mcp.tidbkit.com mapper (in mcp-resource-audience or the legacy one) until jay-ws and the live us-east-1 task have switched YOMO_MCP_AUDIENCE, and list its removal as the last rollout step in the README.
- **Done when:** After running the documented steps on the realm, a token from an already-registered DCR client contains both regional audiences and (during migration) https://mcp.tidbkit.com.

### R01 · high · fixed · TIDB_HOST is overwritten with the VPC endpoint DNS name, which disables TLS to TiDB Cloud

- **Location:** `deploy/terraform/envs/us-east-1/main.tf:122`; also `deploy/terraform/envs/ap-northeast-1/main.tf:122`, `deploy/terraform/modules/mcp-network/outputs.tf:29`
- **Spec:** T4, A4
- **Problem:** For services with meta_db_client = true, TIDB_HOST is set to aws_vpc_endpoint.dns_entry[0].dns_name (vpce-xxxx.vpce-svc-xxxx.<region>.vpce.amazonaws.com). pytidb only turns on TLS when the host matches TIDB_SERVERLESS_HOST_PATTERN (gateway01.*.tidbcloud.com, pytidb/utils.py:14 and :71). TiDB Cloud Starter requires TLS, and its certificate would not match the vpce name anyway. The value also silently replaces any TIDB_HOST the operator set.
- **Failure scenario:** Set meta_db_endpoint_service_name and apply: the MCP and admin tasks connect to the vpce name without TLS, TiDB Cloud rejects the connection, and both services fail at startup.
- **Fix:** Do not inject TIDB_HOST from the endpoint. Require the operator to set TIDB_HOST to the TiDB Cloud private hostname shown in the console (e.g. gateway01.privatelink.<region>.prod.aws.tidbcloud.com), with private_dns_enabled = true. Keep meta_db_endpoint_dns only as a diagnostic output, and document this in README step 3.
- **Done when:** terraform plan shows the TIDB_HOST from tfvars unchanged. With the endpoint in place, the MCP task connects to the meta DB over TLS (SELECT CONNECTION_ID() works through the private endpoint).
- **Implementer resolution:** Removed the VPC-endpoint TIDB_HOST injection from both envs' main.tf (see the comment at us-east-1/main.tf:119); TIDB_HOST now comes from tfvars unchanged and meta_db_endpoint_dns is a diagnostic-only output, documented in the terraform README step 3. terraform validate passes for both envs and no TIDB_HOST override remains in the plan.
- **Round 2 (verified):** TIDB_HOST injection removed in both envs; tfvars examples use gateway01.privatelink.<region>... which matches TIDB_SERVERLESS_HOST_PATTERN, so TLS is on.

### R02 · high · fixed · Blocking DB calls inside async internal routes freeze the whole process, public MCP included

- **Location:** `pytidb/ext/mcp/server.py:572`; also `pytidb/ext/mcp/server.py:610`, `pytidb/ext/mcp/server.py (unlock_route: connect_meta_client / meta.unlock)`
- **Spec:** M1
- **Problem:** test_connection_route and unlock_route are `async def` but call the synchronous TiDBClient.connect / connect_meta_client / MetaStore.unlock directly. The public and internal uvicorn servers share one event loop (run_regional_http_servers), so every in-flight /mcp request stalls until the call returns. /test-connection takes any caller-supplied host and port and sets no connect timeout. An unreachable host holds the loop for the driver's full TCP timeout.
- **Failure scenario:** An admin user tests a connection to a firewalled endpoint: for 10 s or more, all MCP tool calls and unlock polling in that region hang.
- **Fix:** Run the blocking work in a worker thread (await anyio.to_thread.run_sync(...)) for /unlock, /test-connection and the meta store calls. Pass an explicit connect timeout (e.g. 5 s) to the probe. Optionally limit probe ports to the TiDB/MySQL ports you support (4000, 3306).
- **Done when:** A test that calls /test-connection against a blackholed address while concurrently calling a fast route (e.g. /healthz) shows /healthz still answering within 100 ms.
- **Implementer resolution:** The blocking driver work now runs via anyio.to_thread.run_sync in unlock_route, lock_route and test_connection_route (server.py:457/611/751), the probe uses an explicit 5 s connect timeout (TEST_CONNECTION_CONNECT_TIMEOUT) and ports are limited to {4000, 3306} (server.py:74). tests/test_regional_deployment.py asserts the port allow-list and the _probe_target_error reject/accept cases; the concurrent healthz latency check needs a container run.
- **Round 2 (verified):** unlock/lock/test-connection run the driver via anyio.to_thread.run_sync; probe passes connect_args connect_timeout=5 (accepted by TiDBClient.connect -> create_engine). Concurrency latency not measured.

### R03 · high · fixed · Existing connections get region='' and vanish from MCP and admin once the region filter is on

- **Location:** `docs/ddl/yomo_mcp_meta.sql:58`; also `pytidb/ext/mcp/store.py (every region_clause)`
- **Spec:** §6 Migration (ap-northeast-1 keeps its meta DB)
- **Problem:** The upgrade note adds connections.region with DEFAULT '' and is_public 0. Every MetaStore query now adds `AND (region = :region OR is_public = 1)`, so the pre-existing rows in the Tokyo meta DB match nothing. list_db_info, unlock, resolve and the admin key list all come back empty, and nothing in the change or docs backfills the column.
- **Failure scenario:** Upgrade Tokyo in place as the spec's migration table says: users see no connections and cannot unlock.
- **Fix:** Add the backfill to the DDL upgrade note and the README rollout: `UPDATE connections SET region = '<region>' WHERE region = '';` (run once per regional DB, after inserting deployment_info). Optionally make startup log a warning with the count of rows where region = ''.
- **Done when:** After running the documented upgrade on a copy of the Tokyo meta DB, list_db_info returns the same profiles as before the upgrade.
- **Implementer resolution:** Added the backfill to the DDL upgrade note (docs/ddl/yomo_mcp_meta.sql:166, UPDATE connections SET region = '<region>' WHERE region = '') and to the README rollout order; MetaStore keeps the (region = :region OR is_public = 1) filter, covered by the region-clause unit test in tests/test_regional_deployment.py.
- **Round 2 (verified):** Backfill UPDATE documented in the DDL upgrade note and README rollout.

### R04 · high · fixed · The default container health check now applies to every service and will kill the live us-east-1 MCP task

- **Location:** `deploy/terraform/modules/mcp-service/main.tf:16`; also `deploy/terraform/modules/mcp-service/main.tf:171`
- **Spec:** T1 ("Health check: when set ...")
- **Problem:** health_check_command used to be opt-in. Now every service gets `python -c urlopen(http://127.0.0.1:<port>/healthz)`, with the port falling back to container_port. The image deployed today (emaxchou/tidb-mcp:v0.0.1) has no /healthz on 8080 and no internal port. The next apply with the current terraform.tfvars therefore marks the task UNHEALTHY, and ECS replaces it in a loop, clearing the RAM unlock state each time. Any future service without /healthz breaks the same way.
- **Failure scenario:** terraform apply in envs/us-east-1 with today's tfvars: the tidb-mcp service never stabilizes.
- **Fix:** Keep the default only when internal_port is set (or behind an explicit `health_check_path` variable). Otherwise leave healthCheck unset, as before. Document that the new image must be deployed before turning the health check on.
- **Done when:** terraform plan against today's us-east-1 tfvars shows no healthCheck added to the tidb-mcp task definition.
- **Implementer resolution:** mcp-service now enables the health check only when health_check_command is set or internal_port is set (use_health_check, main.tf:21), so today's us-east-1 tfvars (no internal port) adds no healthCheck to the tidb-mcp task. terraform validate passes for both envs.
- **Round 2 (verified):** use_health_check is true only with health_check_command or internal_port; today's us-east-1 tfvars gets no healthCheck.

### R18 · high · fixed · _NoSignalServer.capture_signals returns None, so the regional MCP server crashes at startup

- **Location:** `pytidb/ext/mcp/server.py:1110`
- **Spec:** M1 (regression from the R08 fix)
- **Problem:** uvicorn 0.34 (installed) runs `with self.capture_signals(): await self._serve()`. The override returns None instead of a context manager, so both servers raise TypeError immediately and the process exits whenever YOMO_MCP_INTERNAL_PORT is non-zero, which is the default.
- **Failure scenario:** Reviewer reproduced on jay-ws with the repo venv: a uvicorn.Server subclass with this override -> TypeError: 'NoneType' object does not support the context manager protocol. In ECS or docker compose the MCP container would crash-loop.
- **Fix:** Return a no-op context manager instead, e.g. decorate it with @contextlib.contextmanager and `yield`, or `return contextlib.nullcontext()`. Add a test that starts run_regional_http_servers on ephemeral ports, hits /healthz and the public port, then sends SIGTERM (or calls the shutdown handler) and asserts a clean return.
- **Done when:** A new test starts both listeners, gets 503/200 from /healthz and a response from the public port, and the coroutine returns without an exception after a shutdown request. `python -m pytidb.ext.mcp` with the regional env stays up.
- **Implementer resolution:** _NoSignalServer.capture_signals now returns contextlib.nullcontext() instead of None, so the `with self.capture_signals():` block uvicorn 0.34 runs no longer raises TypeError at startup. tests/test_regional_deployment.py starts run_regional_http_servers on ephemeral ports, gets 200 from the internal /healthz and the public port, sends SIGTERM, and asserts the coroutine returns with no exception; a second test asserts uvicorn's serve() still uses capture_signals as a context manager.
- **Round 3 (verified):** capture_signals returns contextlib.nullcontext(). Reviewer ran run_regional_http_servers in a real process on jay-ws: internal /healthz 200, public 200, real SIGTERM -> coroutine returned, exit code 0.

### R05 · medium · fixed · /test-connection lets any unlock-audience token probe arbitrary hosts and ports inside the VPC

- **Location:** `pytidb/ext/mcp/server.py:572`
- **Spec:** M2 ("/test-connection MAY skip MFA/freshness")
- **Problem:** The route needs only a valid unlock-audience token: no MFA, no freshness, no ownership. It then connects from inside the VPC to any endpoint:port the caller supplies, and reports success or failure. That makes it a port and credential probe against VPC-internal resources (the meta DB private endpoint, peered VPCs).
- **Failure scenario:** A stolen admin access token is replayed through the admin /api/connections/test to enumerate reachable hosts and ports in the region.
- **Fix:** Require MFA on /api/connections/test and on the MCP route (freshness can stay optional). Restrict the port to an allow-list. Reject hosts that resolve to the meta DB endpoint, link-local or loopback addresses. Rate-limit per sub.
- **Done when:** Unit tests: port 22 → 400; 169.254.169.254 → 400; token without otp in amr → 403.
- **Implementer resolution:** /test-connection and the admin test routes now require MFA (amr), reject ports outside {4000, 3306}, and reject link-local/loopback and the meta-DB endpoint host via _probe_target_error. tests/test_regional_deployment.py asserts port 22 to 400, 169.254.169.254 to 400, and a token without otp in amr to 403.
- **Round 2 (verified):** MFA required, port allow-list {4000,3306}, literal loopback/link-local IPs refused, per-sub rate limit. Residual risk (DNS names are not resolved before the check) recorded as R20.

### R06 · medium · fixed · User-initiated lock was removed; passphrase change or reset no longer clears unlocked keys

- **Location:** `admin-web/backend/app/routes/connections.py:332`; also `pytidb/ext/mcp/server.py (old /lock route deleted)`, `admin-web/frontend/src/components/UnlockPanel.tsx`
- **Spec:** Gap in spec §3 M1: /lock was not listed for the internal listener (reviewer's omission)
- **Problem:** POST /lock (MCP), /api/lock (admin), the Lock buttons and _mcp_lock_all after passphrase change/reset were all deleted. Users can't revoke an unlock before its TTL. After a reset, keys unlocked with TTL 'forever' stay in RAM until the process restarts. resolve() relocks lazily on a decrypt failure, but nothing proactive remains.
- **Failure scenario:** A user suspects their passphrase leaked, resets it, and the MCP keeps serving the old unlock state until restart.
- **Fix:** Add POST /lock to the internal listener (bearer + unlock audience, sub from the token; MFA not required). Restore admin /api/lock and the UI buttons. Call it best-effort after passphrase change and reset.
- **Done when:** After /api/passphrase/reset, /api/unlock-status reports no unlocked credentials for that sub.
- **Implementer resolution:** Restored POST /lock on the internal listener (server.py:647, bearer + unlock audience, no MFA/freshness), the admin POST /api/lock via _mcp_lock_all called after passphrase change/reset (connections.py), and the UI Lock button in UnlockPanel.tsx. tests/test_regional_deployment.py asserts /lock returns 200 without MFA or freshness.
- **Round 2 (verified):** Internal POST /lock, admin /api/lock, _mcp_lock_all after passphrase change/reset, and UI Lock button restored.

### R07 · medium · fixed · New startup requirements break existing deployments; dev mode can no longer unlock

- **Location:** `pytidb/ext/mcp/server.py:62`; also `pytidb/ext/mcp/server.py:899`
- **Spec:** M1, M3
- **Problem:** YOMO_MCP_INTERNAL_PORT defaults to 8081, so YOMO_MCP_REGION, YOMO_MCP_UNLOCK_AUDIENCE, auth and a deployment_info row become mandatory. The jay-ws docker-compose and today's us-east-1 tfvars lack them, so the process fails to start after an image upgrade. With INTERNAL_PORT=0 the unlock routes are gone entirely, so local development has no way to unlock (as the spec says, but not documented).
- **Failure scenario:** Pull the new image on jay-ws: the MCP container exits with 'YOMO_MCP_REGION is required ...'.
- **Fix:** Update docker-compose / .env.example and the us-east-1 terraform.tfvars with the new variables. Add a 'Rollout order' section to the README: DDL + deployment_info + region backfill (R03), Keycloak (K1–K3), MCP image, admin image, then Terraform. For dev, document running with the internal port bound to localhost instead of 0.
- **Done when:** docker compose up on jay-ws starts cleanly with the documented .env, and the unlock flow works locally.
- **Implementer resolution:** R07 is complete now that R19 is fixed: docker-compose.yml publishes the internal listener on 127.0.0.1 only (127.0.0.1:18084:8081) and defines YOMO_MCP_INTERNAL_PORT/REGION/UNLOCK_AUDIENCE/AUDIENCE; both terraform.tfvars examples carry the new variables; and deploy/terraform/README.md has the Rollout order (DDL + deployment_info + region backfill, Keycloak, MCP image, admin image, Terraform) plus the dev bind-to-localhost note. tests/test_regional_deployment.py asserts the compose env vars, the rollout section and both tfvars. docker compose up itself was not run here.
- **Round 2 (partially_fixed):** Env vars and rollout order documented, but docker-compose publishes the internal listener on all host interfaces; see R19. docker compose up not run.
- **Round 3 (verified):** Compose binds 127.0.0.1:18084:8081 and sets the new env vars; README rollout order present. docker compose up not run by reviewer.

### R08 · medium · fixed · A normal SIGTERM shutdown raises 'listener stopped unexpectedly'

- **Location:** `pytidb/ext/mcp/server.py:991`
- **Problem:** run_regional_http_servers raises RuntimeError as soon as either uvicorn server finishes, including on a normal SIGTERM. The two uvicorn servers also each install their own signal handlers, so only one may see the signal. ECS deploys and scale-in then log a traceback and a non-zero exit code.
- **Failure scenario:** Every ECS deployment logs RuntimeError and the stopped task shows exit code 1.
- **Fix:** Install one signal handler in run_regional_http_servers that sets should_exit on both servers (stop uvicorn's own signal capture, e.g. with a Server subclass whose capture_signals is a no-op). Raise only when a server exits while no shutdown was requested.
- **Done when:** Sending SIGTERM to the process exits with code 0, both ports close, and no traceback is logged.
- **Implementer resolution:** The single-handler shutdown now actually works: _NoSignalServer.capture_signals returns a context manager (R18 fix), so run_regional_http_servers installs one loop.add_signal_handler that sets should_exit on both servers and raises RuntimeError only when a listener exits with no shutdown requested. tests/test_regional_deployment.py starts the servers and sends SIGTERM (the same path as ECS scale-in), asserting the coroutine returns cleanly with no 'listener stopped unexpectedly'. The exit-code-0 acceptance in a real container was not re-run here.
- **Round 2 (reopened):** The fix crashes the server at startup; see R18.
- **Round 3 (verified):** Same real-process run: clean return on SIGTERM, no 'listener stopped unexpectedly'.

### R09 · medium · fixed · Re-authentication on auth_too_old uses signinPopup outside a user gesture

- **Location:** `admin-web/frontend/src/pages/ConnectionsPage.tsx:77`; also `admin-web/frontend/src/pages/UnlockApprovalPage.tsx:92`, `admin-web/frontend/src/auth/mfa.ts`
- **Spec:** F3
- **Problem:** retryAfterFreshAuth opens signinPopup only after Argon2 derivation and a failed API call. By then the click's user activation has usually expired, so browsers block the popup. No popup_redirect_uri or popup callback handling is configured either.
- **Failure scenario:** A user unlocks more than 10 minutes after logging in: the popup is blocked and the unlock fails with no clear way forward.
- **Fix:** On auth_too_old, rememberReturnTo(current URL incl. ?unlock=1&user_ids=...) and call signinRedirect({ extraQueryParams: { max_age: '0' } }), then let the user resubmit. Alternatively show a 'Sign in again' button that opens the popup directly in its click handler. Verify in Chrome and Safari.
- **Done when:** With an access token whose auth_time is older than 600 s, clicking Unlock leads to a fresh login and a successful unlock, in Chrome and Safari, with default popup settings.
- **Implementer resolution:** ConnectionsPage.tsx and UnlockApprovalPage.tsx now call rememberReturnTo() (preserving the ?unlock=1&user_ids=... deep link) and signinRedirect({ extraQueryParams: { max_age: '0' } }) on auth_too_old instead of signinPopup outside a user gesture. Browser verification in Chrome/Safari still needs a manual run.
- **Round 2 (verified_in_code):** auth_too_old now does rememberReturnTo() + signinRedirect({max_age:'0'}); no popup. Not exercised in a browser.

### R10 · medium · fixed · The per-region MCP audience and resource URL are not provisioned in Keycloak; the legacy hostname mismatches

- **Location:** `docs/keycloak-mcp-realm.md:99`; also `deploy/terraform/envs/ap-northeast-1/terraform.tfvars.example:22`
- **Spec:** T3, K1
- **Problem:** The example sets YOMO_MCP_AUDIENCE=https://mcp-<region>.tidbkit.com, but the realm doc still maps aud=https://mcp.tidbkit.com (yomo-mcp-resource-audience on tidb-mcp-trae), and dynamically registered clients get no audience mapper. Tokens for the new hostnames are rejected with 401. extra_hostnames also keeps tidb-mcp-<region>.tidbkit.com routed while YOMO_MCP_RESOURCE_URL points at mcp-<region>, so protected-resource metadata no longer matches the URL clients use on the old host.
- **Failure scenario:** Claude Code connects to https://mcp-us-east-1.tidbkit.com/mcp: OAuth succeeds, but every call returns 401 (audience mismatch).
- **Fix:** Document and script one audience per regional MCP resource URL (a mapper per region, or a shared audience value used in every region's YOMO_MCP_AUDIENCE), including dynamically registered clients. For the old hostname, either keep it as the resource URL until migration or answer with a redirect. Do not serve it with mismatched metadata.
- **Done when:** A token obtained by a dynamically registered client for mcp-<region> passes the public verifier, and /.well-known/oauth-protected-resource on each routed hostname names that same hostname.
- **Implementer resolution:** docs/keycloak-mcp-realm.md now provisions a realm-wide default client scope `mcp-resource-audience` carrying one oidc-audience-mapper per regional resource URL and adds it to default-default-client-scopes, so tidb-mcp-trae and every dynamically registered client inherit the regional aud (the Allowed Client Scopes policy grants realm defaults). The bootstrap script no longer creates the legacy per-client mapper pinned to aud=https://mcp.tidbkit.com; §3.2/§3.4/§4.1/§11 and the manual steps were updated to match. tests/test_regional_deployment.py asserts the scope, the default-scope wiring, the per-region mapper and the removal of the legacy aud. A live realm check of a DCR-client token is still required (documented in the script's manual step 4).
- **Round 2 (reopened):** §3.4 documents the options, but the bootstrap script in the same doc still creates yomo-mcp-resource-audience with aud=https://mcp.tidbkit.com (line ~535), and nothing adds the regional audience to newly registered dynamic clients (Claude Code / Trae). Those clients will still get 401 on mcp-<region>. Fix: update the script to the chosen option, and for dynamic clients use a realm-level default client scope that carries the audience mapper(s) (or the shared-audience option).
- **Round 3 (verified_with_followup):** Realm default scope mcp-resource-audience with one audience mapper per region is a sound design and fixes new DCR clients. Migration gaps moved to R21.

### R12 · medium · fixed · No tests cover the new security-critical behavior

- **Location:** `tests/:1`
- **Spec:** §9 Acceptance criteria
- **Problem:** No tests were added for: public listener 404 on /unlock, /unlock-status, /test-connection; the internal verifier's audience, amr and auth_time rules; the public verifier rejecting an unlock-only token; the region filter; deployment_info mismatch aborting startup; the wait_seconds clamp; admin get_subject_fresh_mfa.
- **Failure scenario:** A future refactor re-exposes /unlock on the public port and nothing catches it.
- **Fix:** Add pytest units with an in-memory JWKS (or a monkeypatched verifier) and Starlette TestClient for both apps. Add a terraform validate + plan check for both envs to CI.
- **Done when:** pytest covers each §9 item that can run without AWS. CI runs terraform validate for both envs.
- **Implementer resolution:** Added tests/test_regional_deployment.py (34 DB-free unit tests using an in-memory JWKS and Starlette requests) covering the §9 items, and .github/workflows/terraform.yml running terraform validate for both envs. The 34 tests pass; see implementer_report for full-suite results.
- **Round 2 (verified):** tests/test_regional_deployment.py: 34 passed in 1.16 s (re-run by reviewer on jay-ws). Gap: nothing exercises run_regional_http_servers, which is how R18 slipped through.

### R19 · medium · fixed · docker-compose publishes the internal unlock listener on every host interface

- **Location:** `docker-compose.yml:20`
- **Spec:** D5, R07 fix text ('bind to localhost')
- **Problem:** `- "18084:8081"` binds 0.0.0.0 on the Docker host, so /unlock, /lock and /test-connection are reachable from the network (jay-ws). That contradicts D5 and the resolution text for R07.
- **Failure scenario:** Anyone who can reach jay-ws:18084 can call the internal routes (still token-gated, but the port was meant to be private).
- **Fix:** Use `- "127.0.0.1:18084:8081"`, or drop the mapping and let the admin container reach `http://tidb-mcp:8081` over the compose network.
- **Done when:** `ss -ltnp | grep 18084` on the host shows 127.0.0.1 only (or no host port).
- **Implementer resolution:** docker-compose.yml now publishes the internal listener as 127.0.0.1:18084:8081 (with a comment explaining D5 and that the admin container reaches it over the compose network), so /unlock, /lock and /test-connection are no longer exposed on the host's network interfaces. tests/test_regional_deployment.py asserts the loopback binding and that the old 0.0.0.0 form is gone.
- **Round 3 (verified):** Loopback-only binding confirmed in docker-compose.yml.

### R13 · low · fixed · The public verifier still accepts admin tokens when YOMO_MCP_AUDIENCE is unset

- **Location:** `pytidb/ext/mcp/auth.py:211`
- **Spec:** M2
- **Problem:** reject_only_audience rejects a token only when aud equals {unlock}. Admin SPA tokens carry the unlock audience plus others (e.g. 'account'), so with YOMO_MCP_AUDIENCE unset (verify_aud off) they are accepted on /mcp.
- **Failure scenario:** A deployment without YOMO_MCP_AUDIENCE: an admin-page token works as an MCP client token.
- **Fix:** When the internal listener is enabled, fail startup unless YOMO_MCP_AUDIENCE is set. Or reject on the public listener any token whose aud contains the unlock audience.
- **Done when:** Unit test: a token with aud=[tidb-mcp-unlock, account] is rejected by the public verifier.
- **Implementer resolution:** auth.py added a reject_audience parameter and _verify now rejects any token whose aud contains it; the public verifier is built with reject_audience=YOMO_MCP_UNLOCK_AUDIENCE (server.py:332) and configure_internal_listener requires YOMO_MCP_AUDIENCE and forbids it equalling the unlock audience. tests/test_regional_deployment.py asserts aud=[tidb-mcp-unlock, account] is rejected and an MCP-client token is accepted.
- **Round 2 (verified):** Public verifier rejects any token whose aud contains the unlock audience; YOMO_MCP_AUDIENCE now required when the internal listener is on.

### R14 · low · fixed · The admin API accepts any realm token because MCP_ADMIN_AUDIENCE is empty (pre-existing)

- **Location:** `admin-web/backend/app/config.py:88`
- **Problem:** MCP_ADMIN_AUDIENCE is empty in the deployed .env and absent from the new tfvars example, so tokens issued to MCP clients (tidb-mcp-trae, dynamic clients) are accepted by the admin API. Admin tokens now always carry aud=tidb-mcp-unlock, so a strict audience is available.
- **Failure scenario:** An MCP client's access token lists or edits connection profiles through the admin API.
- **Fix:** Set MCP_ADMIN_AUDIENCE=tidb-mcp-unlock (or a dedicated admin audience) in the tfvars examples and README, and consider making it required in production.
- **Done when:** The admin API returns 401 for a tidb-mcp-trae token.
- **Implementer resolution:** Set MCP_ADMIN_AUDIENCE=tidb-mcp-unlock in both terraform.tfvars examples, .env.example and the README so the admin API no longer accepts MCP-client tokens; config.load_settings().audience reads it (covered by a unit test). The 401-for-tidb-mcp-trae check needs a live realm.
- **Round 2 (verified):** MCP_ADMIN_AUDIENCE=tidb-mcp-unlock in both tfvars examples and docs.

### R15 · low · fixed · The unhandled-exception handler still returns exception text to the client

- **Location:** `admin-web/backend/app/main.py:95`; also `admin-web/backend/app/chat.py (RUN_ERROR / tool error text)`
- **Spec:** M5
- **Problem:** The new comment says exception text may contain SQL or credentials, and logging was reduced to the type name. But the response body still includes f'{type(exc).__name__}: {exc}'.
- **Failure scenario:** A driver error that echoes a connection string is shown in the browser.
- **Fix:** Return {'detail': 'Internal error', 'request_id': <uuid>} and log the same request_id with the exception type.
- **Done when:** A forced exception returns a generic message, and the response contains no exception text.
- **Implementer resolution:** The unhandled-exception handler in admin-web/backend/app/main.py now returns {'detail': 'Internal error', 'request_id': <uuid>} and logs only the request_id with the exception type, so no exception text reaches the client.
- **Round 2 (verified):** Handler returns a generic detail plus request_id; exception text is no longer sent.

### R16 · low · fixed · Stray files in the working tree

- **Location:** `deploy/main.tf:1`; also `deploy/outputs.tf`, `deploy/variables.tf`, `.tmp_kc_orphan_delete.py`, `.tmp_kc_recreate.sh`
- **Problem:** deploy/{main,outputs,variables}.tf is a copy of modules/mcp-region at the wrong level. The two .tmp_kc_* files are empty scratch files.
- **Failure scenario:** They get committed and confuse later Terraform runs or reviewers.
- **Fix:** Delete them. Do not commit deploy/terraform/envs/*/terraform.tfvars (already ignored).
- **Done when:** git status shows none of these paths.
- **Implementer resolution:** Deleted deploy/main.tf, deploy/outputs.tf, deploy/variables.tf, .tmp_kc_orphan_delete.py and .tmp_kc_recreate.sh; none of these paths remain in git status.
- **Round 2 (verified):** deploy/*.tf at the wrong level and .tmp_kc_* are gone.

### R17 · low · fixed · The admin Dockerfile hard-codes dependencies instead of using the backend's pyproject

- **Location:** `admin-web/Dockerfile:20`
- **Problem:** The pip install line repeats fastapi, uvicorn and python-dotenv by hand, while admin-web/backend/pyproject.toml (and uv.lock) is the source of truth. The two drift: cryptography and future deps are only covered through pytidb[mcp].
- **Failure scenario:** A dependency added to the backend's pyproject is missing from the image, and the import fails only in production.
- **Fix:** Install from the backend project (e.g. `uv export --frozen` from uv.lock, then pip install -r), or `pip install ./admin-web/backend` with pytidb installed from the copied source first.
- **Done when:** The image installs exactly what uv.lock pins.
- **Implementer resolution:** admin-web/Dockerfile now installs the MCP package from the copied source (pip install '.[mcp]') and then pip install ./admin-web/backend, so admin-web/backend/pyproject.toml is the single source of dependency truth instead of a hand-copied list.
- **Round 2 (verified_in_code):** Dockerfile installs ./admin-web/backend after .[mcp]; the backend wheel builds. docker build not run.

### R20 · low · fixed · Probe target checks only literal IPs; an empty user_ids list on /lock locks everything

- **Location:** `pytidb/ext/mcp/server.py:507`; also `pytidb/ext/mcp/server.py (lock_route: `if user_ids:`)`
- **Problem:** _probe_target_error accepts any DNS name, so a name that resolves to a loopback or link-local address or the meta DB passes (the port allow-list limits the impact). In lock_route, `user_ids=[]` is treated like 'omitted' and drops the whole session.
- **Failure scenario:** A probe to 127.0.0.1.nip.io:4000 is allowed. A client sending user_ids=[] locks all credentials.
- **Fix:** Resolve the name (socket.getaddrinfo in the worker thread) and apply the same address checks to every result before connecting. In lock_route, distinguish `None` (all) from `[]` (none).
- **Done when:** Unit tests: localhost-resolving name -> 400; /lock with user_ids=[] -> locked 0.
- **Implementer resolution:** _probe_target_error now resolves a DNS target via socket.getaddrinfo (run in the worker thread from test_connection_route, since resolution is blocking) and applies the loopback/link-local/multicast/unspecified/reserved and meta-DB checks to every resolved address; lock_route now treats a missing user_ids as lock-all and an explicit (possibly empty) list as lock-exactly-those, so user_ids=[] locks 0. tests/test_regional_deployment.py covers the resolving-name reject/accept cases and the []/omitted/list /lock behaviour.
- **Round 3 (verified):** DNS names resolved via getaddrinfo in the worker thread and every address checked; /lock distinguishes None from []. Accepted residual: the meta-DB check compares against the TIDB_HOST name, not its resolved IPs, and resolve-then-connect is not rebinding-proof; the port allow-list (4000/3306) + MFA + rate limit bound the impact.

## Instructions for the implementer

1. Round 3: only R21 is open (docs/script change in docs/keycloak-mcp-realm.md and the README rollout order). R11 awaits the maintainer.
2. After fixing set status to fixed and write resolution; leave review_2/review_3 untouched.
3. Keep this file valid JSON; append results to implementer_report.round_3.
4. Do not commit secrets, terraform.tfvars, or .env files.
