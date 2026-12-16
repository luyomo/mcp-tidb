# Private Endpoints for TiDB Cloud: Specification

Status: proposed · 2026-12-16 · Scope: `admin-web`, new `endpoint-worker/`, `docs/ddl`, `deploy/terraform`

This document is the implementation brief for letting a user connect the regional MCP
server to their TiDB Cloud cluster over AWS PrivateLink, from the admin page. It builds on
[regional-deployment.md](regional-deployment.md) (one stack per region, meta DB per region,
ownership by `sub`) and does not change the credential scheme in
[credential-protection.md](credential-protection.md).

Key words MUST / SHOULD / MAY are used as in RFC 2119.

---

## 1. Decisions (already made)

| # | Decision |
|---|---|
| P1 | Private endpoints get their **own panel** in the admin page (Network → Private endpoints). The connection form only *selects* a ready endpoint; it never creates one. |
| P2 | AWS changes are made by an **isolated endpoint worker** (its own ECS service, task role and security group). The admin backend and the MCP server get **no EC2 write permission**. |
| P3 | The admin backend and the worker talk through a **request table in the meta DB** (pull model). The worker exposes **no network port**. |
| P4 | The worker **re-validates every request** (owner allowlist, region, plan limits). It never trusts the admin backend's checks. |
| P5 | Endpoints are **per region**: each region's worker manages only its own VPC. Cross-region requests are rejected. |
| P6 | Private endpoints are a **plan feature** with per-user limits (section 8). |
| P7 | The design MUST stay portable to EKS (section 11): no ECS-only APIs in code, all IDs from configuration. |

### Why the pull model (P3)

The user asked whether "the backend will send the request to this container". It does, but
**indirectly**: the backend inserts a row; the worker polls and claims it.

| | Push (backend → worker HTTP) | Pull (meta DB request table) — chosen |
|---|---|---|
| Worker attack surface | A listening port, plus auth between services | **No inbound port at all** |
| If the admin backend is compromised | Attacker can call the worker API directly | Attacker can only insert rows, which the worker re-validates (P4) and limits (P6) |
| Worker down | Requests fail; backend needs retry logic | Requests wait in the table; nothing is lost |
| Long AWS steps (minutes, waits for TiDB Cloud acceptance) | Needs callbacks or polling anyway | Natural: state lives in the row |
| Audit trail | Extra work | The rows and events table are the trail |
| EKS | Needs a Service + network policy | Unchanged |

SQS would also work, but the meta DB already exists in every region, is reached privately,
and holds the state the UI needs, so no new infrastructure is added.

## 2. Background: what TiDB Cloud needs (from the TiDB Cloud docs, 2026-12)

| Cluster type | Endpoint service | TiDB Cloud side | Private DNS |
|---|---|---|---|
| Starter / Essential (shared model) | **One per region**, shared by all such clusters | Nothing, unless the cluster has Authorized Networks rules (then allow our `vpce-…`) | Yes |
| Essential (exclusive model, created on/after 2026-07-01) | One per cluster | Nothing | Yes (enable after creation) |
| Dedicated | One per cluster | User pastes our **VPC endpoint ID** into the TiDB Cloud console. No API is documented. | Yes (enable after acceptance) |
| Premium | One per instance | Same as Dedicated (console only) | Yes |

All types: **same region only**. Sources:
`docs.pingcap.com/tidbcloud/set-up-private-endpoint-connections-serverless/`,
`…/set-up-private-endpoint-connections/`, `…/connect-to-premium-via-aws-private-endpoint`.

Important consequence: each regional VPC **already has** the shared Starter endpoint (the meta
DB endpoint, e.g. `vpce-0895f7f99124f76d4` in us-east-1, private DNS on). Creating a second
endpoint for the same Starter service in the same VPC would clash on private DNS. So the
Starter/Essential-shared case MUST reuse that endpoint (section 4.1), not create one.

## 3. Architecture (per region)

```
 Browser ──► mcp-admin-<region>.tidbkit.com ──► admin backend (mcp-admin)
                                                   │ INSERT/UPDATE private_endpoints (state=requested / delete_requested)
                                                   ▼
                                    meta DB (private endpoint, :4000)
                                                   ▲
                                                   │ poll + claim (lease), write state/events
                                     endpoint worker (1 task, no ports, own task role)
                                                   │ EC2 API (via NAT): Describe/Create/Modify/Delete VPC endpoints
                                                   ▼
                     customer endpoints (Interface, in the MCP VPC, SG "customer-endpoints")
                                                   ▲ TCP 4000
 Claude ──► mcp-<region>.tidbkit.com ──► tidb-mcp ─┘  (connects to the private DNS name of the user's cluster)
```

## 4. Behaviour

### 4.1 Endpoint kinds

| `kind` | Created by | Owner (`sub`) | Notes |
|---|---|---|---|
| `shared_starter` | Terraform (existing meta DB endpoint) | `__system__` | One row per region, seeded at deploy time. Visible to every user, read-only, never deleted by the worker. |
| `dedicated` | Worker | the requesting user | Dedicated, Premium and exclusive Essential. One row per (user, service name). |

If two users ask for the same Dedicated service name, each gets their own row; the worker
SHOULD detect the existing AWS endpoint for that service in the VPC and **reuse** it
(reference count by rows) instead of creating a duplicate, because a duplicate would clash on
private DNS. Reuse is only allowed when the service owner check passes (4.3).

### 4.2 State machine (`private_endpoints.state`)

```
requested ─► validating ─► creating ─► pending_acceptance ─► enabling_dns ─► ready
                 │             │               │                   │
                 └─► rejected  └─► failed      ├─► rejected        └─► failed
                                               └─► expired (no acceptance in 7 days; endpoint deleted)

ready / failed / rejected / expired ─(user deletes)─► delete_requested ─► deleting ─► deleted
```

- `validating`: worker checks the request (4.3).
- `creating`: `CreateVpcEndpoint` sent, `vpce_id` stored.
- `pending_acceptance`: AWS state `pendingAcceptance`. The UI shows the `vpce_id` and the
  "paste into TiDB Cloud" instructions. For services that do not require acceptance this
  state is skipped.
- `enabling_dns`: AWS state `available`; worker calls `ModifyVpcEndpoint PrivateDnsEnabled=true`.
- `ready`: private DNS on; `private_dns_names` recorded. Only `ready` endpoints can be
  selected in the connection form.
- `rejected`: AWS state `rejected` (TiDB Cloud refused) or validation failed with a user error.
- `failed`: unexpected AWS error; `error_message` explains; user may delete and retry.
- `expired`: `pending_acceptance` longer than `ENDPOINT_ACCEPTANCE_TIMEOUT` (default 7 days);
  the worker deletes the AWS endpoint to stop the cost.

### 4.3 Validation (worker, authoritative)

For `requested` rows the worker MUST, in this order:

1. Region: the service name is `com.amazonaws.vpce.<deployment region>.vpce-svc-…`.
2. `DescribeVpcEndpointServices(ServiceNames=[…])` succeeds (service exists and is visible).
3. **Owner allowlist**: the service `Owner` is in `ENDPOINT_ALLOWED_SERVICE_OWNERS`
   (TiDB Cloud's AWS account IDs). Otherwise `rejected` with
   "This service is not a TiDB Cloud endpoint service."
4. AZ overlap: at least one of the service's AZs has a configured subnet
   (`ENDPOINT_SUBNETS_BY_AZ`). Otherwise `rejected` with the list of supported AZs, and log a
   hint for the operator (add an endpoint-only subnet via `endpoint_only_azs`).
5. Private DNS clash: no other endpoint in the VPC (ours or Terraform's) has private DNS on for
   the same private DNS name. If one exists for the same service, reuse it (4.1).
6. Plan limit (section 8): the user's count of non-deleted `dedicated` rows is within the limit.

The admin backend SHOULD run checks 1, 3 (format only) and 6 for fast feedback, but the
worker's result is the one that counts.

### 4.4 Worker loop

- Poll every `ENDPOINT_POLL_SECONDS` (default 10 s) for rows in an actionable state whose lease
  is free or expired.
- **Claim** with an optimistic update, so more than one worker replica is safe (EKS):
  `UPDATE private_endpoints SET lease_owner=:me, lease_until=NOW()+INTERVAL 60 SECOND
   WHERE id=:id AND state=:state AND (lease_until IS NULL OR lease_until < NOW())`
  and act only if one row changed. (Do not rely on `SKIP LOCKED`.)
- **Idempotency**: `CreateVpcEndpoint` MUST pass `ClientToken = request_uuid` and tag
  `mcp:request-id = request_uuid`. After a crash in `creating` with no `vpce_id`, look the
  endpoint up by that tag before creating again.
- Each transition writes one row to `private_endpoint_events`.
- Poll AWS state for `creating` / `pending_acceptance` / `enabling_dns` / `deleting` rows at
  most every 30 s per row.
- **Reconciliation** every 10 min: `DescribeVpcEndpoints` filtered by
  `tag:managed-by = mcp-endpoint-worker`. Rows whose endpoint vanished → `failed`
  ("deleted outside the worker"). Tagged endpoints with no row → log + metric
  `OrphanEndpoints` (do **not** auto-delete).
- **Heartbeat**: touch `/tmp/heartbeat` every loop; the ECS health check fails if it is older
  than 120 s.

### 4.5 AWS calls

| Step | Call | Key parameters |
|---|---|---|
| Validate | `DescribeVpcEndpointServices` | `ServiceNames=[name]` → `Owner`, `AvailabilityZones`, `PrivateDnsNames`, `AcceptanceRequired` |
| Clash / reuse | `DescribeVpcEndpoints` | `Filters: vpc-id, service-name` |
| Create | `CreateVpcEndpoint` | `VpcEndpointType=Interface`, `VpcId`, `ServiceName`, `SubnetIds` (one per overlapping AZ), `SecurityGroupIds=[customer-endpoints SG]`, `PrivateDnsEnabled=false`, `ClientToken`, `TagSpecifications` (below) |
| Watch | `DescribeVpcEndpoints` | `VpcEndpointIds=[vpce]` → `State` |
| DNS | `ModifyVpcEndpoint` | `PrivateDnsEnabled=true` (only after `available`) |
| Delete | `DeleteVpcEndpoints` | only when no non-deleted row references the `vpce_id` |

Tags on every endpoint: `managed-by=mcp-endpoint-worker`, `mcp:region`, `mcp:request-id`,
`mcp:endpoint-row`, `Name=mcp-<short>-pe-<row id>`. Do **not** put the user's `sub` or email in
tags (tags are visible in billing exports); the row id is enough.

## 5. Meta DB (`docs/ddl/yomo_mcp_meta.sql`)

```sql
CREATE TABLE IF NOT EXISTS private_endpoints (
    id                BIGINT       NOT NULL AUTO_INCREMENT,
    request_uuid      CHAR(36)     NOT NULL                COMMENT 'Idempotency token for CreateVpcEndpoint',
    sub               VARCHAR(255) NOT NULL                COMMENT 'Owner sub, or __system__ for shared_starter',
    region            VARCHAR(64)  NOT NULL,
    kind              VARCHAR(32)  NOT NULL                COMMENT 'shared_starter | dedicated',
    cluster_type      VARCHAR(32)  NOT NULL                COMMENT 'starter | essential | dedicated | premium',
    display_name      VARCHAR(255) NOT NULL,
    service_name      VARCHAR(255) NOT NULL,
    state             VARCHAR(32)  NOT NULL DEFAULT 'requested',
    vpce_id           VARCHAR(64)      NULL,
    private_dns_names JSON             NULL                COMMENT 'From DescribeVpcEndpointServices once ready',
    az_count          INT              NULL                COMMENT 'For cost reporting',
    error_message     VARCHAR(1024)    NULL                COMMENT 'Safe to show to the user',
    lease_owner       VARCHAR(128)     NULL,
    lease_until       TIMESTAMP        NULL,
    requested_at      TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    ready_at          TIMESTAMP        NULL,
    deleted_at        TIMESTAMP        NULL,
    updated_at        TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uk_pe_request (request_uuid),
    KEY idx_pe_sub (sub),
    KEY idx_pe_state (state, lease_until)
) COMMENT 'TiDB Cloud private endpoints in this region (requests + state)';

CREATE TABLE IF NOT EXISTS private_endpoint_events (
    id          BIGINT       NOT NULL AUTO_INCREMENT,
    endpoint_id BIGINT       NOT NULL,
    at          TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    actor       VARCHAR(255) NOT NULL COMMENT 'sub of the user, or worker:<task id>',
    action      VARCHAR(64)  NOT NULL COMMENT 'requested | state:<from>-><to> | delete_requested | reconcile',
    detail      VARCHAR(1024)    NULL,
    PRIMARY KEY (id),
    KEY idx_pe_events_endpoint (endpoint_id)
) COMMENT 'Audit trail for private endpoints';

CREATE TABLE IF NOT EXISTS plans (
    code                    VARCHAR(32) NOT NULL,
    max_private_endpoints   INT         NOT NULL DEFAULT 0 COMMENT 'Dedicated endpoints per user per region',
    PRIMARY KEY (code)
) COMMENT 'Plan entitlements';

CREATE TABLE IF NOT EXISTS account_plans (
    sub        VARCHAR(255) NOT NULL,
    plan_code  VARCHAR(32)  NOT NULL,
    updated_at TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (sub)
) COMMENT 'Which plan a user is on; users without a row get DEFAULT_PLAN';

-- connections: link a profile to the endpoint it is reached through.
-- ALTER TABLE connections ADD COLUMN IF NOT EXISTS private_endpoint_id BIGINT NULL
--   COMMENT 'private_endpoints.id when reached over PrivateLink; NULL = public';
```

Seed per region (operator, once): `INSERT INTO plans VALUES ('free',0),('pro',3)` and one
`shared_starter` row for the existing meta DB endpoint (`sub='__system__'`, `state='ready'`,
its `vpce_id`, `service_name` and private DNS names). Add a migration note like the existing
ones (section at the bottom of the DDL file).

**Separate DB users (MUST):**

| User | Grants |
|---|---|
| admin backend (existing) | add `SELECT, INSERT, UPDATE` on `private_endpoints`; `INSERT` on `private_endpoint_events`; `SELECT` on `plans`, `account_plans` |
| **endpoint worker (new)** | `SELECT, UPDATE` on `private_endpoints`; `INSERT` on `private_endpoint_events`; `SELECT` on `plans`, `account_plans`, and `SELECT (id, private_endpoint_id)` on `connections` (for the delete-in-use check). **No access** to `connection_users`, `api_keys`, `user_keys`. |

Document the `GRANT` statements in the DDL file; do not run them.

## 6. Admin backend (`admin-web/backend`)

All routes are under the existing auth (MFA as configured) and use the caller's `sub` from the
token. Ownership is checked in SQL (`WHERE sub = :sub` or `kind='shared_starter'`), and a
foreign id returns 404 exactly like a missing one (same rule as R35).

| Method / path | Behaviour |
|---|---|
| `GET /api/private-endpoints` | The caller's rows in this region plus the region's `shared_starter` row; excludes `deleted`. Includes `used_by` (count of the caller's connections). |
| `GET /api/private-endpoints/options` | `{region, plan, limit, used, allowed_cluster_types, shared_starter: {id, private_dns_names}}` |
| `POST /api/private-endpoints` | Body `{display_name, cluster_type, service_name}`. Validates format and region, plan limit, and at most 2 rows of the caller in `requested`/`validating`/`creating`. Inserts `state=requested` with a new `request_uuid`; writes an event. Returns 202 with the row. `cluster_type=starter` (or essential shared) is refused with a message pointing to the shared endpoint. |
| `GET /api/private-endpoints/{id}` | One row (owned or shared). |
| `DELETE /api/private-endpoints/{id}` | 409 if any of the caller's connections use it; 403 for `shared_starter`; otherwise `state=delete_requested`, event, 202. |

**Connections:** `POST/PUT` connection accepts `private_endpoint_id`. When set, the endpoint
MUST be `ready`, owned by the caller or `shared_starter`, and in this region; the connection's
`endpoint` host MUST match one of the endpoint's `private_dns_names` (wildcards in the service's
DNS names are matched as suffixes). `is_public` is forced to 0.

New settings (`MCP_ADMIN_` prefix, like the others): `PRIVATE_ENDPOINTS_ENABLED` (default
false), `DEFAULT_PLAN` (default `free`).

## 7. Admin frontend (`admin-web/frontend`)

- New page **Private endpoints** (`pages/PrivateEndpointsPage.tsx`), linked next to
  Connections. Hidden when `PRIVATE_ENDPOINTS_ENABLED` is false.
- List: name, cluster type, service name, state badge, `vpce_id` (copy button), private DNS
  name, used by, created. The `shared_starter` row is shown first, labelled "Shared (TiDB
  Cloud Starter, this region)", without delete.
- Create form (`components/PrivateEndpointForm.tsx`): display name, cluster type, service name
  (placeholder `com.amazonaws.vpce.<region>.vpce-svc-…`), plan usage ("1 of 3 used").
- State-specific help:
  - `pending_acceptance`: "Copy this endpoint ID and add it in TiDB Cloud → your cluster →
    Networking → Private Endpoint (Create AWS Private Endpoint Connection)." Show how long
    until it expires.
  - `rejected` / `failed`: show `error_message`, offer Delete.
  - `ready`: show the host to use and a button "Use in a new connection".
- Refresh: poll every 10 s while any row is in a non-final state; stop otherwise.
- Connection form: new **Network** select: *Public* | each `ready` endpoint. Picking an
  endpoint pre-fills the host from its private DNS name (Starter: the user still checks the
  host shown in their TiDB Cloud console) and shows a note for Starter clusters: "Your
  cluster's AZ must be one of: …; Authorized Networks, if set, must allow `vpce-…`."
- Use the existing 401 guard / "Sign in again" handling (`useApiErrorHandler`).

## 8. Plans

- `plans.max_private_endpoints` limits **dedicated** endpoints per user per region.
  `shared_starter` use is free and unlimited.
- Default seed: `free` = 0, `pro` = 3. Users without an `account_plans` row get `DEFAULT_PLAN`.
- Enforced in the backend (fast feedback, 403 with a clear message) **and** in the worker
  (authoritative, `rejected` with "Plan limit reached").
- Billing is out of scope; `az_count`, `ready_at` and `deleted_at` give usage per endpoint.
- Plan changes are made by an operator in SQL for now (no UI).

## 9. Endpoint worker (`endpoint-worker/`, new)

- Python 3.12, `boto3`, `pymysql` (or SQLAlchemy like the rest of the repo), no web framework.
  Own `pyproject.toml`/`Dockerfile`; image `emaxchou/tidb-mcp-endpoint-worker:<tag>`.
- Entry point: `python -m endpoint_worker`; runs the loop in 4.4 until SIGTERM, then finishes
  the current step and exits.
- Configuration (environment only, no ECS metadata):

| Variable | Example |
|---|---|
| `REGION` | `us-east-1` |
| `VPC_ID` | from Terraform |
| `ENDPOINT_SUBNETS_BY_AZ` | `{"us-east-1a":"subnet-…","us-east-1d":"subnet-…"}` (private + endpoint-only subnets) |
| `ENDPOINT_SECURITY_GROUP_ID` | the `customer-endpoints` SG |
| `ENDPOINT_ALLOWED_SERVICE_OWNERS` | comma-separated TiDB Cloud AWS account IDs (maintainer fills in; see 13) |
| `ENDPOINT_ACCEPTANCE_TIMEOUT` | `7d` |
| `ENDPOINT_POLL_SECONDS` | `10` |
| `TIDB_HOST`, `TIDB_PORT`, `TIDB_USERNAME`, `TIDB_DATABASE` | meta DB, **worker DB user** |
| `TIDB_PASSWORD` | Secrets Manager `tidb-mcp/<short>/endpoint-worker` |

- Logs: JSON lines with row id, request uuid, state transition; never log secrets.
- Metrics (CloudWatch embedded metric format in logs is enough): `EndpointsByState`,
  `OrphanEndpoints`, `WorkerLoopErrors`.

## 10. Infrastructure (`deploy/terraform`)

New module `modules/mcp-endpoint-worker` (like `mcp-cloudflared`, because its IAM policy needs
network IDs that `tfvars` cannot know):

- ECS task definition + service: `desired_count = 1`, no port mappings, not in Service
  Connect, health check on the heartbeat file, `force_new_deployment = true` (same pattern as
  R26).
- Security group `…-endpoint-worker-sg`: **no ingress**; egress 443 (EC2 API via NAT) and 4000
  to the meta DB endpoint SG. Add it to the meta DB endpoint's allowed clients.
- Security group `…-customer-endpoints-sg` (in `mcp-network` or this module): ingress TCP 4000
  from `var.customer_endpoint_client_sg_ids` (default: the `tidb-mcp` service SG). A variable,
  not a hard-coded reference, so EKS node/pod SGs can be added later.
- Task role policy (sketch; verify every action and condition key against the AWS Service
  Authorization Reference for Amazon EC2 before applying):

```hcl
data "aws_iam_policy_document" "worker" {
  statement {
    sid       = "Read"
    actions   = ["ec2:DescribeVpcEndpoints", "ec2:DescribeVpcEndpointServices",
                 "ec2:DescribeSubnets", "ec2:DescribeAvailabilityZones"]
    resources = ["*"]
  }
  statement {
    sid       = "CreateOnlyTiDBCloudEndpointsWithOurTag"
    actions   = ["ec2:CreateVpcEndpoint"]
    resources = ["arn:aws:ec2:${region}:${account}:vpc-endpoint/*"]
    condition { test = "StringEquals"  variable = "ec2:VpceServiceOwner"         values = var.allowed_service_owners }
    condition { test = "StringEquals"  variable = "aws:RequestTag/managed-by"    values = ["mcp-endpoint-worker"] }
  }
  statement {
    sid       = "CreateOnlyInOurNetwork"
    actions   = ["ec2:CreateVpcEndpoint"]
    resources = concat(
      ["arn:aws:ec2:${region}:${account}:vpc/${var.vpc_id}",
       "arn:aws:ec2:${region}:${account}:security-group/${var.customer_endpoints_sg_id}"],
      [for s in var.endpoint_subnet_ids : "arn:aws:ec2:${region}:${account}:subnet/${s}"])
  }
  statement {
    sid       = "TagOnlyAtCreate"
    actions   = ["ec2:CreateTags"]
    resources = ["arn:aws:ec2:${region}:${account}:vpc-endpoint/*"]
    condition { test = "StringEquals" variable = "ec2:CreateAction" values = ["CreateVpcEndpoint"] }
  }
  statement {
    sid       = "ModifyDeleteOnlyOurs"
    actions   = ["ec2:ModifyVpcEndpoint", "ec2:DeleteVpcEndpoints"]
    resources = ["arn:aws:ec2:${region}:${account}:vpc-endpoint/*"]
    condition { test = "StringEquals" variable = "aws:ResourceTag/managed-by" values = ["mcp-endpoint-worker"] }
  }
}
```

  The Terraform-managed meta DB endpoint does **not** carry `managed-by=mcp-endpoint-worker`,
  so the worker can never modify or delete it.
- Secrets: `tidb-mcp/<short>/endpoint-worker` (DB password only), read by the execution role.
- Env wiring in `envs/<region>/main.tf`: `module "endpoint_worker"` with
  `count = var.private_endpoints_enabled ? 1 : 0`; new variables
  `private_endpoints_enabled` (default false), `endpoint_worker_image`,
  `tidb_cloud_service_owner_ids` (validation: non-empty when enabled; no `REPLACE`).
- Destroy: endpoints created by the worker are not in Terraform state and block
  `terraform destroy` of the VPC. Add a README step: set every row to `delete_requested`, wait
  for `deleted`, then destroy. Note it next to the R26 notes.
- `terraform.tfvars.example` for both regions; README section.

## 11. EKS readiness

| Concern | Rule for this work |
|---|---|
| AWS credentials | Use the default boto3 credential chain only. On EKS the same policy is attached to a Pod Identity / IRSA role. |
| Configuration | Everything from environment variables (section 9). No ECS task metadata, no Service Connect names in the worker. |
| Replicas | Leasing (4.4) makes 2+ replicas safe; ECS still runs 1. |
| Security groups | Allowed client SGs are a variable (section 10); EKS adds node or pod SGs there. |
| Alternative | On EKS the ACK EC2 controller (`VPCEndpoint` resource) could replace the boto3 calls; keep the AWS calls in one module (`endpoint_worker/aws.py`) so that swap stays small. |
| Known blocker elsewhere | `tidb-mcp` still must run exactly one task (in-memory unlock state, D8). Not changed here. |

## 12. Tests (all without live AWS or TiDB)

- Worker: state machine table test for every transition (stubbed boto3 with `botocore.stub.Stubber`
  or moto); idempotent create after a crash; owner not allowlisted → `rejected`; no AZ
  overlap → `rejected`; DNS clash → reuse; acceptance timeout → `expired` + delete; delete
  blocked while a connection uses it; lease claim race (two workers, one wins); reconciliation
  marks vanished endpoints `failed` and counts orphans without deleting.
- Admin backend: ownership (two subs; foreign id → 404), plan limit, pending-request limit,
  `shared_starter` not deletable, delete in use → 409, connection save requires `ready` +
  matching host.
- Frontend: `tsc -b` and lint clean.
- Terraform: `fmt -check`, `validate` for both envs with `private_endpoints_enabled` true and
  false.
- Existing suites stay green (`tests/test_regional_deployment.py`, ruff check/format).

## 13. Open items for the maintainer (do not guess)

1. **TiDB Cloud service owner account IDs** per region for `ENDPOINT_ALLOWED_SERVICE_OWNERS`.
   Get them with `DescribeVpcEndpointServices` on a known TiDB Cloud service name (for example
   the meta DB's Starter service) and read `Owner`. Confirm with TiDB Cloud support whether
   Dedicated/Premium services use the same accounts.
2. Plan names and limits (`free`/`pro`, 0/3 are placeholders).
3. Whether the TiDB Cloud API can accept Dedicated/Premium endpoint connections; if yes, a later
   phase can automate step "paste the endpoint ID".

## 14. Phases

| Phase | Content | Done when |
|---|---|---|
| 1 | DDL, worker (create/watch/DNS/delete, validation, leasing, events), Terraform module, admin API + page + connection Network select, `shared_starter` seed, tests | A Dedicated endpoint can be requested, accepted in TiDB Cloud, reach `ready`, and be used by a connection in a local/stubbed test; all checks green |
| 2 | Plans enforcement end to end, reconciliation, metrics, acceptance timeout | Limits enforced in both places; orphan metric emitted |
| 3 | Operator docs, destroy procedure, alarms (orphans, worker loop errors, 80 % of the VPC endpoint quota) | README and runbook updated |

## 15. Instructions for the implementer

1. Work on a new branch from `feat/regional-deployment` (e.g. `feat/private-endpoints`).
2. Implement phase 1 first; write the worker state-machine tests before the worker.
3. Develop and test locally per `docs/local-testing.md`; the worker must run locally against a
   local meta DB with boto3 stubbed (no live AWS calls in tests).
4. Do not change live AWS, Keycloak, Cloudflare or TiDB Cloud resources. Do not run `GRANT`
   statements or Terraform apply. Do not commit secrets, `terraform.tfvars`, plan files or
   `.env`. Do not push.
5. When done, report: files changed, test/ruff/tsc/terraform results, and anything from
   section 13 still open.
