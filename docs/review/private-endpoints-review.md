# Review: private endpoints

## Round 3 (2026-12-17)

**Verdict: approved.**
- All round-2 findings (PE15–PE21) are fixed.
- Two new low findings (PE22, PE23) can be done later; they do not block a commit.

### Checks run

| Check | Result |
|---|---|
| `pytest tests/test_private_endpoints.py tests/test_regional_deployment.py` | 179 passed (15 new tests for this round) |
| `ruff check`, `ruff format --check`, `tsc -b` | clean |
| `terraform validate` (both envs), `terraform fmt -check` | clean |
| `uv lock --dry-run` in `endpoint-worker/` | resolves (pytidb found at `..`) |
| Round-1 probe `probe_pe.py` | 13 of 13 `ok` |
| Round-2 probe `probe_pe_r2.py` | 2 of 2 `ok` |

trae changed `probe_pe.py`. Most of the change is formatting, plus one fix to the P5 check: the original would have printed BUG for a correctly raising delete. The fix is right. `docs/review` is now excluded from ruff in `pyproject.toml`, which is fine for review scaffolding.

### Status of round-2 findings

| ID | Status | Note |
|---|---|---|
| PE15 | fixed | The work is on branch `feat/private-endpoints`, uncommitted as asked. The `mock-data*.md` files are still untracked and must stay out of the commit. |
| PE16 | fixed | Only a row with a lower id competes. Two tests: no deadlock, and the newer row reuses the endpoint once it is ready. |
| PE17 | fixed | Reconcile skips `shared_starter` and confirms with a direct describe before failing a row. Three tests, including a transient describe error. |
| PE18 | fixed | Describe, modify and delete errors now leave the state as it is, so the next poll retries. A row that fails with an AWS endpoint deletes that endpoint, with the reference count check. Six tests. |
| PE19 | fixed | New variable `endpoint_worker_db_username` (required when the feature is on). `<prefix>.root` is refused, `MCP_DB_USERNAME` is wired from the MCP service, and the GRANT comments use prefixed names. |
| PE20 | fixed | The uv source path is `..`. `__pycache__` was a false alarm in round 2: `.gitignore` already covers it. |
| PE21 | fixed | The backend DELETE is a compare-and-set on the state it read, and returns 409 if the row moved. One test. |

### New findings (low, not blocking)

#### PE22: A persistent AWS error retries forever without the user seeing it
- **Problem:** Since PE18, every AWS exception is logged and retried, including permanent ones such as AccessDenied from a policy mistake. A row in `requested`, `creating`, `enabling_dns`, `delete_requested` or `deleting` then stays "in progress" forever. Nothing appears in the events table or the UI. Only `pending_acceptance` has a limit, the 7-day expiry.
- **Suggested fix:** Write a `retry` event with the AWS error code, at most once per error code. Fail the row (with the safe message) after a limit, for example 30 minutes, or immediately for `AccessDenied` / `UnauthorizedOperation`.

#### PE23: Two paths still leave a live endpoint outside the quota
- **`_expire`:** If the AWS delete fails, the row still becomes `expired` (which does not count against the plan) while the endpoint stays.
- **`_handle_delete_requested`:** When a connection still uses the endpoint, the row becomes `failed` while the endpoint stays in use. The backend blocks this case first, so the worker only reaches it if that check is bypassed.
- **Suggested fix:**
  - For `_expire`: retry the delete on the next poll before moving to `expired`.
  - For the delete path: put the row back to its previous state (or `ready`) with an error message, instead of `failed`.

### Next steps (maintainer)
1. Review the diff on `feat/private-endpoints` and commit it. Leave out `docs/design/mock-data*.md`; decide whether `docs/review/` belongs in this commit.
2. Before turning the feature on:
   - Find the TiDB Cloud service-owner account IDs.
   - Create the `<PREFIX>.mcp_endpoint_worker` user and its GRANTs, and store its password in Secrets Manager.
   - Seed `plans` and the `shared_starter` row.
   - Build and push the worker image.
   - Run `terraform plan` yourself and check the IAM policy in it.
3. PE22 and PE23 can be a follow-up.

---

## Round 2 (2026-12-16)

**Verdict: changes requested.**
- 10 of 15 round-1 findings are fixed. PE8 and PE13 are partly fixed, and PE15 is open.
- Two of the fixes introduced new high-severity bugs: PE16 and PE17.
- Round 1 is kept below, unchanged, for reference.

### Checks run

| Check | Result |
|---|---|
| `pytest tests/test_private_endpoints.py tests/test_regional_deployment.py` | 164 passed |
| `ruff check`, `ruff format --check`, `tsc -b` | clean |
| `terraform validate` (both envs), `terraform fmt -check` | clean |
| Round-1 probe `docs/review/probes/probe_pe.py` | all 13 lines `ok` |
| Round-2 probe `docs/review/probes/probe_pe_r2.py` | 2 bugs reproduced (PE16, PE17) |

The IAM policy now follows the AWS PrivateLink example for "Control VPC endpoints creation based on the service owner": network resources have no condition, and the `vpc-endpoint` resource requires `ec2:VpceServiceOwner` and the request tag. `CreateTags` is pinned with `ec2:CreateAction`.

### Status of round-1 findings

| ID | Status | Note |
|---|---|---|
| PE1 | fixed | IAM uses `managed-by` / `mcp-endpoint-worker`, kept in locals beside a comment. |
| PE2 | fixed | Five statements as in design §10, using the account ARN. `AcceptVpcEndpointConnections` was removed. |
| PE3 | fixed | Only `ready` rows are reused, and other in-flight rows are waited on. **The wait creates PE16.** |
| PE4 | fixed | `_delete_endpoint_if_unreferenced` is used by both delete and expiry. |
| PE5 | fixed (worker) / low (backend) | All worker transitions compare-and-set with the lease. Backend DELETE checks the state and returns 409 or 404, and the button is disabled to match. See PE21. |
| PE6 | fixed | Compares against all active rows, and emits EMF per state. **The rewrite creates PE17.** |
| PE7 | fixed | Not-found errors map to `None`; `Unsuccessful` raises. Fixed safe messages, with AWS text in events. |
| PE8 | partly | Explicit `TIDB_HOST` / `TIDB_USERNAME` are wired and root is refused. **The user name lacks the TiDB Cloud prefix: see PE19.** |
| PE9 | fixed | Only live states count. This exposes PE18. |
| PE10 | fixed | Service name pattern, region prefix, cluster type, `_require_enabled`, MFA on DELETE. Validation errors are now 400 app-wide; the frontend does not depend on 422, so this is fine. |
| PE11 | fixed | `endpoint_subnet_ids_by_az` merges the endpoint-only subnets, and the IAM subnet list matches. |
| PE12 | fixed | Lease released after each step; `creating` retries with the same ClientToken. |
| PE13 | partly | See PE20. |
| PE14 | fixed | Timezone handling; `pending_acceptance_expires_at` dropped. |
| PE15 | open | Still uncommitted on `feat/regional-deployment`. |

### New findings

### PE16 (high): Two requests for the same service wait for each other forever
- **Where:** `store.find_competing_endpoint_for_service`, called from `worker._handle_requested`.
- **Problem:** The query treats every non-terminal row as competing, including `requested` rows. When two users (or one user twice) request the same service before either is processed, each row sees the other and returns. Neither is ever created.
- **Repro:** Probe R2-1 shows both rows still `requested` after 5 polls, with 0 creates.
- **Fix:** Only a row with a lower id competes (`AND id < :exclude_id`), so the oldest request proceeds and the newer one waits, then reuses it once it is ready. Add a regression test.

### PE17 (high): Reconciliation marks the shared Starter endpoint failed
- **Where:** `worker._reconcile`.
- **Problem:**
  - `list_managed_endpoints` returns only endpoints tagged `managed-by=mcp-endpoint-worker`.
  - The seeded `shared_starter` row points at the Terraform-created meta DB endpoint, which has no such tag. Every reconcile (the first runs about 10 s after the worker starts) therefore marks it `failed` as "vanished".
  - Every `dedicated` row that reused it is marked `failed` too.
  - After that, no user can link a connection to the shared endpoint, because the backend requires `ready`.
- **Repro:** Probe R2-2 ends with shared_starter=failed and reuser=failed, while our own tagged endpoint stays ready.
- **Fix:**
  - Skip `kind = 'shared_starter'` rows in reconcile.
  - For any other vpce id missing from the tagged list, confirm with `describe_vpc_endpoint(vpce_id)` (returns `None` or `deleted`) before failing it. This also covers reuses of untagged endpoints and DescribeVpcEndpoints eventual consistency right after a create.
  - Add tests for both cases.

### PE18 (medium): Transient AWS errors are terminal, and a failed row can keep a live endpoint outside the quota
- **Problem:**
  - Any exception from `describe_vpc_endpoint` or `describe_service` during `pending_acceptance`, `enabling_dns` or `deleting` (throttling, a network blip) marks the row `failed`. So does an exception from `modify_private_dns` or from a delete.
  - The AWS endpoint still exists in those cases.
  - Since PE9, `failed` rows do not count against the plan. Each such failure frees a quota slot while the endpoint keeps costing money.
  - The still-existing endpoint also holds private DNS for that service, so the next request for the same service gets a duplicate endpoint, and enabling DNS on it fails.
- **Fix:**
  - On describe, modify or delete exceptions, log and leave the state unchanged, so the next poll retries. Optionally fail after N attempts or a time limit.
  - Count rows that still hold a `vpce_id` in a non-deleted state against the plan, or delete the AWS endpoint (with the reference count check) when a row goes to `failed`.

### PE19 (medium): The worker's DB user has no TiDB Cloud prefix
- **Problem:**
  - The meta DB is TiDB Cloud with prefixed users; `terraform.tfvars.example` uses `<PREFIX>.mcp_meta`.
  - The module hard-codes `TIDB_USERNAME = "mcp_endpoint_worker"`, so login fails.
  - `_refuse_unsafe_db_user` only rejects the exact name `root`, not `<PREFIX>.root`.
  - It compares against `MCP_DB_USERNAME`, which nothing sets, so that check never fires.
- **Fix:**
  - Add a variable `endpoint_worker_db_username` (example `<PREFIX>.mcp_endpoint_worker`).
  - Refuse any name whose part after the last `.` is `root`.
  - Set `MCP_DB_USERNAME` from `var.services["tidb-mcp"].environment["TIDB_USERNAME"]` so the second check is live.
  - The DDL GRANT comments should show the prefixed name.

### PE20 (low): Packaging
- `endpoint-worker/pyproject.toml` `[tool.uv.sources] pytidb = { path = "../.." }` points one level above the repo. The repo root is `..`.
- `endpoint-worker/endpoint_worker/__pycache__` is still in the tree.

### PE21 (low): Backend DELETE is check-then-write
- **Problem:** `delete_private_endpoint` reads the state and then writes `delete_requested` without a compare-and-set. The interleavings I traced end safely, because `update_private_endpoint_aws` still records the vpce id. One case does not: if the worker crashes between create and recording the id, the row is deleted without the endpoint, leaving an orphan that is logged but kept.
- **Fix:** Write `WHERE id = :id AND state = :seen` and return 409 on 0 rows.

### Instructions for the implementer
1. Fix PE16 and PE17 first, with regression tests. `docs/review/probes/probe_pe_r2.py` must print `ok` on both lines.
2. Then fix PE18, PE19, PE20 and PE21.
3. Move the work to branch `feat/private-endpoints` (PE15).
4. Same constraints as before: no live AWS, Keycloak, Cloudflare or TiDB Cloud changes; no GRANT; no `terraform apply`; no secrets or tfvars; no push.

---

## Round 1

- Date: 2026-12-16
- Scope: uncommitted work on jay-ws `/home/ubuntu/workspace/tidb-mcp`, against `docs/design/private-endpoints.md`.
  - `endpoint-worker/`
  - `pytidb/ext/mcp/store.py`
  - admin backend and frontend
  - `deploy/terraform` (new module `mcp-endpoint-worker`, env wiring)
  - DDL and tests
- **Verdict: changes requested.** 5 high, 7 medium and 3 low findings.

### Checks run

| Check | Result |
|---|---|
| `pytest tests/test_private_endpoints.py tests/test_regional_deployment.py` | 152 passed |
| `ruff check`, `ruff format --check` | clean |
| `tsc -b` (frontend) | clean |
| `terraform validate` (both envs), `terraform fmt -check` | clean |
| Probe `probe_pe.py`: worker driven by the test's own `_FakeMeta` and `_FakeAws`, plus the real `AwsClient` on botocore stubs | 13 bugs reproduced (below). Rerun from the repo root: `PYTHONPATH=endpoint-worker uv run python docs/review/probes/probe_pe.py`; every line should print `ok` once fixed |

### What is good

- The admin backend and the MCP server get no EC2 permission. The worker has no ingress and no port.
- The backend scopes every row by `sub`, and a foreign id returns 404. The shared starter row cannot be deleted.
- The worker checks the plan limit again and checks the owner allowlist. An empty allowlist rejects everything, and Terraform requires owner ids when the feature is enabled.
- No secrets, tfvars or `.env` files were added, and no live AWS or DB call was made.

### High

#### PE1: The IAM tag key does not match the code, so every create, modify and delete is denied
- **Where:** `modules/mcp-endpoint-worker/main.tf:94-130` and `endpoint_worker/aws.py:19-21`.
- **Problem:** The code tags endpoints `managed-by=mcp-endpoint-worker` and `mcp:request-id`, as the design specifies. The policy requires `aws:RequestTag/mcp:owner = endpoint-worker` and `aws:ResourceTag/mcp:owner`. `CreateVpcEndpoint` returns AccessDenied, so the feature cannot work.
- **Fix:** Use `managed-by` / `mcp-endpoint-worker` in all three statements. Add a test that renders the policy JSON (or greps it) and asserts it uses the same key and value as `aws.py`.

#### PE2: The task policy is both too broad and incomplete (design §10 not followed)
- **Where:** `modules/mcp-endpoint-worker/main.tf:84-131`.
- **Too broad:**
  - `ec2:CreateTags` has no `ec2:CreateAction = CreateVpcEndpoint` condition. Once PE1 is fixed, the worker can put the owner tag on **any** VPC endpoint in the account, for example the Terraform-managed meta DB endpoint or another team's endpoint, and then modify or delete it.
  - There is no `ec2:VpceServiceOwner` condition, so endpoints to any service can be created.
  - Subnets and the security group are not pinned to ours.
- **Incomplete:**
  - `CreateVpcEndpoint` is also authorized against the `subnet`, `security-group` and `vpc-endpoint-service` resources. Those ARNs are missing, so it is denied even with the right tag.
  - `ec2:AcceptVpcEndpointConnections` is a service-provider action and is not needed. Remove it.
  - ARNs use account `*`. Use the current account.
- **Fix:** Implement the five statements from design §10: Read; CreateOnlyTiDBCloudEndpointsWithOurTag (`ec2:VpceServiceOwner` in `var.tidb_cloud_service_owner_ids` plus the request tag); CreateOnlyInOurNetwork (our VPC, our endpoint subnets, the customer-endpoints SG); TagOnlyAtCreate; ModifyDeleteOnlyOurs. Check each condition key against the EC2 service authorization reference.

#### PE3: Reuse picks up endpoints that are not ready
- **Where:** `store.py` `find_private_endpoint_for_service`, used by `worker.py:192-203`.
- **Problem:** The query matches any row that is not deleted and has a `vpce_id`. A second request for the same service is marked **ready** at once even when the existing row is `pending_acceptance` (TiDB Cloud never accepted it), `expired`, `failed`, `rejected`, `delete_requested` or `deleting`. Probe P1 and P1b reproduce all six cases.
- **Fix:** Reuse only `state = 'ready'`. If another row for the same service is still in progress, keep the new row waiting until that row settles. Do not create a second endpoint, because private DNS would clash.

#### PE4: Expiry deletes an AWS endpoint that another row still uses
- **Where:** `worker.py:413-427`.
- **Problem:** `_expire` calls `delete_vpc_endpoint` without the reference count check that `_handle_delete_requested` does. Together with PE3, user A's pending row expires and deletes the endpoint that user B's row reports as ready (probe P2).
- **Fix:** Route every AWS delete through one helper that checks `count_private_endpoints_by_vpce` and deletes only when this is the last row.

#### PE5: State writes are not compare-and-set; deletes can be lost or resurrect rows
- **Problem:**
  - `set_private_endpoint_state` updates unconditionally.
  - If the user's DELETE lands while the worker is inside `_handle_requested`, the worker then writes `pending_acceptance` over `delete_requested`, and the delete is lost (probe P4).
  - The backend `delete_private_endpoint` accepts any state, including `deleted`. `_owned_private_endpoint` does not exclude deleted rows, so a deleted row can be put back to `delete_requested`. It also accepts `creating` and `deleting`.
  - The frontend delete button is enabled in every state.
  - Reconciliation calls `_fail` without holding the lease.
- **Fix:**
  - Make every transition `UPDATE … WHERE id = :id AND state = :expected` (and `lease_owner = :me` for the worker), and check the row count.
  - Backend: allow DELETE only from `requested`, `pending_acceptance`, `ready`, `failed`, `rejected` and `expired`. Return 409 otherwise and 404 for `deleted`.
  - Frontend: disable the delete button to match.

### Medium

#### PE6: Reconciliation compares against the wrong set of rows
- **Where:** `worker.py:324-361`.
- **Problem:**
  - It uses `list_actionable_private_endpoints`, which excludes `ready`. Every ready endpoint is therefore logged as an orphan, and a ready endpoint that disappeared from AWS is never noticed (probe P3).
  - A `deleting` row whose endpoint is gone is marked `failed` instead of `deleted`.
  - `EndpointsByState` is emitted as a dict. CloudWatch embedded metric format (EMF) requires numeric values, so the metric is dropped (probe P3b).
- **Fix:** Compare against all non-deleted rows that have a `vpce_id`. A ready row whose endpoint vanished becomes `failed`; a `deleting` row becomes `deleted`. Emit one metric per state.

#### PE7: AWS "not found" and partial failures are handled wrongly
- **Where:** `aws.py`.
- **Problem (probe P5):**
  - `DescribeVpcEndpointServices` and `DescribeVpcEndpoints` raise `InvalidServiceName` and `InvalidVpcEndpointId.NotFound`; they never return an empty list.
  - As a result, an unknown service becomes `failed`, with the raw AWS error text shown to the user, instead of `rejected`.
  - A `deleting` row whose endpoint has been purged raises on every tick forever, and so does `_handle_in_progress`.
  - `DeleteVpcEndpoints` reports refusals in `Unsuccessful` without raising. The code ignores that, so the row moves to `deleting` while the endpoint still exists, and it stays there.
- **Fix:** Map the not-found codes to `None`. Raise when `Unsuccessful` is non-empty. Store only fixed, safe messages in `error_message` and put the AWS text in the events table.

#### PE8: The worker's DB identity is not wired; it falls back to root or the MCP user
- **Problem:**
  - `__main__.py` uses `connect_meta_client()`, which defaults to `TIDB_HOST=127.0.0.1` and `TIDB_USERNAME=root`. `Settings.tidb_*` is read but never used.
  - The Terraform env sets neither `TIDB_HOST` nor `TIDB_USERNAME`.
  - `terraform.tfvars.example` says the worker "needs the same DB credentials as the MCP server". That contradicts the separate least-privilege `mcp_endpoint_worker` user, which design §5 marks MUST and the DDL documents.
- **Fix:**
  - Set `TIDB_HOST` (the meta DB private DNS name) and `TIDB_USERNAME=mcp_endpoint_worker` in the module environment. Keep only the password in Secrets Manager.
  - Correct the example comment.
  - Refuse to start when the user is `root` or equals the MCP server's user.

#### PE9: Failed, rejected and expired rows use up plan quota
- **Problem:** `count_dedicated_endpoints` counts every row except `deleted`, in both the backend and the worker. A user on `pro` with 3 failed attempts cannot create anything until they delete those rows.
- **Fix:** Count only live states: `requested` through `ready`, plus `delete_requested` and `deleting`. Alternatively, keep the current rule and say so in the UI. This is your call.

#### PE10: Backend input validation is missing
- **Problem:**
  - `service_name` format and region are not checked. Design §6 asks for `^com\.amazonaws\.vpce\.<region>\.vpce-svc-[0-9a-f]{17}$` and a 400 response.
  - `cluster_type` accepts any string except `starter`.
  - `GET /api/private-endpoints/{id}` does not call `_require_enabled`.
  - `DELETE` uses `get_subject`, while `POST` uses `get_subject_mfa`.
- **Fix:** Use pydantic validators. Make the MFA choice consistent and document it.

#### PE11: Endpoint subnets omit the endpoint-only AZs
- **Problem:** `ENDPOINT_SUBNETS_BY_AZ` is `private_subnet_ids_by_az`, the service AZs only. A cluster whose service is only in another AZ (for example us-east-1d, where the meta DB endpoint lives) is rejected with "No overlapping availability zone".
- **Fix:** Merge in the endpoint-only subnets, as design §9 specifies.

#### PE12: The lease is never released, and crash recovery in `creating` gives up
- **Problem:**
  - Every transition waits for the 60 s lease TTL, so a row takes 3 minutes or more to reach ready after acceptance.
  - A `creating` row with no endpoint found by tag is marked `failed`, although calling `CreateVpcEndpoint` again with the same `ClientToken` is safe.
- **Fix:** Release the lease at the end of each step (the compare-and-set from PE5 already prevents double processing). In `creating`, retry the create with the same token.

### Low

#### PE13: Packaging and tests
- `endpoint-worker/pyproject.toml` declares `pytidb[mcp] @ file:///..`, which is not a valid file URL. The Dockerfile works only because it installs with `--no-deps`.
- `endpoint-worker/endpoint_worker/__pycache__` is present in the source tree.
- `aws.py` has no tests (see PE7), and there is no test for the IAM policy (see PE1 and PE2).

#### PE14: Small correctness and documentation issues
- `_private_endpoint_out` has a wrong comment ("7 days from ready_at"), and `pending_acceptance_expires_at` is always `None`. Compute it from `requested_at` plus the timeout, or drop the field.
- `requested_at` is assumed to be UTC.

#### PE15: Process
- The work is uncommitted on `feat/regional-deployment`. Design §15 asked for a new branch `feat/private-endpoints`.
- `docs/design/mock-data*.md` are untracked and unrelated. Keep them out of this commit.

### Instructions for the implementer
1. Fix PE1–PE5 first, and add a regression test for each probe case (P1–P5).
2. Then fix PE6–PE12.
3. Constraints: no live AWS, Keycloak, Cloudflare or TiDB Cloud changes; no GRANT; no `terraform apply`; no secrets or tfvars; no push.
