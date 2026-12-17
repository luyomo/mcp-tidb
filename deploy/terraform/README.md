# Regional MCP stacks on ECS Fargate behind Cloudflare Tunnel

Each region runs an isolated admin + MCP stack and its own meta DB endpoint.
Only the public MCP transport and admin SPA/API are published through Cloudflare;
the MCP unlock listener is reachable only through regional Service Connect.

```
 MCP client ─HTTPS─▶ mcp-<region>.tidbkit.com ───────────────┐
 Browser ────HTTPS─▶ mcp-admin-<region>.tidbkit.com ─────┐   │
                                                         ▼   ▼
                      cloudflared (2 tasks) ───────► regional ECS services
                         admin SPA/API :8000 ───────► MCP public :8080
                               │                         ▲
                               ├─ Service Connect ───────┘
                               │  http://tidb-mcp-internal:8081
                               └─ private TiDB meta DB endpoint :4000
```

Each region has its own VPC, created by this stack:

```
VPC mcp-<short>  (apne1: 10.60.0.0/16, use1: 10.61.0.0/16)
├── public  10.x.0.0/24, 10.x.1.0/24    → internet gateway   (only the NAT gateway lives here)
├── private 10.x.16.0/20, 10.x.32.0/20  → NAT gateway         (all ECS tasks, no public IPs)
└── S3 gateway endpoint on the private route tables (free; ECR layers skip the NAT)
```

## Layout

| Path | What it creates |
|---|---|
| `modules/mcp-network` | Dedicated VPC and optional TiDB Cloud interface endpoint for the regional meta DB |
| `modules/mcp-region` | ECS cluster, Service Connect namespace, Cloudflare tunnel + ingress rules + DNS records, tunnel token in Secrets Manager, cloudflared roles/logs |
| `modules/mcp-cloudflared` | The cloudflared task definition + ECS service, kept out of `mcp-region` so the environment can order its redeploy after the services (R26) |
| `modules/mcp-service` | One service with public and optional internal Service Connect ports, dedicated roles, security group and logs |
| `modules/mcp-endpoint-worker` | Optional isolated worker that creates/deletes AWS PrivateLink endpoints to TiDB Cloud clusters; no network port, pulls work from the meta DB |
| `modules/mcp-security-alerts` | SNS topic + EventBridge rules: ECS Exec / service / task definition changes, IAM changes on `mcp-*` roles, secret reads outside ECS |
| `envs/ap-northeast-1` | Tokyo: `module.network` + `module.region` + `module.service`/`module.service_client` + `module.cloudflared` |
| `envs/us-east-1` | us-east-1: same, different CIDR and names |

Each regional `services` map includes `tidb-mcp` and `mcp-admin`. The MCP service
has `internal_port = 8081` and lists `mcp-admin` under `internal_clients`; the
admin service points at `http://tidb-mcp-internal:8081`. Adding a region = copy
an `envs/` folder and provision that region's own DB/key material.

## Before the first apply

1. **State bucket**: state lives in `s3://jay-data/terraform-repo/mcp/<region>/terraform.tfstate`
   (bucket in us-east-1, SSE-S3, public access blocked). Turn on bucket versioning so a bad
   apply can be rolled back, and limit access to deployers: the state contains the tunnel token.
2. **Cloudflare API token** (an API *token*, not the Global API Key) with
   *Account → Cloudflare Tunnel: Edit* and *Zone (tidbkit.com) → DNS: Edit*, stored as a
   plain-string secret `terraform/cloudflare-api-token` in us-east-1. Terraform reads it at
   run time as an ephemeral value, so it is never written to the plan or state. Whoever runs
   Terraform needs `secretsmanager:GetSecretValue` on it. To use `$CLOUDFLARE_API_TOKEN`
   instead, set `cloudflare_api_token_secret_id = null`.
3. **Private meta DB endpoint**: create/approve the TiDB Cloud private endpoint
   service for this VPC and put its service name in
   `meta_db_endpoint_service_name`. The TiDB Cloud side must accept/register the
   endpoint. Do **not** set `TIDB_HOST` to the endpoint's `vpce-*` DNS name:
   pytidb only enables TLS for TiDB Cloud hostnames (`gateway01.*.tidbcloud.com`),
   so the vpce name would connect without TLS and be rejected. Instead, set
   `TIDB_HOST` in tfvars to the private hostname shown in the TiDB Cloud console
   (e.g. `gateway01.privatelink.<region>.prod.aws.tidbcloud.com`), with
   `meta_db_private_dns_enabled = true`. The output `meta_db_endpoint_dns` is a
   diagnostic only.
4. **Images**: push `yomo-mcp-server` and `yomo-mcp-admin` to ECR in each region
   (or use cross-region replication) and set fixed tags. Build the admin image
   from the repository root with
   `docker build -f admin-web/Dockerfile -t yomo-mcp-admin:<tag> .`.
   The task definitions run every container hardened (see
   [Runtime hardening](#runtime-hardening)), which needs images built from these
   Dockerfiles (non-root user 10001, `VOLUME ["/tmp"]`); older images cannot
   write `/tmp` and the worker's health check fails.
5. **App secrets**: store distinct `K_SERVER_V1` values per region. The MCP and
   admin in one region must use the same regional key and meta DB credentials.
   Reference JSON secret keys as `"<secret-arn>:<KEY>::"`; plain settings go in
   `environment`.
6. **Database binding**: apply `docs/ddl/yomo_mcp_meta.sql` to each regional DB,
   insert exactly one `deployment_info` row with the AWS region, then backfill
   pre-existing rows so the region filter keeps them:
   `UPDATE connections SET region = '<region>' WHERE region = '';` (run once per
   regional DB; without it, rows that predate the `region` column match no query).
   Use a dedicated database user for the app.
7. **cloudflared version**: pinned to `2026.12.0` (multi-arch). To upgrade, pick a tag from
   hub.docker.com/r/cloudflare/cloudflared/tags and set `cloudflared_image`.

## Rollout order

Upgrading an existing deployment to the regional model is not a single apply:
the new MCP/admin images require settings that must exist before they start.
Do it in this order so no step leaves a service unable to boot.

1. **Meta DB**: apply the DDL, insert the `deployment_info` row, and run the
   region backfill (`UPDATE connections SET region = '<region>' WHERE region = '';`).
   See "Before the first apply" step 6.
2. **Keycloak**: provision each region's MCP resource URL / audience and the
   admin audience — see `docs/keycloak-mcp-realm.md`.
3. **MCP image**: deploy the new `yomo-mcp-server` (it now needs `YOMO_MCP_REGION`,
   `YOMO_MCP_INTERNAL_PORT`, `YOMO_MCP_UNLOCK_AUDIENCE` and `YOMO_MCP_AUDIENCE`;
   it refuses to start without them).
4. **Admin image**: deploy the new `yomo-mcp-admin`.
5. **Terraform**: apply the regional stack (VPC, endpoint, tunnel, services).

For local development, the unlock routes are needed by the admin UI, so run the
MCP process with the internal port bound (`YOMO_MCP_INTERNAL_PORT` a real port,
e.g. `8081`) rather than `0`, which disables them.

## Deploy

```bash
cd envs/ap-northeast-1
cp terraform.tfvars.example terraform.tfvars   # fill in
terraform init
terraform plan
terraform apply
```

## After the first apply

- Confirm the endpoint is accepted by TiDB Cloud and check the output
  `meta_db_endpoint_dns`. Terraform permits TCP 4000 only from the service SGs
  marked `meta_db_client`; the internal MCP port is allowed only from the
  configured admin SG.
- After private connectivity is verified, remove the old NAT egress IP firewall
  rule from the TiDB Cloud meta DB. Keep the private endpoint as the only DB path.
- To reach an existing VPC (e.g. Aurora in jay-ws), peer it and add routes to the
  output `private_route_table_ids`; the CIDRs were chosen not to overlap.
- Stateful services (`stateful = true`, e.g. tidb-mcp) keep unlock state in one
  process and stop the old task before deployment. A restart clears its RAM-only
  unlock state; users must approve again.

## Private endpoints (optional)

Set `private_endpoints_enabled = true` to deploy the isolated endpoint worker
(`modules/mcp-endpoint-worker`). It lets users create AWS PrivateLink endpoints
to their own TiDB Cloud clusters from the admin page, without giving the admin
backend or MCP server any EC2 write permission.

How it works:

- The admin backend writes a request row to the meta DB (`private_endpoints`)
  and returns `202`; it never calls EC2.
- The worker polls that table (pull model), re-validates every request
  (region, owner allowlist, AZ overlap, plan limit) and only then calls EC2.
  It exposes **no network port** and is not on Service Connect.
- The worker's task role is the only principal with `ec2:CreateVpcEndpoint`,
  `ec2:ModifyVpcEndpoint` and `ec2:DeleteVpcEndpoints`. Create is allowed only
  for endpoint services owned by `tidb_cloud_service_owner_ids`, only in this
  VPC/subnets/SG, and only with the request tag `managed-by =
  mcp-endpoint-worker`; modify/delete only on endpoints carrying that tag.
  Endpoints created out of band are never touched.
- The worker's security group has **no ingress**; egress is HTTPS (443) plus
  TCP 4000 to the regional meta DB endpoint, whose SG accepts the worker SG.
  Customer endpoints get their own SG
  (`<cluster>-endpoint-worker-customer-endpoints-sg`) whose only ingress is
  TCP 4000 from the regional `tidb-mcp` service SG.

Required settings (enforced by variable validation):

- `private_endpoints_enabled = true`
- `endpoint_worker_image` — the worker image, e.g. `yomo-mcp-endpoint-worker:<tag>`
- `tidb_cloud_service_owner_ids` — AWS account IDs that own the TiDB Cloud VPC
  endpoint services in this region; the worker rejects any other owner
- `meta_db_endpoint_service_name` — already required for the meta DB
- `endpoint_worker_db_username` + `endpoint_worker_secrets` — the worker's own
  least-privilege meta DB user (`<PREFIX>.mcp_endpoint_worker`, grants in
  `docs/ddl/yomo_mcp_meta.sql`) and its password. Never the MCP server's user:
  the worker refuses to start as `MCP_DB_USERNAME`.

Also set `MCP_ADMIN_PRIVATE_ENDPOINTS_ENABLED = "true"` in the `mcp-admin`
service's `environment`; without it the admin page hides **Private endpoints**
and its API answers "disabled". Terraform does not set it for you.

Coordination flows only through the meta DB, so the design ports to EKS without
code changes: all IDs (VPC, subnets, SG) come from configuration, and no
ECS-only API is used in the worker code.

When disabled (the default) the module is not created at all
(`count = 0`), so existing regions are unaffected.

## Runtime hardening

Every container (`tidb-mcp`, `mcp-admin`, the endpoint worker, cloudflared) runs
with:

| Setting | Effect |
|---|---|
| `readonlyRootFilesystem = true` | Nothing can be written outside `/tmp`. ECS Exec also stops working: its agent must write to the root filesystem. |
| `user = "10001:10001"` (cloudflared: image user 65532) | No root inside the container. |
| `linuxParameters.capabilities.drop = ["ALL"]` | No Linux capabilities (no ptrace, no raw sockets, no chown). |
| `ulimits core = 0` | A crash never writes a core file that could hold unlocked keys. |
| `/tmp` scratch volume | Per-task, discarded with the task; the images own it through `VOLUME ["/tmp"]`. |
| `enable_execute_command = false` | No ECS Exec on any service. |
| task role `deny-ecs-exec` | Explicit `Deny ssmmessages:*`, so enabling Exec needs an IAM change too (alerted, below). |

Turn it off per module with `hardened_runtime = false` only to run an old image
while you rebuild. cloudflared also gets a deployment circuit breaker with
rollback, so a connector that cannot start reverts instead of leaving the
tunnel empty.

Verified locally by running the three images with `--read-only --cap-drop ALL
--user 10001:10001 --ulimit core=0`: they start, serve (`/healthz`, the admin
SPA and API, 401 on `/mcp` without a token), the worker's heartbeat health check
passes, and only `/tmp` is writable.

## Security alerts

`modules/mcp-security-alerts` (one per environment) publishes to the SNS topic
`mcp-<short>-security-alerts` when one of these CloudTrail management events
happens:

| Rule | Events |
|---|---|
| `mcp-<short>-sec-ecs-cluster` | `ExecuteCommand`, `UpdateService`, `CreateService`, `DeleteService`, `RunTask`, `StartTask`, cluster changes — on this cluster |
| `mcp-<short>-sec-ecs-task-definitions` | `RegisterTaskDefinition` for `mcp-<short>-*` (new image or settings) |
| `mcp-<short>-sec-secrets` | `GetSecretValue` and secret changes on `tidb-mcp/<short>/*` and `cloudflared/<short>/*` by anyone **except** the ECS execution roles |
| `mcp-use1-sec-iam-roles` (us-east-1 only) | policy, trust or boundary changes on any `mcp-*` role, in every region (IAM events reach EventBridge only in us-east-1) |

Subscribe with `security_alert_emails = ["you@example.com"]` in tfvars; each
address must confirm the AWS e-mail. Your own `terraform apply` triggers the
ECS rules too (new task definitions, service updates): the message names the
principal, so expected deploys are easy to recognise.

What this cannot do: stop an account administrator. Only an organization SCP
can, and it is applied from the management account, not from this stack. A
starting point for the organization admins:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "NoShellIntoMcpTasks",
      "Effect": "Deny",
      "Action": "ecs:ExecuteCommand",
      "Resource": "*"
    },
    {
      "Sid": "OnlyTheDeployRoleChangesMcp",
      "Effect": "Deny",
      "Action": ["ecs:UpdateService", "ecs:RegisterTaskDefinition", "iam:PutRolePolicy",
                 "iam:AttachRolePolicy", "iam:DeleteRolePolicy", "iam:DetachRolePolicy",
                 "iam:UpdateAssumeRolePolicy"],
      "Resource": "*",
      "Condition": {
        "ArnNotLike": { "aws:PrincipalArn": "arn:aws:iam::*:role/<deploy-role>" },
        "StringLike": { "aws:ResourceTag/Project": "mcp" }
      }
    }
  ]
}
```

## Notes

- Cost of the network: one NAT gateway is about USD 0.045/h (≈ 33/month) plus
  USD 0.045/GB processed, per region. `single_nat_gateway = false` adds one per AZ.
- `stateful = true` deploys stop the old task before starting the new one
  (min 0% / max 100%), so two copies never run at the same time.
- cloudflared is stateless and runs 2 tasks; both join the same regional tunnel.
- Do not share one tunnel between regions: Cloudflare would send a region's
  hostname to connectors in the other region.
- **Service Connect discovery is frozen at task start (R26).** A running task can
  only resolve the discovery names that existed when it started, so adding a
  service (or internal alias) leaves the existing `cloudflared` / client tasks
  unable to resolve it (`lookup mcp-admin ... no such host` → Cloudflare 502)
  until they restart. Terraform now bumps a `service_connect_names` trigger on
  `cloudflared` (in the `mcp-cloudflared` module) and on each service, and pairs
  it with `force_new_deployment = true` so the in-place update actually starts
  new tasks. The trigger alone only makes the diff non-empty; without
  `force_new_deployment` ECS would update the service without replacing tasks.
  Ordering is explicit: the environment runs `module.cloudflared` with
  `depends_on = [module.service, module.service_client]`, and the client services
  live in a separate `module.service_client` block whose `service_connect_names`
  reference the `internal_discovery_names` output of their servers
  (`module.service`). The two blocks break the self-reference a single `for_each`
  block would create, and make each new client task start only after the
  discovery name it needs already exists in the same apply.
- **The first apply after this change redeploys every service once**, because the
  trigger goes from unset to a value (use `terraform plan` to confirm before
  applying). `force_new_deployment` also replaces tasks on the next apply; this
  includes the stateful `tidb-mcp`, which clears its in-memory unlock state, so
  users must approve again.
- If a new service added out-of-band still 502s, force a redeploy manually:
  `aws ecs update-service --cluster mcp-<short> --service cloudflared --force-new-deployment`.
- **Destroying the endpoint worker does not delete the customer VPC endpoints it
  created for users.** They carry the `managed-by = mcp-endpoint-worker` tag, so
  find and delete them explicitly before/after `terraform destroy`:
  `aws ec2 describe-vpc-endpoints --filters Name=tag:managed-by,Values=mcp-endpoint-worker`
  then `aws ec2 delete-vpc-endpoints --vpc-endpoint-ids <ids>`. Terraform only
  manages the worker and its SGs, not the per-user endpoints.
