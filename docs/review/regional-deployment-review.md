# Review: regional deployment implementation

- Spec: [`docs/design/regional-deployment.md`](../design/regional-deployment.md); base commit `6913692`
- Verdict: **approved** (round 6, 2026-12-16)
- Machine-readable source: [`regional-deployment-review.json`](regional-deployment-review.json). **The JSON file is authoritative**; this page is generated from it.

## Round history

- **Round 2** (changes_requested): 13 of 16 claimed fixes verified (2 only in code: R09 browser, R17 docker build). Reopened: R08 (its fix causes new blocker R18), R10 (script and dynamic clients still use the old audience), R07 partly (R19). New: R18 high, R19 medium, R20 low. Reviewer re-ran tests/test_regional_deployment.py: 34 passed.
- **Round 3** (approved_with_followups): All six round-2 findings verified. R18/R08 confirmed with a real process and real SIGTERM (exit 0). Reviewer re-ran tests/test_regional_deployment.py (45 passed) and terraform fmt/validate for both envs (clean). Code is ready; one medium rollout gap remains in the Keycloak migration (R21), and R11 is the maintainer's decision.
- **Round 4** (changes_requested): Findings from the live us-east-1 rollout (tidb-mcp v0.0.2, mcp-admin v0.0.1, new us-east-1 Starter meta DB over PrivateLink). Reviewer fixed two blockers in the working tree (R22 TLS host pattern, R28 endpoint subnet AZ). Open: R23 /unlock-status freshness, R25 login loop, R26 cloudflared Service Connect redeploy, R27 tfvars examples and placeholder validation, R24 error reporting, and R21 rewritten for the shared-audience / fixed-client / no-DCR Keycloak design. R11 resolved by the split commits.
- **Round 5** (changes_requested): Round-4 fixes checked: R23, R24, R27, R21 verified; R25 verified with follow-up R30. R26 reopened: the ECS triggers do not redeploy without force_new_deployment = true, and the redeploy is not ordered after the new service. New low findings: R30 (guard has no re-sign-in path, chat/passphrase bypass it), R31 (ruff format), R32 (doc/example accuracy). Reviewer re-ran: 56 tests pass, ruff check clean, ruff format fails on 1 file, tsc clean, terraform fmt/validate clean for both envs.
- **Round 6** (approved): R26, R30, R31, R32 verified. R33 (address change): the R26 restructure changes the state addresses of cloudflared and mcp-admin without moved blocks, so the next apply would destroy and recreate them (confirmed against the live us-east-1 state); maintainer chose a one-time state migration instead of moved blocks (wont_fix in code). Reviewer re-ran: 59 tests pass, ruff check/format clean, tsc clean, terraform fmt/validate clean for both envs.

| ID | Severity | Status | Latest review | Title |
|---|---|---|---|---|
| R01 | high | fixed | verified | TIDB_HOST is overwritten with the VPC endpoint DNS name, which disables TLS to TiDB Cloud |
| R02 | high | fixed | verified | Blocking DB calls inside async internal routes freeze the whole process, public MCP included |
| R03 | high | fixed | verified | Existing connections get region='' and vanish from MCP and admin once the region filter is on |
| R04 | high | fixed | verified | The default container health check now applies to every service and will kill the live us-east-1 MCP task |
| R18 | high | fixed | verified | _NoSignalServer.capture_signals returns None, so the regional MCP server crashes at startup |
| R22 | high | fixed | verified | TLS not enabled for TiDB Cloud Starter private endpoint host (gateway01-privatelink.<region>...) |
| R33 | high | wont_fix | wont_fix_by_decision | R26 restructure moves live resources to new addresses with no moved blocks: next apply destroys and recreates mcp-admin and cloudflared |
| R05 | medium | fixed | verified | /test-connection lets any unlock-audience token probe arbitrary hosts and ports inside the VPC |
| R06 | medium | fixed | verified | User-initiated lock was removed; passphrase change or reset no longer clears unlocked keys |
| R07 | medium | fixed | verified | New startup requirements break existing deployments; dev mode can no longer unlock |
| R08 | medium | fixed | verified | A normal SIGTERM shutdown raises 'listener stopped unexpectedly' |
| R09 | medium | fixed | verified_in_code | Re-authentication on auth_too_old uses signinPopup outside a user gesture |
| R10 | medium | fixed | verified_with_followup | The per-region MCP audience and resource URL are not provisioned in Keycloak; the legacy hostname mismatches |
| R11 | medium | resolved | resolved | An unrelated API-keys feature is mixed into the regional change |
| R12 | medium | fixed | verified | No tests cover the new security-critical behavior |
| R19 | medium | fixed | verified | docker-compose publishes the internal unlock listener on every host interface |
| R21 | medium | fixed | verified_with_followup | Keycloak doc/script still describe per-region audiences and DCR; realm now uses one shared audience and fixed clients |
| R23 | medium | fixed | verified | /unlock-status requires a fresh login (auth_time <= 600 s) although it is read-only |
| R25 | medium | fixed | verified_with_followup | Admin SPA loops silently through Keycloak on a persistent 401 |
| R26 | medium | fixed | verified_with_followup | cloudflared cannot resolve services added after its tasks started (Service Connect) |
| R27 | medium | fixed | verified | tfvars examples are wrong for Starter and a placeholder image tag deployed caused an outage |
| R28 | medium | fixed | verified | Meta DB endpoint fails when the TiDB endpoint service is not offered in the VPC's AZs |
| R13 | low | fixed | verified | The public verifier still accepts admin tokens when YOMO_MCP_AUDIENCE is unset |
| R14 | low | fixed | verified | The admin API accepts any realm token because MCP_ADMIN_AUDIENCE is empty (pre-existing) |
| R15 | low | fixed | verified | The unhandled-exception handler still returns exception text to the client |
| R16 | low | fixed | verified | Stray files in the working tree |
| R17 | low | fixed | verified_in_code | The admin Dockerfile hard-codes dependencies instead of using the backend's pyproject |
| R20 | low | fixed | verified | Probe target checks only literal IPs; an empty user_ids list on /lock locks everything |
| R24 | low | fixed | verified | Admin reports every /unlock-status failure as 'MCP server could not be reached' |
| R30 | low | fixed | verified | R25 guard: no way to sign in again after the Keycloak fix; chat and passphrase 401s bypass the guard |
| R31 | low | fixed | verified | ruff format --check fails on tests/test_regional_deployment.py |
| R32 | low | fixed | verified | Keycloak inventory and tfvars examples differ in small ways from the live setup |

### R01 · high · fixed · TIDB_HOST is overwritten with the VPC endpoint DNS name, which disables TLS to TiDB Cloud

- **Location:** `deploy/terraform/envs/us-east-1/main.tf:122`; also `deploy/terraform/envs/ap-northeast-1/main.tf:122`, `deploy/terraform/modules/mcp-network/outputs.tf:29`
- **Spec:** T4, A4
- **Problem:** For services with meta_db_client = true, TIDB_HOST is set to aws_vpc_endpoint.dns_entry[0].dns_name (vpce-xxxx.vpce-svc-xxxx.<region>.vpce.amazonaws.com). pytidb only turns on TLS when the host matches TIDB_SERVERLESS_HOST_PATTERN (gateway01.*.tidbcloud.com, pytidb/utils.py:14 and :71). TiDB Cloud Starter requires TLS, and its certificate would not match the vpce name anyway. The value also silently replaces any TIDB_HOST the operator set.
- **Failure scenario:** Set meta_db_endpoint_service_name and apply: the MCP and admin tasks connect to the vpce name without TLS, TiDB Cloud rejects the connection, and both services fail at startup.
- **Fix:** Do not inject TIDB_HOST from the endpoint. Require the operator to set TIDB_HOST to the TiDB Cloud private hostname shown in the console (e.g. gateway01.privatelink.<region>.prod.aws.tidbcloud.com), with private_dns_enabled = true. Keep meta_db_endpoint_dns only as a diagnostic output, and document this in README step 3.
- **Done when:** terraform plan shows the TIDB_HOST from tfvars unchanged. With the endpoint in place, the MCP task connects to the meta DB over TLS (SELECT CONNECTION_ID() works through the private endpoint).
- **Resolution:** Removed the VPC-endpoint TIDB_HOST injection from both envs' main.tf (see the comment at us-east-1/main.tf:119); TIDB_HOST now comes from tfvars unchanged and meta_db_endpoint_dns is a diagnostic-only output, documented in the terraform README step 3. terraform validate passes for both envs and no TIDB_HOST override remains in the plan.
- **Round 2 (verified):** TIDB_HOST injection removed in both envs; tfvars examples use gateway01.privatelink.<region>... which matches TIDB_SERVERLESS_HOST_PATTERN, so TLS is on.

### R02 · high · fixed · Blocking DB calls inside async internal routes freeze the whole process, public MCP included

- **Location:** `pytidb/ext/mcp/server.py:572`; also `pytidb/ext/mcp/server.py:610`, `pytidb/ext/mcp/server.py (unlock_route: connect_meta_client / meta.unlock)`
- **Spec:** M1
- **Problem:** test_connection_route and unlock_route are `async def` but call the synchronous TiDBClient.connect / connect_meta_client / MetaStore.unlock directly. The public and internal uvicorn servers share one event loop (run_regional_http_servers), so every in-flight /mcp request stalls until the call returns. /test-connection takes any caller-supplied host and port and sets no connect timeout. An unreachable host holds the loop for the driver's full TCP timeout.
- **Failure scenario:** An admin user tests a connection to a firewalled endpoint: for 10 s or more, all MCP tool calls and unlock polling in that region hang.
- **Fix:** Run the blocking work in a worker thread (await anyio.to_thread.run_sync(...)) for /unlock, /test-connection and the meta store calls. Pass an explicit connect timeout (e.g. 5 s) to the probe. Optionally limit probe ports to the TiDB/MySQL ports you support (4000, 3306).
- **Done when:** A test that calls /test-connection against a blackholed address while concurrently calling a fast route (e.g. /healthz) shows /healthz still answering within 100 ms.
- **Resolution:** The blocking driver work now runs via anyio.to_thread.run_sync in unlock_route, lock_route and test_connection_route (server.py:457/611/751), the probe uses an explicit 5 s connect timeout (TEST_CONNECTION_CONNECT_TIMEOUT) and ports are limited to {4000, 3306} (server.py:74). tests/test_regional_deployment.py asserts the port allow-list and the _probe_target_error reject/accept cases; the concurrent healthz latency check needs a container run.
- **Round 2 (verified):** unlock/lock/test-connection run the driver via anyio.to_thread.run_sync; probe passes connect_args connect_timeout=5 (accepted by TiDBClient.connect -> create_engine). Concurrency latency not measured.

### R03 · high · fixed · Existing connections get region='' and vanish from MCP and admin once the region filter is on

- **Location:** `docs/ddl/yomo_mcp_meta.sql:58`; also `pytidb/ext/mcp/store.py (every region_clause)`
- **Spec:** §6 Migration (ap-northeast-1 keeps its meta DB)
- **Problem:** The upgrade note adds connections.region with DEFAULT '' and is_public 0. Every MetaStore query now adds `AND (region = :region OR is_public = 1)`, so the pre-existing rows in the Tokyo meta DB match nothing. list_db_info, unlock, resolve and the admin key list all come back empty, and nothing in the change or docs backfills the column.
- **Failure scenario:** Upgrade Tokyo in place as the spec's migration table says: users see no connections and cannot unlock.
- **Fix:** Add the backfill to the DDL upgrade note and the README rollout: `UPDATE connections SET region = '<region>' WHERE region = '';` (run once per regional DB, after inserting deployment_info). Optionally make startup log a warning with the count of rows where region = ''.
- **Done when:** After running the documented upgrade on a copy of the Tokyo meta DB, list_db_info returns the same profiles as before the upgrade.
- **Resolution:** Added the backfill to the DDL upgrade note (docs/ddl/yomo_mcp_meta.sql:166, UPDATE connections SET region = '<region>' WHERE region = '') and to the README rollout order; MetaStore keeps the (region = :region OR is_public = 1) filter, covered by the region-clause unit test in tests/test_regional_deployment.py.
- **Round 2 (verified):** Backfill UPDATE documented in the DDL upgrade note and README rollout.

### R04 · high · fixed · The default container health check now applies to every service and will kill the live us-east-1 MCP task

- **Location:** `deploy/terraform/modules/mcp-service/main.tf:16`; also `deploy/terraform/modules/mcp-service/main.tf:171`
- **Spec:** T1 ("Health check: when set ...")
- **Problem:** health_check_command used to be opt-in. Now every service gets `python -c urlopen(http://127.0.0.1:<port>/healthz)`, with the port falling back to container_port. The image deployed today (emaxchou/tidb-mcp:v0.0.1) has no /healthz on 8080 and no internal port. The next apply with the current terraform.tfvars therefore marks the task UNHEALTHY, and ECS replaces it in a loop, clearing the RAM unlock state each time. Any future service without /healthz breaks the same way.
- **Failure scenario:** terraform apply in envs/us-east-1 with today's tfvars: the tidb-mcp service never stabilizes.
- **Fix:** Keep the default only when internal_port is set (or behind an explicit `health_check_path` variable). Otherwise leave healthCheck unset, as before. Document that the new image must be deployed before turning the health check on.
- **Done when:** terraform plan against today's us-east-1 tfvars shows no healthCheck added to the tidb-mcp task definition.
- **Resolution:** mcp-service now enables the health check only when health_check_command is set or internal_port is set (use_health_check, main.tf:21), so today's us-east-1 tfvars (no internal port) adds no healthCheck to the tidb-mcp task. terraform validate passes for both envs.
- **Round 2 (verified):** use_health_check is true only with health_check_command or internal_port; today's us-east-1 tfvars gets no healthCheck.

### R18 · high · fixed · _NoSignalServer.capture_signals returns None, so the regional MCP server crashes at startup

- **Location:** `pytidb/ext/mcp/server.py:1110`
- **Spec:** M1 (regression from the R08 fix)
- **Problem:** uvicorn 0.34 (installed) runs `with self.capture_signals(): await self._serve()`. The override returns None instead of a context manager, so both servers raise TypeError immediately and the process exits whenever YOMO_MCP_INTERNAL_PORT is non-zero, which is the default.
- **Failure scenario:** Reviewer reproduced on jay-ws with the repo venv: a uvicorn.Server subclass with this override -> TypeError: 'NoneType' object does not support the context manager protocol. In ECS or docker compose the MCP container would crash-loop.
- **Fix:** Return a no-op context manager instead, e.g. decorate it with @contextlib.contextmanager and `yield`, or `return contextlib.nullcontext()`. Add a test that starts run_regional_http_servers on ephemeral ports, hits /healthz and the public port, then sends SIGTERM (or calls the shutdown handler) and asserts a clean return.
- **Done when:** A new test starts both listeners, gets 503/200 from /healthz and a response from the public port, and the coroutine returns without an exception after a shutdown request. `python -m pytidb.ext.mcp` with the regional env stays up.
- **Resolution:** _NoSignalServer.capture_signals now returns contextlib.nullcontext() instead of None, so the `with self.capture_signals():` block uvicorn 0.34 runs no longer raises TypeError at startup. tests/test_regional_deployment.py starts run_regional_http_servers on ephemeral ports, gets 200 from the internal /healthz and the public port, sends SIGTERM, and asserts the coroutine returns with no exception; a second test asserts uvicorn's serve() still uses capture_signals as a context manager.
- **Round 3 (verified):** capture_signals returns contextlib.nullcontext(). Reviewer ran run_regional_http_servers in a real process on jay-ws: internal /healthz 200, public 200, real SIGTERM -> coroutine returned, exit code 0.

### R22 · high · fixed · TLS not enabled for TiDB Cloud Starter private endpoint host (gateway01-privatelink.<region>...)

- **Location:** `pytidb/utils.py:14`; also `pytidb/client.py:83`, `pytidb/ext/mcp/server.py:146`
- **Spec:** §6 meta DB per region over PrivateLink
- **Problem:** TIDB_SERVERLESS_HOST_PATTERN required 'gateway\d{2}\.' but Starter's private DNS name is gateway01-privatelink.us-east-1.prod.aws.tidbcloud.com (hyphen). pytidb therefore connected without TLS, which TiDB Cloud rejects.
- **Failure scenario:** tidb-mcp / mcp-admin with TIDB_HOST=gateway01-privatelink.us-east-1.prod.aws.tidbcloud.com cannot open the meta DB.
- **Fix:** Pattern changed to 'gateway\d{2}[.-](.+)\.(prod|dev|staging)\.(shared\.)?(aws|alicloud)\.tidbcloud\.com' plus test_serverless_host_pattern_covers_private_endpoints.
- **Done when:** Public, dotted-privatelink and hyphenated-privatelink hosts match; non-TiDB-Cloud hosts do not; meta DB connects over TLS in ECS.
- **Resolution:** Fixed by the reviewer in the working tree on jay-ws (uncommitted): pytidb/utils.py and tests/test_regional_deployment.py. Shipped in emaxchou/tidb-mcp:v0.0.2 and emaxchou/tidb-mcp-admin:v0.0.1; both connect to the us-east-1 meta DB.
- **Round 4 (verified):** 46 tests pass; live us-east-1 tasks start and pass the deployment_info check over the private endpoint. Implementer: keep and commit this change.
- **Round 5 (verified):** Still present and tested.

### R33 · high · wont_fix · R26 restructure moves live resources to new addresses with no moved blocks: next apply destroys and recreates mcp-admin and cloudflared

- **Location:** `deploy/terraform/envs/us-east-1/main.tf:184`; also `deploy/terraform/envs/ap-northeast-1/main.tf`, `deploy/terraform/modules/mcp-cloudflared/main.tf`
- **Spec:** R26
- **Problem:** The live us-east-1 state (terraform state list, 2026-12-16) holds module.region.aws_ecs_service.cloudflared, module.region.aws_ecs_task_definition.cloudflared and module.service["mcp-admin"].* (ECS service, task definition, IAM roles exec/task, log group, security group and its rules). The new code puts them at module.cloudflared.aws_ecs_service.this / aws_ecs_task_definition.this and module.service_client["mcp-admin"].*. There is no moved block anywhere, so Terraform plans to destroy the old objects and create new ones with the same names.
- **Failure scenario:** User runs terraform apply in us-east-1: creates race the destroys and fail on existing names (IAM role mcp-...-mcp-admin-exec, log group, ECS service 'mcp-admin'/'cloudflared' in the same cluster), or succeed after the old ones are gone; either way both public hostnames go down, the mcp-admin security group is replaced (meta DB endpoint and tidb-mcp internal 8081 rules recreated), and the mcp-admin log history is deleted. Tokyo has the same addresses.
- **Fix:** Add moved blocks in both envs/*/main.tf (a moved block whose 'from' is not in state is a no-op):

```hcl
moved {
  from = module.region.aws_ecs_service.cloudflared
  to   = module.cloudflared.aws_ecs_service.this
}
moved {
  from = module.region.aws_ecs_task_definition.cloudflared
  to   = module.cloudflared.aws_ecs_task_definition.this
}
moved {
  from = module.service["mcp-admin"]
  to   = module.service_client["mcp-admin"]
}
```

  Document in the README that any other service without internal_port needs the same module.service -> module.service_client move. Add a test that asserts the three moved blocks exist in both envs.
- **Done when:** terraform plan in us-east-1 shows the three moves ('has moved to'), no destroy/create of any aws_ecs_service, aws_iam_role, aws_cloudwatch_log_group or aws_security_group; only in-place updates (force_new_deployment/triggers) remain. The maintainer runs the plan (jay-ws cannot).
- **Resolution:** Maintainer decision (2026-12-16): no moved blocks in the Terraform code. The live us-east-1 state is migrated once outside the code (terraform state mv for the three addresses, or destroy and re-apply) before the next apply. ap-northeast-1 has no state under this stack yet, so nothing to migrate there.
- **Round 6 (wont_fix_by_decision):** Implementer: do not add moved blocks. Nothing to change in code for R33.

### R05 · medium · fixed · /test-connection lets any unlock-audience token probe arbitrary hosts and ports inside the VPC

- **Location:** `pytidb/ext/mcp/server.py:572`
- **Spec:** M2 ("/test-connection MAY skip MFA/freshness")
- **Problem:** The route needs only a valid unlock-audience token: no MFA, no freshness, no ownership. It then connects from inside the VPC to any endpoint:port the caller supplies, and reports success or failure. That makes it a port and credential probe against VPC-internal resources (the meta DB private endpoint, peered VPCs).
- **Failure scenario:** A stolen admin access token is replayed through the admin /api/connections/test to enumerate reachable hosts and ports in the region.
- **Fix:** Require MFA on /api/connections/test and on the MCP route (freshness can stay optional). Restrict the port to an allow-list. Reject hosts that resolve to the meta DB endpoint, link-local or loopback addresses. Rate-limit per sub.
- **Done when:** Unit tests: port 22 → 400; 169.254.169.254 → 400; token without otp in amr → 403.
- **Resolution:** /test-connection and the admin test routes now require MFA (amr), reject ports outside {4000, 3306}, and reject link-local/loopback and the meta-DB endpoint host via _probe_target_error. tests/test_regional_deployment.py asserts port 22 to 400, 169.254.169.254 to 400, and a token without otp in amr to 403.
- **Round 2 (verified):** MFA required, port allow-list {4000,3306}, literal loopback/link-local IPs refused, per-sub rate limit. Residual risk (DNS names are not resolved before the check) recorded as R20.

### R06 · medium · fixed · User-initiated lock was removed; passphrase change or reset no longer clears unlocked keys

- **Location:** `admin-web/backend/app/routes/connections.py:332`; also `pytidb/ext/mcp/server.py (old /lock route deleted)`, `admin-web/frontend/src/components/UnlockPanel.tsx`
- **Spec:** Gap in spec §3 M1: /lock was not listed for the internal listener (reviewer's omission)
- **Problem:** POST /lock (MCP), /api/lock (admin), the Lock buttons and _mcp_lock_all after passphrase change/reset were all deleted. Users can't revoke an unlock before its TTL. After a reset, keys unlocked with TTL 'forever' stay in RAM until the process restarts. resolve() relocks lazily on a decrypt failure, but nothing proactive remains.
- **Failure scenario:** A user suspects their passphrase leaked, resets it, and the MCP keeps serving the old unlock state until restart.
- **Fix:** Add POST /lock to the internal listener (bearer + unlock audience, sub from the token; MFA not required). Restore admin /api/lock and the UI buttons. Call it best-effort after passphrase change and reset.
- **Done when:** After /api/passphrase/reset, /api/unlock-status reports no unlocked credentials for that sub.
- **Resolution:** Restored POST /lock on the internal listener (server.py:647, bearer + unlock audience, no MFA/freshness), the admin POST /api/lock via _mcp_lock_all called after passphrase change/reset (connections.py), and the UI Lock button in UnlockPanel.tsx. tests/test_regional_deployment.py asserts /lock returns 200 without MFA or freshness.
- **Round 2 (verified):** Internal POST /lock, admin /api/lock, _mcp_lock_all after passphrase change/reset, and UI Lock button restored.

### R07 · medium · fixed · New startup requirements break existing deployments; dev mode can no longer unlock

- **Location:** `pytidb/ext/mcp/server.py:62`; also `pytidb/ext/mcp/server.py:899`
- **Spec:** M1, M3
- **Problem:** YOMO_MCP_INTERNAL_PORT defaults to 8081, so YOMO_MCP_REGION, YOMO_MCP_UNLOCK_AUDIENCE, auth and a deployment_info row become mandatory. The jay-ws docker-compose and today's us-east-1 tfvars lack them, so the process fails to start after an image upgrade. With INTERNAL_PORT=0 the unlock routes are gone entirely, so local development has no way to unlock (as the spec says, but not documented).
- **Failure scenario:** Pull the new image on jay-ws: the MCP container exits with 'YOMO_MCP_REGION is required ...'.
- **Fix:** Update docker-compose / .env.example and the us-east-1 terraform.tfvars with the new variables. Add a 'Rollout order' section to the README: DDL + deployment_info + region backfill (R03), Keycloak (K1–K3), MCP image, admin image, then Terraform. For dev, document running with the internal port bound to localhost instead of 0.
- **Done when:** docker compose up on jay-ws starts cleanly with the documented .env, and the unlock flow works locally.
- **Resolution:** R07 is complete now that R19 is fixed: docker-compose.yml publishes the internal listener on 127.0.0.1 only (127.0.0.1:18084:8081) and defines YOMO_MCP_INTERNAL_PORT/REGION/UNLOCK_AUDIENCE/AUDIENCE; both terraform.tfvars examples carry the new variables; and deploy/terraform/README.md has the Rollout order (DDL + deployment_info + region backfill, Keycloak, MCP image, admin image, Terraform) plus the dev bind-to-localhost note. tests/test_regional_deployment.py asserts the compose env vars, the rollout section and both tfvars. docker compose up itself was not run here.
- **Round 2 (partially_fixed):** Env vars and rollout order documented, but docker-compose publishes the internal listener on all host interfaces; see R19. docker compose up not run.
- **Round 3 (verified):** Compose binds 127.0.0.1:18084:8081 and sets the new env vars; README rollout order present. docker compose up not run by reviewer.

### R08 · medium · fixed · A normal SIGTERM shutdown raises 'listener stopped unexpectedly'

- **Location:** `pytidb/ext/mcp/server.py:991`
- **Problem:** run_regional_http_servers raises RuntimeError as soon as either uvicorn server finishes, including on a normal SIGTERM. The two uvicorn servers also each install their own signal handlers, so only one may see the signal. ECS deploys and scale-in then log a traceback and a non-zero exit code.
- **Failure scenario:** Every ECS deployment logs RuntimeError and the stopped task shows exit code 1.
- **Fix:** Install one signal handler in run_regional_http_servers that sets should_exit on both servers (stop uvicorn's own signal capture, e.g. with a Server subclass whose capture_signals is a no-op). Raise only when a server exits while no shutdown was requested.
- **Done when:** Sending SIGTERM to the process exits with code 0, both ports close, and no traceback is logged.
- **Resolution:** The single-handler shutdown now actually works: _NoSignalServer.capture_signals returns a context manager (R18 fix), so run_regional_http_servers installs one loop.add_signal_handler that sets should_exit on both servers and raises RuntimeError only when a listener exits with no shutdown requested. tests/test_regional_deployment.py starts the servers and sends SIGTERM (the same path as ECS scale-in), asserting the coroutine returns cleanly with no 'listener stopped unexpectedly'. The exit-code-0 acceptance in a real container was not re-run here.
- **Round 2 (reopened):** The fix crashes the server at startup; see R18.
- **Round 3 (verified):** Same real-process run: clean return on SIGTERM, no 'listener stopped unexpectedly'.

### R09 · medium · fixed · Re-authentication on auth_too_old uses signinPopup outside a user gesture

- **Location:** `admin-web/frontend/src/pages/ConnectionsPage.tsx:77`; also `admin-web/frontend/src/pages/UnlockApprovalPage.tsx:92`, `admin-web/frontend/src/auth/mfa.ts`
- **Spec:** F3
- **Problem:** retryAfterFreshAuth opens signinPopup only after Argon2 derivation and a failed API call. By then the click's user activation has usually expired, so browsers block the popup. No popup_redirect_uri or popup callback handling is configured either.
- **Failure scenario:** A user unlocks more than 10 minutes after logging in: the popup is blocked and the unlock fails with no clear way forward.
- **Fix:** On auth_too_old, rememberReturnTo(current URL incl. ?unlock=1&user_ids=...) and call signinRedirect({ extraQueryParams: { max_age: '0' } }), then let the user resubmit. Alternatively show a 'Sign in again' button that opens the popup directly in its click handler. Verify in Chrome and Safari.
- **Done when:** With an access token whose auth_time is older than 600 s, clicking Unlock leads to a fresh login and a successful unlock, in Chrome and Safari, with default popup settings.
- **Resolution:** ConnectionsPage.tsx and UnlockApprovalPage.tsx now call rememberReturnTo() (preserving the ?unlock=1&user_ids=... deep link) and signinRedirect({ extraQueryParams: { max_age: '0' } }) on auth_too_old instead of signinPopup outside a user gesture. Browser verification in Chrome/Safari still needs a manual run.
- **Round 2 (verified_in_code):** auth_too_old now does rememberReturnTo() + signinRedirect({max_age:'0'}); no popup. Not exercised in a browser.

### R10 · medium · fixed · The per-region MCP audience and resource URL are not provisioned in Keycloak; the legacy hostname mismatches

- **Location:** `docs/keycloak-mcp-realm.md:99`; also `deploy/terraform/envs/ap-northeast-1/terraform.tfvars.example:22`
- **Spec:** T3, K1
- **Problem:** The example sets YOMO_MCP_AUDIENCE=https://mcp-<region>.tidbkit.com, but the realm doc still maps aud=https://mcp.tidbkit.com (yomo-mcp-resource-audience on tidb-mcp-trae), and dynamically registered clients get no audience mapper. Tokens for the new hostnames are rejected with 401. extra_hostnames also keeps tidb-mcp-<region>.tidbkit.com routed while YOMO_MCP_RESOURCE_URL points at mcp-<region>, so protected-resource metadata no longer matches the URL clients use on the old host.
- **Failure scenario:** Claude Code connects to https://mcp-us-east-1.tidbkit.com/mcp: OAuth succeeds, but every call returns 401 (audience mismatch).
- **Fix:** Document and script one audience per regional MCP resource URL (a mapper per region, or a shared audience value used in every region's YOMO_MCP_AUDIENCE), including dynamically registered clients. For the old hostname, either keep it as the resource URL until migration or answer with a redirect. Do not serve it with mismatched metadata.
- **Done when:** A token obtained by a dynamically registered client for mcp-<region> passes the public verifier, and /.well-known/oauth-protected-resource on each routed hostname names that same hostname.
- **Resolution:** docs/keycloak-mcp-realm.md now provisions a realm-wide default client scope `mcp-resource-audience` carrying one oidc-audience-mapper per regional resource URL and adds it to default-default-client-scopes, so tidb-mcp-trae and every dynamically registered client inherit the regional aud (the Allowed Client Scopes policy grants realm defaults). The bootstrap script no longer creates the legacy per-client mapper pinned to aud=https://mcp.tidbkit.com; §3.2/§3.4/§4.1/§11 and the manual steps were updated to match. tests/test_regional_deployment.py asserts the scope, the default-scope wiring, the per-region mapper and the removal of the legacy aud. A live realm check of a DCR-client token is still required (documented in the script's manual step 4).
- **Round 2 (reopened):** §3.4 documents the options, but the bootstrap script in the same doc still creates yomo-mcp-resource-audience with aud=https://mcp.tidbkit.com (line ~535), and nothing adds the regional audience to newly registered dynamic clients (Claude Code / Trae). Those clients will still get 401 on mcp-<region>. Fix: update the script to the chosen option, and for dynamic clients use a realm-level default client scope that carries the audience mapper(s) (or the shared-audience option).
- **Round 3 (verified_with_followup):** Realm default scope mcp-resource-audience with one audience mapper per region is a sound design and fixes new DCR clients. Migration gaps moved to R21.

### R11 · medium · resolved · An unrelated API-keys feature is mixed into the regional change

- **Location:** `pytidb/ext/mcp/store.py:836`; also `pytidb/ext/mcp/crypto.py`, `docs/ddl/yomo_mcp_meta.sql (api_keys)`, `admin-web/backend/app/routes/api_keys.py`, `admin-web/frontend/src/components/ApiKeyPanel.tsx`
- **Problem:** The api_keys table, the AAD scheme, the routes, the UI and the rotation and passphrase-change handling are not part of the spec. Bundled with this change, review and rollback get harder, and the new DDL ships with the regional migration.
- **Failure scenario:** Rolling back the regional change also removes API keys (or the reverse).
- **Fix:** Split it into its own commit or PR with its own tests and spec section. Keep this change limited to the spec.
- **Done when:** The git history has separate commits: regional deployment and API keys.
- **Resolution:** Maintainer decision: committed separately. 005b9ad = regional deployment, 639b3a3 = API keys (branch feat/regional-deployment).
- **Round 2 (needs_discussion):** Agreed this is the maintainer's decision. Reviewer recommendation: commit API keys as a separate commit before or after the regional commit; no history rewrite is needed because nothing is committed yet.
- **Round 3 (needs_discussion):** Unchanged; maintainer decision. Recommend committing API keys as a separate commit.
- **Round 4 (resolved):** Split into two commits; nothing left to do.

### R12 · medium · fixed · No tests cover the new security-critical behavior

- **Location:** `tests/:1`
- **Spec:** §9 Acceptance criteria
- **Problem:** No tests were added for: public listener 404 on /unlock, /unlock-status, /test-connection; the internal verifier's audience, amr and auth_time rules; the public verifier rejecting an unlock-only token; the region filter; deployment_info mismatch aborting startup; the wait_seconds clamp; admin get_subject_fresh_mfa.
- **Failure scenario:** A future refactor re-exposes /unlock on the public port and nothing catches it.
- **Fix:** Add pytest units with an in-memory JWKS (or a monkeypatched verifier) and Starlette TestClient for both apps. Add a terraform validate + plan check for both envs to CI.
- **Done when:** pytest covers each §9 item that can run without AWS. CI runs terraform validate for both envs.
- **Resolution:** Added tests/test_regional_deployment.py (34 DB-free unit tests using an in-memory JWKS and Starlette requests) covering the §9 items, and .github/workflows/terraform.yml running terraform validate for both envs. The 34 tests pass; see implementer_report for full-suite results.
- **Round 2 (verified):** tests/test_regional_deployment.py: 34 passed in 1.16 s (re-run by reviewer on jay-ws). Gap: nothing exercises run_regional_http_servers, which is how R18 slipped through.

### R19 · medium · fixed · docker-compose publishes the internal unlock listener on every host interface

- **Location:** `docker-compose.yml:20`
- **Spec:** D5, R07 fix text ('bind to localhost')
- **Problem:** `- "18084:8081"` binds 0.0.0.0 on the Docker host, so /unlock, /lock and /test-connection are reachable from the network (jay-ws). That contradicts D5 and the resolution text for R07.
- **Failure scenario:** Anyone who can reach jay-ws:18084 can call the internal routes (still token-gated, but the port was meant to be private).
- **Fix:** Use `- "127.0.0.1:18084:8081"`, or drop the mapping and let the admin container reach `http://tidb-mcp:8081` over the compose network.
- **Done when:** `ss -ltnp | grep 18084` on the host shows 127.0.0.1 only (or no host port).
- **Resolution:** docker-compose.yml now publishes the internal listener as 127.0.0.1:18084:8081 (with a comment explaining D5 and that the admin container reaches it over the compose network), so /unlock, /lock and /test-connection are no longer exposed on the host's network interfaces. tests/test_regional_deployment.py asserts the loopback binding and that the old 0.0.0.0 form is gone.
- **Round 3 (verified):** Loopback-only binding confirmed in docker-compose.yml.

### R21 · medium · fixed · Keycloak doc/script still describe per-region audiences and DCR; realm now uses one shared audience and fixed clients

- **Location:** `docs/keycloak-mcp-realm.md:472`; also `deploy/terraform/envs/us-east-1/terraform.tfvars (live: YOMO_MCP_AUDIENCE=https://mcp.tidbkit.com)`
- **Spec:** K1, §6 Migration
- **Problem:** The maintainer changed the Keycloak design during the us-east-1 rollout, and the repo no longer matches the live realm: (1) all regions use ONE shared MCP audience https://mcp.tidbkit.com (no per-region mappers, no realm default scope mcp-resource-audience); (2) dynamic client registration is disabled (anonymous Trusted Hosts policy matches no host) and the DCR clients were deleted; MCP tools use fixed public clients (PKCE S256, localhost redirect URIs, default scope tidb-mcp:read, Audience mapper https://mcp.tidbkit.com, never tidb-mcp-unlock); (3) mcp-admin-web needs an Audience mapper tidb-mcp-unlock (access token only) - without it the regional admin rejects every token (InvalidAudienceError); (4) Web origins must be bare origins (https://mcp-admin-<region>.tidbkit.com, no path): an entry with /* never matches and breaks the browser token exchange (no CORS header). tests/test_regional_deployment.py::test_keycloak_doc_provisions_regional_audience asserts the old design.
- **Failure scenario:** Someone follows docs/keycloak-mcp-realm.md for a new region: they add per-region audiences and a realm default scope, keep DCR open, omit the tidb-mcp-unlock mapper and add Web origins with /*. Result seen on 2026-12-15: admin login loops (no CORS header, then 401 InvalidAudienceError).
- **Fix:** Rewrite docs/keycloak-mcp-realm.md section 3.4 and the admin-client section: shared audience https://mcp.tidbkit.com on each fixed MCP client (document creating one, e.g. tidb-mcp, and `claude mcp add ... --client-id <id> --callback-port 8765`); DCR disabled via the anonymous Trusted Hosts policy (host check on, a never-matching host such as 192.0.2.1, never delete the other anonymous policies); mcp-admin-web: redirect URIs and post-logout URIs https://mcp-admin-<region>.tidbkit.com/*, Web origins https://mcp-admin-<region>.tidbkit.com (no path), Audience mapper tidb-mcp-unlock (access token on, ID token off), AMR + auth_time mappers. State explicitly that tidb-mcp-unlock must never be on an MCP client or a realm default scope. Remove the mcp-resource-audience script. Set YOMO_MCP_AUDIENCE=https://mcp.tidbkit.com in both terraform.tfvars.example files (see R27) and update the test to assert the new design.
- **Done when:** Doc and test describe shared audience + fixed clients + DCR disabled + tidb-mcp-unlock mapper on mcp-admin-web only + bare Web origins; no reference to mcp-resource-audience or per-region MCP audiences remains; pytest passes.
- **Resolution:** docs/keycloak-mcp-realm.md rewritten to the live design: one shared MCP audience https://mcp.tidbkit.com (set as YOMO_MCP_AUDIENCE in both tfvars examples and as a per-client audience mapper, no realm default scope); fixed public MCP clients (PKCE S256, localhost redirects, default scope tidb-mcp:read, onboarding via `claude mcp add ... --client-id ... --callback-port 8765`); DCR disabled through an anonymous Trusted Hosts policy matching the never-matching host 192.0.2.1 (the other anonymous policies are kept); the tidb-mcp-unlock audience mapper documented on mcp-admin-web only (access token on, ID token off); and Web origins documented as bare origins with no path. The legacy mcp-resource-audience scope and the per-region $REGION.tidbkit.com mappers are gone (the bootstrap script's client-registration block was replaced by the Trusted Hosts component; sections 2/3.1/3.2/3.4/4.1/8/11/12 updated). tests/test_regional_deployment.py::test_keycloak_doc_uses_shared_audience_and_fixed_clients asserts the new design and that no old-design reference remains; the live realm was not changed (out of scope).
- **Round 4 (reopened_scope_changed):** Scope replaced by the maintainer's decisions (shared audience, fixed clients, DCR disabled). Two of the four points above caused real login failures in us-east-1.
- **Round 5 (verified_with_followup):** Doc rewritten for shared audience, fixed clients, DCR disabled, admin-only unlock mapper, bare Web origins. Inventory accuracy items tracked as R32.

### R23 · medium · fixed · /unlock-status requires a fresh login (auth_time <= 600 s) although it is read-only

- **Location:** `pytidb/ext/mcp/server.py:666`; also `pytidb/ext/mcp/server.py:440 (_internal_identity defaults)`
- **Spec:** §4 internal listener
- **Problem:** unlock_status_route calls _internal_identity(request) with the defaults require_mfa=True, require_freshness=True. The admin SPA renews tokens silently, which never updates auth_time, so 10 minutes after login every status call returns 403 'fresh authentication required'.
- **Failure scenario:** Observed in us-east-1 on 2026-12-15: admin shows 'The MCP server could not be reached' and 0 unlocked while tidb-mcp is healthy; tidb-mcp logs GET /unlock-status 403.
- **Fix:** Call _internal_identity(request, require_freshness=False) in unlock_status_route (keep MFA, same as /test-connection). Freshness stays on /unlock only.
- **Done when:** Test: token with amr=otp and auth_time 1 h old -> /unlock-status 200, /unlock 403; token without otp -> /unlock-status 403.
- **Resolution:** unlock_status_route now calls _internal_identity(request, require_freshness=False) (pytidb/ext/mcp/server.py:672), so a silently renewed token whose auth_time never advances can still read status; MFA stays required and /unlock keeps require_freshness=True. tests/test_regional_deployment.py::test_unlock_status_needs_no_freshness_but_unlock_does asserts /unlock-status returns 200 with auth_time 1 h old while /unlock returns 403, and test_unlock_status_still_requires_mfa asserts a token without otp still gets 403.
- **Round 5 (verified):** unlock_status_route uses require_freshness=False and keeps MFA; tests cover old auth_time -> 200 on /unlock-status, 403 on /unlock, and no-otp -> 403.

### R25 · medium · fixed · Admin SPA loops silently through Keycloak on a persistent 401

- **Location:** `admin-web/frontend/src/auth/mfa.ts:103`; also `admin-web/backend/app/security.py (Rejected token log)`
- **Spec:** K1-K3
- **Problem:** useApiErrorHandler treats every 401 as an expired session and calls onUnauthorized (sign-in redirect). When the 401 is permanent (wrong audience, issuer, scope) the page signs in, gets 401 and redirects again every ~4 s with no message.
- **Failure scenario:** Observed: mcp-admin-web without the tidb-mcp-unlock mapper -> endless login loop, user sees no error.
- **Fix:** Backend: return a machine-readable 401 code (e.g. invalid_audience / invalid_token) without leaking token details. SPA: redirect at most once per page load (sessionStorage guard); if a freshly obtained token still gets 401, stop and show the reason and the expected Keycloak setting.
- **Done when:** With the audience mapper removed, the page shows an error after one redirect instead of looping; normal expiry still re-authenticates.
- **Resolution:** admin-web/backend/app/security.py get_claims now catches jwt.exceptions.InvalidAudienceError and returns a structured 401 with code invalid_audience (any other failure yields invalid_token), without leaking token details. The SPA stores a sessionStorage guard (admin-web/frontend/src/api/client.ts: hasRedirectedAfterUnauthorized / markRedirectedAfterUnauthorized / clearUnauthorizedRedirectGuard, cleared on success and on 204) and admin-web/frontend/src/auth/mfa.ts redirects at most once per tab session; a second 401 right after a fresh sign-in stops and shows the expected Keycloak setting (INVALID_AUDIENCE_HINT from the invalid_audience code) instead of looping. tests/test_regional_deployment.py::test_admin_get_claims_reports_invalid_audience, test_admin_get_claims_reports_invalid_token and test_spa_redirects_at_most_once_on_persistent_401 cover the codes and the guard. Browser verification of the loop still needs a manual run against a realm without the mapper.
- **Round 5 (verified_with_followup):** The redirect-once guard stops the silent loop and the 401 code invalid_audience produces a clear hint. Two gaps remain, tracked as R30.

### R26 · medium · fixed · cloudflared cannot resolve services added after its tasks started (Service Connect)

- **Location:** `deploy/terraform/modules/mcp-region/main.tf:209`; also `deploy/terraform/envs/us-east-1/main.tf (module.region / module.service)`
- **Spec:** §8
- **Problem:** ECS Service Connect gives a task only the endpoints that existed when the task started. Adding mcp-admin created its discovery name, but the running cloudflared tasks were not redeployed, so the tunnel failed with 'lookup mcp-admin on 10.61.0.2:53: no such host' (Cloudflare 502). Same for any new service or new internal alias.
- **Failure scenario:** Observed in us-east-1 after the apply that added mcp-admin; fixed manually with ecs UpdateService --force-new-deployment on cloudflared.
- **Fix:** Set force_new_deployment = true on aws_ecs_service.cloudflared and on aws_ecs_service.this (it only acts when the service has an in-place diff). Order the redeploy after the services exist: move the cloudflared ECS service (and its task definition) out of mcp-region into a small module or env-level resource that depends_on = [module.service]; for internal clients, derive the trigger from the server's ECS service (e.g. pass module.service[server].service_arn / discovery name output into the client's trigger) or split clients and servers into two module blocks so clients depend on servers. Keep the README fallback. Note in the README that the first apply after this change redeploys every service once (triggers go from empty to a value), including tidb-mcp, which drops in-memory unlock state.
- **Done when:** terraform plan for 'add a new public service' shows cloudflared updated with force_new_deployment and ordered after the new aws_ecs_service (check terraform graph or depends_on); the same for mcp-admin vs tidb-mcp internal alias; test asserts force_new_deployment = true and the dependency.
- **Resolution:** Round 5 fixed both gaps the review_5 note calls out. (1) The triggers are now paired with a real redeploy: aws_ecs_service.this in modules/mcp-service/main.tf and aws_ecs_service.this in the new modules/mcp-cloudflared/main.tf both set force_new_deployment = true alongside `triggers = { service_connect_names = sha1(jsonencode(sort(var.service_connect_names))) }`, so UpdateService is sent with ForceNewDeployment=true and ECS starts new tasks. (2) Ordering is explicit: the cloudflared task definition and ECS service moved out of modules/mcp-region into modules/mcp-cloudflared; each env now has two blocks, module.service (for_each = local.service_servers) and module.service_client (for_each = local.service_clients) whose service_connect_names reference module.service[server_name].internal_discovery_names (a new output), so clients are ordered after the servers they discover; module "cloudflared" declares depends_on = [module.service, module.service_client], so cloudflared is redeployed after every service exists. Evidence from `terraform graph` (deploy/terraform/envs/us-east-1): `module.service_client.aws_ecs_service.this -> module.service.aws_ecs_service.this` (client after server) and `module.service_client.aws_ecs_service.this -> module.service.aws_iam_role_policy.exec_secrets`. terraform fmt -check -recursive and validate pass for both envs. deploy/terraform/README.md still documents the freeze-at-task-start behaviour, the first-apply redeploy caveat and the manual aws ecs update-service --force-new-deployment fallback. test_service_connect_redeploy_trigger_present asserts the trigger wiring; the end-to-end 'add a service, apply once' acceptance still needs a real apply (listed in implementer_report.round_5.not_verifiable_here).
- **Round 5 (reopened):** The triggers are wired, but (1) aws_ecs_service.triggers only makes the diff non-empty: UpdateService is sent with ForceNewDeployment = var/force_new_deployment, which is unset (false) in both modules, so ECS does not start new tasks. The provider docs pair triggers with force_new_deployment = true (example 'Redeploy Service On Every Apply'). (2) Even with that fixed there is no ordering: module.region (cloudflared) does not depend on module.service, and the module.service[*] instances do not depend on each other, so cloudflared/mcp-admin may be redeployed in parallel with, or before, creating the service whose discovery name they need, and the new tasks would still not see it. test_service_connect_redeploy_trigger_present only checks strings, so it cannot catch either problem.
- **Round 6 (verified_with_followup):** force_new_deployment = true is paired with triggers in both modules; cloudflared moved to modules/mcp-cloudflared with depends_on = [module.service, module.service_client]; clients reference module.service[server].internal_discovery_names, so they are ordered after their servers. The restructure changed resource addresses without moved blocks: tracked as R33.

### R27 · medium · fixed · tfvars examples are wrong for Starter and a placeholder image tag deployed caused an outage

- **Location:** `deploy/terraform/envs/us-east-1/terraform.tfvars.example:20`; also `deploy/terraform/envs/ap-northeast-1/terraform.tfvars.example`, `deploy/terraform/envs/*/variables.tf (services)`
- **Spec:** §6, §8
- **Problem:** (1) TIDB_HOST uses 'gateway01.privatelink.<region>...' but TiDB Cloud Starter's private DNS name is 'gateway01-privatelink.<region>...'; (2) YOMO_MCP_AUDIENCE is per region, but the decision is the shared https://mcp.tidbkit.com (R21); (3) the mcp-admin service has no TIDB_HOST, so it cannot reach the meta DB; (4) images default to '...:REPLACE-TAG' and nothing rejects it: an apply with the placeholder stopped the running tidb-mcp task and left us-east-1 MCP down ~6 min (CannotPullContainerError); (5) the examples use ECR, while the maintainer deploys from Docker Hub (emaxchou/tidb-mcp, emaxchou/tidb-mcp-admin).
- **Failure scenario:** Copying the example as-is deploys services that cannot connect, cannot be pulled, or reject every MCP token.
- **Fix:** Fix (1)-(3) in both examples; show Docker Hub images as the default with ECR as a comment; add a validation on var.services: !can(regex("REPLACE", s.image)) and no value of environment/secrets containing REPLACE, with a clear error. Mention that the Starter endpoint service may be offered in a single AZ (see R28).
- **Done when:** terraform plan with any REPLACE placeholder fails validation; examples match the live us-east-1 tfvars apart from IDs.
- **Resolution:** Both terraform.tfvars.example files now default to the Docker Hub images (emaxchou/tidb-mcp:v0.0.2, emaxchou/tidb-mcp-admin:v0.0.1) with the ECR forms kept as comments, set the shared YOMO_MCP_AUDIENCE=https://mcp.tidbkit.com, use the hyphenated gateway01-privatelink.<region>.prod.aws.tidbcloud.com TIDB_HOST on BOTH tidb-mcp and mcp-admin, add the endpoint_only_azs hint (R28), and warn that every REPLACE fails validation. A third validation on var.services in both envs' variables.tf rejects any 'REPLACE' in services.*.image, services.*.environment or services.*.secrets at plan time (alltrue/flatten/concat + can(regex("REPLACE", ...))). tests/test_regional_deployment.py::test_tfvars_placeholder_validation_present and test_tfvars_examples_match_the_live_region assert both; terraform validate passes for both envs.
- **Round 5 (verified):** Placeholder validation covers image, environment and secrets in both envs; examples use Docker Hub tags, shared audience, hyphenated TIDB_HOST on both services and the endpoint_only_azs hint. Small follow-up in R32 (TIDB_USERNAME prefix).

### R28 · medium · fixed · Meta DB endpoint fails when the TiDB endpoint service is not offered in the VPC's AZs

- **Location:** `deploy/terraform/modules/mcp-network/main.tf:149`; also `deploy/terraform/modules/mcp-network/variables.tf`, `deploy/terraform/envs/*/main.tf`, `deploy/terraform/envs/*/variables.tf`
- **Spec:** §8
- **Problem:** The us-east-1 Starter service vpce-svc-0062ecf0683441c2e is offered only in us-east-1d, but the VPC has subnets in 1a/1b, and aws_vpc_endpoint.meta_db put the endpoint in every private subnet.
- **Failure scenario:** terraform apply fails creating the interface endpoint (subnet AZ not supported by the service).
- **Fix:** Reviewer added var.endpoint_only_azs (endpoint-only /24 subnets at cidrsubnet(cidr, 8, 200+i), no ECS tasks, no routes), a data.aws_vpc_endpoint_service lookup, subnet filtering by the service's availability_zones, and a precondition with a clear error.
- **Done when:** Endpoint created in us-east-1d only; ECS services unchanged; terraform validate passes in both envs.
- **Resolution:** Fixed by the reviewer in the working tree on jay-ws (uncommitted). Applied in us-east-1: vpce-0895f7f99124f76d4 available in subnet-053d4808e382b12bf (us-east-1d), private DNS on, TCP 4000 only from the tidb-mcp SG.
- **Round 4 (verified):** Implementer: keep and commit; also allow mcp-admin's SG (meta_db_client=true) - already in the live tfvars; add both to the examples (R27).
- **Round 5 (verified):** Still present; validate passes.

### R13 · low · fixed · The public verifier still accepts admin tokens when YOMO_MCP_AUDIENCE is unset

- **Location:** `pytidb/ext/mcp/auth.py:211`
- **Spec:** M2
- **Problem:** reject_only_audience rejects a token only when aud equals {unlock}. Admin SPA tokens carry the unlock audience plus others (e.g. 'account'), so with YOMO_MCP_AUDIENCE unset (verify_aud off) they are accepted on /mcp.
- **Failure scenario:** A deployment without YOMO_MCP_AUDIENCE: an admin-page token works as an MCP client token.
- **Fix:** When the internal listener is enabled, fail startup unless YOMO_MCP_AUDIENCE is set. Or reject on the public listener any token whose aud contains the unlock audience.
- **Done when:** Unit test: a token with aud=[tidb-mcp-unlock, account] is rejected by the public verifier.
- **Resolution:** auth.py added a reject_audience parameter and _verify now rejects any token whose aud contains it; the public verifier is built with reject_audience=YOMO_MCP_UNLOCK_AUDIENCE (server.py:332) and configure_internal_listener requires YOMO_MCP_AUDIENCE and forbids it equalling the unlock audience. tests/test_regional_deployment.py asserts aud=[tidb-mcp-unlock, account] is rejected and an MCP-client token is accepted.
- **Round 2 (verified):** Public verifier rejects any token whose aud contains the unlock audience; YOMO_MCP_AUDIENCE now required when the internal listener is on.

### R14 · low · fixed · The admin API accepts any realm token because MCP_ADMIN_AUDIENCE is empty (pre-existing)

- **Location:** `admin-web/backend/app/config.py:88`
- **Problem:** MCP_ADMIN_AUDIENCE is empty in the deployed .env and absent from the new tfvars example, so tokens issued to MCP clients (tidb-mcp-trae, dynamic clients) are accepted by the admin API. Admin tokens now always carry aud=tidb-mcp-unlock, so a strict audience is available.
- **Failure scenario:** An MCP client's access token lists or edits connection profiles through the admin API.
- **Fix:** Set MCP_ADMIN_AUDIENCE=tidb-mcp-unlock (or a dedicated admin audience) in the tfvars examples and README, and consider making it required in production.
- **Done when:** The admin API returns 401 for a tidb-mcp-trae token.
- **Resolution:** Set MCP_ADMIN_AUDIENCE=tidb-mcp-unlock in both terraform.tfvars examples, .env.example and the README so the admin API no longer accepts MCP-client tokens; config.load_settings().audience reads it (covered by a unit test). The 401-for-tidb-mcp-trae check needs a live realm.
- **Round 2 (verified):** MCP_ADMIN_AUDIENCE=tidb-mcp-unlock in both tfvars examples and docs.

### R15 · low · fixed · The unhandled-exception handler still returns exception text to the client

- **Location:** `admin-web/backend/app/main.py:95`; also `admin-web/backend/app/chat.py (RUN_ERROR / tool error text)`
- **Spec:** M5
- **Problem:** The new comment says exception text may contain SQL or credentials, and logging was reduced to the type name. But the response body still includes f'{type(exc).__name__}: {exc}'.
- **Failure scenario:** A driver error that echoes a connection string is shown in the browser.
- **Fix:** Return {'detail': 'Internal error', 'request_id': <uuid>} and log the same request_id with the exception type.
- **Done when:** A forced exception returns a generic message, and the response contains no exception text.
- **Resolution:** The unhandled-exception handler in admin-web/backend/app/main.py now returns {'detail': 'Internal error', 'request_id': <uuid>} and logs only the request_id with the exception type, so no exception text reaches the client.
- **Round 2 (verified):** Handler returns a generic detail plus request_id; exception text is no longer sent.

### R16 · low · fixed · Stray files in the working tree

- **Location:** `deploy/main.tf:1`; also `deploy/outputs.tf`, `deploy/variables.tf`, `.tmp_kc_orphan_delete.py`, `.tmp_kc_recreate.sh`
- **Problem:** deploy/{main,outputs,variables}.tf is a copy of modules/mcp-region at the wrong level. The two .tmp_kc_* files are empty scratch files.
- **Failure scenario:** They get committed and confuse later Terraform runs or reviewers.
- **Fix:** Delete them. Do not commit deploy/terraform/envs/*/terraform.tfvars (already ignored).
- **Done when:** git status shows none of these paths.
- **Resolution:** Deleted deploy/main.tf, deploy/outputs.tf, deploy/variables.tf, .tmp_kc_orphan_delete.py and .tmp_kc_recreate.sh; none of these paths remain in git status.
- **Round 2 (verified):** deploy/*.tf at the wrong level and .tmp_kc_* are gone.

### R17 · low · fixed · The admin Dockerfile hard-codes dependencies instead of using the backend's pyproject

- **Location:** `admin-web/Dockerfile:20`
- **Problem:** The pip install line repeats fastapi, uvicorn and python-dotenv by hand, while admin-web/backend/pyproject.toml (and uv.lock) is the source of truth. The two drift: cryptography and future deps are only covered through pytidb[mcp].
- **Failure scenario:** A dependency added to the backend's pyproject is missing from the image, and the import fails only in production.
- **Fix:** Install from the backend project (e.g. `uv export --frozen` from uv.lock, then pip install -r), or `pip install ./admin-web/backend` with pytidb installed from the copied source first.
- **Done when:** The image installs exactly what uv.lock pins.
- **Resolution:** admin-web/Dockerfile now installs the MCP package from the copied source (pip install '.[mcp]') and then pip install ./admin-web/backend, so admin-web/backend/pyproject.toml is the single source of dependency truth instead of a hand-copied list.
- **Round 2 (verified_in_code):** Dockerfile installs ./admin-web/backend after .[mcp]; the backend wheel builds. docker build not run.

### R20 · low · fixed · Probe target checks only literal IPs; an empty user_ids list on /lock locks everything

- **Location:** `pytidb/ext/mcp/server.py:507`; also `pytidb/ext/mcp/server.py (lock_route: `if user_ids:`)`
- **Problem:** _probe_target_error accepts any DNS name, so a name that resolves to a loopback or link-local address or the meta DB passes (the port allow-list limits the impact). In lock_route, `user_ids=[]` is treated like 'omitted' and drops the whole session.
- **Failure scenario:** A probe to 127.0.0.1.nip.io:4000 is allowed. A client sending user_ids=[] locks all credentials.
- **Fix:** Resolve the name (socket.getaddrinfo in the worker thread) and apply the same address checks to every result before connecting. In lock_route, distinguish `None` (all) from `[]` (none).
- **Done when:** Unit tests: localhost-resolving name -> 400; /lock with user_ids=[] -> locked 0.
- **Resolution:** _probe_target_error now resolves a DNS target via socket.getaddrinfo (run in the worker thread from test_connection_route, since resolution is blocking) and applies the loopback/link-local/multicast/unspecified/reserved and meta-DB checks to every resolved address; lock_route now treats a missing user_ids as lock-all and an explicit (possibly empty) list as lock-exactly-those, so user_ids=[] locks 0. tests/test_regional_deployment.py covers the resolving-name reject/accept cases and the []/omitted/list /lock behaviour.
- **Round 3 (verified):** DNS names resolved via getaddrinfo in the worker thread and every address checked; /lock distinguishes None from []. Accepted residual: the meta-DB check compares against the TIDB_HOST name, not its resolved IPs, and resolve-then-connect is not rebinding-proof; the port allow-list (4000/3306) + MFA + rate limit bound the impact.

### R24 · low · fixed · Admin reports every /unlock-status failure as 'MCP server could not be reached'

- **Location:** `admin-web/backend/app/routes/connections.py:214`; also `admin-web/frontend/src/components/UnlockPanel.tsx:182`, `admin-web/frontend/src/pages/UnlockApprovalPage.tsx:227`
- **Spec:** §4
- **Problem:** _aggregate_unlock_status catches every exception and returns reachable=False, so 401/403 auth failures (R23, missing audience/MFA) look like a network outage.
- **Failure scenario:** Operator debugs networking/security groups while the real cause is an auth rule (happened during the us-east-1 rollout).
- **Fix:** Distinguish urllib HTTPError (report status and the MCP error message, e.g. 'fresh authentication required') from connection errors; show the reason in the banner. Log the upstream status at WARNING.
- **Done when:** With R23 unfixed, the banner says the MCP server refused the request with the reason; with tidb-mcp stopped it says unreachable.
- **Resolution:** _aggregate_unlock_status (admin-web/backend/app/routes/connections.py) now returns a 4-tuple (available, unlocked, expires_in, message): a urllib.error.HTTPError is logged at WARNING and yields 'The MCP server refused the request (<status>): <mcp reason>' (e.g. 'fresh authentication required'), while connection errors keep 'Could not reach this region's MCP server'. unlock_status and list_keys forward the reason (unlock_message added to KeysOut and KeysResult; UnlockPanel.tsx and UnlockApprovalPage.tsx show it as unavailableReason) and chat.py does the same. tests/test_regional_deployment.py::test_aggregate_unlock_status_reports_auth_rejection and test_aggregate_unlock_status_reports_unreachable assert the two messages.
- **Round 5 (verified):** HTTPError is reported with status and MCP reason; URLError/TimeoutError/OSError as unreachable (HTTPError caught first, correct since it subclasses URLError). Banner shows the reason in both pages and chat.

### R30 · low · fixed · R25 guard: no way to sign in again after the Keycloak fix; chat and passphrase 401s bypass the guard

- **Location:** `admin-web/frontend/src/auth/mfa.ts:122`; also `admin-web/frontend/src/api/client.ts:48`, `admin-web/frontend/src/components/ChatPanel.tsx:48`, `admin-web/frontend/src/components/ChatPanel.tsx:166`, `admin-web/frontend/src/components/PassphrasePanel.tsx:119`, `admin-web/frontend/src/components/PassphrasePanel.tsx:210`
- **Spec:** R25
- **Problem:** (1) The guard flag stays in sessionStorage until a request succeeds. After the operator fixes the audience mapper and reloads, the SPA still holds the old token (wrong aud), gets 401, sees the flag and only shows the hint; it never fetches a new token. The user must find Sign out or close the tab. (2) ChatPanel (stream and interrupt) and PassphrasePanel call onUnauthorized directly, so they still redirect on every 401 without the guard.
- **Failure scenario:** Audience mapper missing -> hint shown (good) -> admin adds the mapper -> user reloads -> same hint forever in that tab.
- **Fix:** Give the hint a 'Sign in again' action that clears the guard, calls removeUser() and then signinRedirect(). Route the ChatPanel/PassphrasePanel 401 paths through useApiErrorHandler (or a shared helper that checks and sets the guard).
- **Done when:** After the mapper is fixed, one click on 'Sign in again' gets a new token and loads data; a persistent 401 from chat or passphrase calls shows the hint instead of looping.
- **Resolution:** Both parts fixed. (1) admin-web/frontend/src/auth/mfa.ts adds useSignInAgain(): it clears the R25 guard (clearUnauthorizedRedirectGuard), remembers the return path and runs removeUser().then(signinRedirect()), and useApiErrorHandler now returns { handleError, needsSignIn, signInAgain } so any panel can render a 'Sign in again' action that drops the stale token and fetches a fresh one. (2) Every 401 path now goes through the guard: a non-hook helper guardUnauthorized(err, onUnauthorized) redirects at most once and otherwise returns the audience/401 hint, and ChatPanel (stream + interrupt fetches, via the AuthedHttpAgent 401 callback), PassphrasePanel (verify-passphrase and test-credential), ConnectionsPage, UnlockApprovalPage, UnlockPanel, ApiKeyPanel and UserPanel all route their 401s through handleError (PassphrasePanel/ChatPanel no longer call onUnauthorized directly). Each error render shows a ghost 'Sign in again' button when needsSignIn. npx tsc -b is clean and npm run lint reports 0 errors. tests/test_regional_deployment.py::test_spa_offers_sign_in_again_and_routes_panel_401s asserts useSignInAgain/clearUnauthorizedRedirectGuard/removeUser/signinRedirect/guardUnauthorized/ApiErrorHandler/needsSignIn in mfa.ts and the 'Sign in again' button + handleError(err) routing in both panels. The browser round-trip (mapper fixed -> one click -> data loads) still needs a live realm and is listed in implementer_report.round_5.not_verifiable_here.
- **Round 6 (verified):** useSignInAgain clears the guard, removes the cached user and redirects; ChatPanel and PassphrasePanel now go through guardUnauthorized / handleError; every panel shows 'Sign in again'.

### R31 · low · fixed · ruff format --check fails on tests/test_regional_deployment.py

- **Location:** `tests/test_regional_deployment.py:827`
- **Problem:** Three new tests are not formatted (lines ~827, ~899, ~929). The implementer report only lists terraform fmt; earlier rounds required ruff check and ruff format.
- **Failure scenario:** CI or pre-commit formatting check fails on the commit.
- **Fix:** uv run ruff format tests/test_regional_deployment.py and report ruff check + format in the implementer report.
- **Done when:** uv run ruff format --check pytidb tests admin-web/backend reports no files to reformat.
- **Resolution:** Ran `uv run ruff format tests/test_regional_deployment.py`; the file is now formatted. `uv run ruff check` reports 'All checks passed!' and `uv run ruff format --check pytidb tests admin-web/backend` reports '76 files already formatted'. Both commands are recorded in implementer_report.round_5.
- **Round 6 (verified):** ruff format --check: 76 files already formatted.

### R32 · low · fixed · Keycloak inventory and tfvars examples differ in small ways from the live setup

- **Location:** `docs/keycloak-mcp-realm.md:48`; also `docs/keycloak-mcp-realm.md:72`, `deploy/terraform/envs/us-east-1/terraform.tfvars.example:52`, `deploy/terraform/envs/ap-northeast-1/terraform.tfvars.example`
- **Spec:** R21, R27
- **Problem:** (1) The doc is titled an inventory of the live realm but lists fixed clients tidb-mcp and tidb-mcp-trae as existing; the reviewer cannot confirm they were created. (2) mcp-admin-web redirect/post-logout URIs omit https://mcp-admin.tidbkit.com/*, which is configured live. (3) The examples use TIDB_USERNAME = "mcp_meta"; TiDB Cloud Starter user names need the cluster prefix (<PREFIX>.mcp_meta), as the live us-east-1 user does.
- **Failure scenario:** A reader assumes the tidb-mcp client exists and runs `claude mcp add --client-id tidb-mcp`, getting 'client not found'; or copies TIDB_USERNAME without the prefix and the meta DB login fails.
- **Fix:** Mark clients that are recommended but not yet created as 'to create' (or confirm with the maintainer); add the mcp-admin.tidbkit.com URIs or say they are legacy; use "<PREFIX>.mcp_meta" in both examples with a comment.
- **Done when:** Doc matches the live realm (maintainer confirms the client list); examples show the Starter prefix.
- **Resolution:** docs/keycloak-mcp-realm.md now opens with a maintainer TODO block ('TODO (maintainer): confirm the live client list'); the fixed public MCP clients tidb-mcp / tidb-mcp-trae are marked 'to create' (summary table row annotated '— to create, see §3.1' and §3.1 headings/Client ID rows marked 'Status: to create'). The mcp-admin-web redirect and post-logout rows add https://mcp-admin.tidbkit.com/* and the web-origin row adds the bare https://mcp-admin.tidbkit.com, with a note that mcp-admin.tidbkit.com is the non-regional live host. Both terraform.tfvars.example files replace TIDB_USERNAME = "mcp_meta" with TIDB_USERNAME = "<PREFIX>.mcp_meta" plus the comment 'TiDB Cloud Starter user names need the cluster prefix'. tests/test_regional_deployment.py::test_keycloak_doc_marks_unconfirmed_clients_and_admin_host and test_tfvars_examples_use_the_starter_user_prefix assert all of the above. The live client list itself is left to the maintainer (TODO), per the round-5 instruction not to guess it.
- **Round 6 (verified):** Doc marks tidb-mcp / tidb-mcp-trae as 'to create' with a maintainer TODO and lists mcp-admin.tidbkit.com; examples use "<PREFIX>.mcp_meta".

## Instructions for the implementer

1. Round 6: no code changes requested. Do not add moved blocks (maintainer decision on R33).
2. Commit only when the maintainer asks. Do not commit secrets, terraform.tfvars, plan files or .env files. Do not push.
