# MCP services in us-east-1, served as <service>-us-east-1.tidbkit.com

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws        = { source = "hashicorp/aws", version = "~> 6.0" }
    cloudflare = { source = "cloudflare/cloudflare", version = "~> 5.0" }
  }

  # State bucket: versioned, encrypted, access limited to the people who deploy.
  # It holds the tunnel token, so treat it like a secret.
  backend "s3" {
    bucket       = "jay-data"
    key          = "terraform-repo/mcp/us-east-1/terraform.tfstate"
    region       = "us-east-1" # region of the state bucket, not of the resources
    encrypt      = true
    use_lockfile = true # S3-native locking, no DynamoDB table needed
  }
}

provider "aws" {
  region = "us-east-1"
  default_tags {
    tags = var.tags
  }
}

# The Cloudflare API token (Account: Cloudflare Tunnel Edit, Zone tidbkit.com: DNS Edit)
# is read from Secrets Manager at run time. "ephemeral" keeps it out of the plan and state.
# Set cloudflare_api_token_secret_id = null to use $CLOUDFLARE_API_TOKEN instead.
provider "aws" {
  alias  = "secrets"
  region = var.cloudflare_api_token_secret_region
}

ephemeral "aws_secretsmanager_secret_version" "cloudflare_api_token" {
  count     = var.cloudflare_api_token_secret_id == null ? 0 : 1
  provider  = aws.secrets
  secret_id = var.cloudflare_api_token_secret_id
}

provider "cloudflare" {
  api_token = try(ephemeral.aws_secretsmanager_secret_version.cloudflare_api_token[0].secret_string, null)
}

data "aws_region" "current" {}

locals {
  region_short = "use1"
  region_name  = data.aws_region.current.region
  internal_pairs = flatten([
    for server_name, s in var.services : [
      for client_name in s.internal_clients : {
        server = server_name
        client = client_name
        port   = s.internal_port
      } if s.internal_port != null
    ]
  ])
  public_routes = flatten([
    for name, s in var.services : s.public ? concat(
      [{
        hostname     = "${coalesce(s.hostname_prefix, name)}-${local.region_name}.${var.base_domain}"
        service_name = name
        port         = s.container_port
      }],
      [for hostname in s.extra_hostnames : {
        hostname     = hostname
        service_name = name
        port         = s.container_port
      }]
    ) : []
  ])
  # Every Service Connect discovery name ("name:port") in this region, public and
  # internal. A running task only sees the endpoints that existed when it started,
  # so cloudflared is redeployed when this set changes (R26).
  all_discovery_names = sort(flatten([
    for name, s in var.services : concat(
      ["${name}:${s.container_port}"],
      s.internal_port == null ? [] : [
        "${name}${s.internal_discovery_suffix}:${s.internal_port}"
      ],
    )
  ]))
  # client -> servers whose internal alias it resolves (e.g. mcp-admin ->
  # tidb-mcp). A client block references the server's internal_discovery_names
  # output, which orders each client after its server so the alias exists before
  # the client task starts (R26).
  client_servers = {
    for client in toset(flatten([for s in var.services : s.internal_clients])) :
    client => sort([
      for server_name, server in var.services : server_name
      if server.internal_port != null && contains(server.internal_clients, client)
    ])
  }
  # R26 ordering: two module blocks instead of one for_each. "servers" expose an
  # internal Service Connect alias; "clients" resolve it. A client instance can
  # reference a server instance's output, so each client is created after the
  # server it depends on -- impossible in a single block (a module instance
  # cannot reference its own siblings without a self-reference cycle).
  service_servers = {
    for name, s in var.services : name => s if s.internal_port != null
  }
  service_clients = {
    for name, s in var.services : name => s if s.internal_port == null
  }
}

module "network" {
  source = "../../modules/mcp-network"

  name                          = "mcp-${local.region_short}"
  cidr                          = var.vpc_cidr
  az_count                      = var.az_count
  single_nat_gateway            = var.single_nat_gateway
  meta_db_endpoint_service_name = var.meta_db_endpoint_service_name
  meta_db_private_dns_enabled   = var.meta_db_private_dns_enabled
  endpoint_only_azs             = var.endpoint_only_azs
  # App SGs are created below; environment-level rules avoid a module cycle.
  meta_db_client_security_group_ids = []
  tags                              = var.tags
}

module "region" {
  source = "../../modules/mcp-region"

  region_short          = local.region_short
  vpc_id                = module.network.vpc_id
  private_subnet_ids    = module.network.private_subnet_ids
  cloudflare_account_id = var.cloudflare_account_id
  cloudflare_zone_id    = var.cloudflare_zone_id
  tags                  = var.tags

  routes = local.public_routes
}

module "service" {
  source   = "../../modules/mcp-service"
  for_each = local.service_servers

  name                      = each.key
  image                     = each.value.image
  container_port            = each.value.container_port
  cpu                       = each.value.cpu
  memory                    = each.value.memory
  cpu_architecture          = each.value.cpu_architecture
  desired_count             = each.value.desired_count
  stateful                  = each.value.stateful
  internal_port             = each.value.internal_port
  internal_discovery_suffix = each.value.internal_discovery_suffix
  public                    = each.value.public
  # TIDB_HOST is NOT injected from the VPC endpoint: pytidb only enables TLS for
  # TiDB Cloud hostnames (gateway01.*.tidbcloud.com), so the vpce-* name would
  # connect without TLS and be rejected. Set TIDB_HOST in tfvars to the private
  # hostname shown in the TiDB Cloud console.
  environment           = each.value.environment
  secrets               = each.value.secrets
  task_role_policy_json = each.value.task_role_policy_json
  health_check_command  = each.value.health_check_command

  cluster_arn                   = module.region.cluster_arn
  cluster_name                  = module.region.cluster_name
  namespace_arn                 = module.region.namespace_arn
  cloudflared_security_group_id = module.region.cloudflared_security_group_id
  vpc_id                        = module.network.vpc_id
  private_subnet_ids            = module.network.private_subnet_ids
  tags                          = var.tags
}

# Services that only resolve internal aliases. Kept in a separate module block so
# `service_connect_names` can reference the server instances above (ordering),
# which a single for_each block cannot do (R26).
module "service_client" {
  source   = "../../modules/mcp-service"
  for_each = local.service_clients

  name                      = each.key
  image                     = each.value.image
  container_port            = each.value.container_port
  cpu                       = each.value.cpu
  memory                    = each.value.memory
  cpu_architecture          = each.value.cpu_architecture
  desired_count             = each.value.desired_count
  stateful                  = each.value.stateful
  internal_port             = each.value.internal_port
  internal_discovery_suffix = each.value.internal_discovery_suffix
  public                    = each.value.public
  environment               = each.value.environment
  secrets                   = each.value.secrets
  task_role_policy_json     = each.value.task_role_policy_json
  health_check_command      = each.value.health_check_command
  # The internal names this service resolves. Referencing the server's output
  # orders the client after its server (R26).
  service_connect_names = flatten([
    for server_name in try(local.client_servers[each.key], []) :
    module.service[server_name].internal_discovery_names
  ])

  cluster_arn                   = module.region.cluster_arn
  cluster_name                  = module.region.cluster_name
  namespace_arn                 = module.region.namespace_arn
  cloudflared_security_group_id = module.region.cloudflared_security_group_id
  vpc_id                        = module.network.vpc_id
  private_subnet_ids            = module.network.private_subnet_ids
  tags                          = var.tags
}

# Merged view of all service instances (servers + clients) for the rules and
# outputs that are agnostic to which block a service lives in.
locals {
  service_security_group_ids = merge(
    { for k, m in module.service : k => m.security_group_id },
    { for k, m in module.service_client : k => m.security_group_id },
  )

  # The endpoint worker creates customer VPC endpoints; only the regional
  # tidb-mcp server may reach them on 4000.
  endpoint_worker_client_sg_ids = [
    for name in keys(local.service_security_group_ids) :
    local.service_security_group_ids[name]
    if name == "tidb-mcp"
  ]
}

# Isolated endpoint worker: creates/deletes AWS PrivateLink endpoints from a
# request table in the meta DB. Gets EC2 write permission; the admin backend
# and MCP server do not. Exposes no network port.
module "endpoint_worker" {
  source = "../../modules/mcp-endpoint-worker"
  count  = var.private_endpoints_enabled ? 1 : 0

  name  = "endpoint-worker"
  image = var.endpoint_worker_image

  cluster_arn  = module.region.cluster_arn
  cluster_name = module.region.cluster_name
  vpc_id       = module.network.vpc_id

  private_subnet_ids = module.network.private_subnet_ids

  endpoint_subnets_by_az = module.network.endpoint_subnet_ids_by_az

  meta_db_endpoint_security_group_id = module.network.meta_db_endpoint_security_group_id

  customer_endpoint_client_sg_ids = local.endpoint_worker_client_sg_ids
  allowed_service_owners          = var.tidb_cloud_service_owner_ids

  environment = merge(
    {
      REGION                          = local.region_name
      VPC_ID                          = module.network.vpc_id
      ENDPOINT_SUBNETS_BY_AZ          = jsonencode(module.network.endpoint_subnet_ids_by_az)
      ENDPOINT_ALLOWED_SERVICE_OWNERS = join(",", var.tidb_cloud_service_owner_ids)
      WORKER_ID                       = "endpoint-worker-${local.region_short}"
      # Least-privilege meta DB identity (design sections 5/9): the worker
      # never uses root or the MCP server's user. TIDB_HOST is the same
      # TiDB Cloud private hostname the MCP server uses; the user name must
      # carry the TiDB Cloud prefix (PE19) and the password comes from Secrets
      # Manager (endpoint_worker_secrets). MCP_DB_USERNAME is the name the
      # worker must refuse to run as.
      TIDB_HOST       = var.services["tidb-mcp"].environment["TIDB_HOST"]
      TIDB_USERNAME   = var.endpoint_worker_db_username
      MCP_DB_USERNAME = var.services["tidb-mcp"].environment["TIDB_USERNAME"]
    },
    var.endpoint_worker_extra_environment,
  )

  secrets = var.endpoint_worker_secrets

  tags = var.tags
}

module "cloudflared" {
  source = "../../modules/mcp-cloudflared"

  name                    = "mcp-${local.region_short}"
  region_short            = local.region_short
  cluster_arn             = module.region.cluster_arn
  namespace_arn           = module.region.namespace_arn
  private_subnet_ids      = module.network.private_subnet_ids
  security_group_id       = module.region.cloudflared_security_group_id
  execution_role_arn      = module.region.cloudflared_execution_role_arn
  task_role_arn           = module.region.cloudflared_task_role_arn
  log_group_name          = module.region.cloudflared_log_group_name
  tunnel_token_secret_arn = module.region.tunnel_token_secret_arn
  image                   = var.cloudflared_image
  service_connect_names   = local.all_discovery_names
  tags                    = var.tags

  # Order the redeploy after the MCP services exist, so a new cloudflared task
  # can resolve the discovery name of a service added in the same apply (R26).
  depends_on = [module.service, module.service_client]
}

# Alerts on the changes that could expose unlocked keys or secrets: ECS Exec
# and service/task-definition changes on this cluster, IAM changes on the
# deployment's roles, and secret reads by anyone but the ECS execution roles.
module "security_alerts" {
  source = "../../modules/mcp-security-alerts"

  name               = "mcp-${local.region_short}"
  ecs_cluster_name   = module.region.cluster_name
  ecs_cluster_arn    = module.region.cluster_arn
  task_family_prefix = "mcp-${local.region_short}-"

  # IAM is global and its CloudTrail events reach EventBridge only in
  # us-east-1, so this environment also watches every region's mcp-* roles.
  watch_iam           = true
  watched_role_prefix = "mcp-"

  trusted_role_prefix = "mcp-${local.region_short}-"
  watched_secret_prefixes = [
    "tidb-mcp/${local.region_short}/",
    "cloudflared/${local.region_short}/",
  ]

  alert_emails = var.security_alert_emails
  tags         = var.tags
}

resource "aws_vpc_security_group_ingress_rule" "internal" {
  for_each = {
    for p in local.internal_pairs : "${p.client}->${p.server}" => p
  }

  security_group_id            = module.service[each.value.server].security_group_id
  referenced_security_group_id = module.service_client[each.value.client].security_group_id
  from_port                    = each.value.port
  to_port                      = each.value.port
  ip_protocol                  = "tcp"
  description                  = "Regional internal Service Connect traffic"
}

resource "aws_vpc_security_group_ingress_rule" "meta_db_clients" {
  for_each = var.meta_db_endpoint_service_name == null ? {} : {
    for name, s in var.services : name => s if s.meta_db_client
  }

  security_group_id            = module.network.meta_db_endpoint_security_group_id
  referenced_security_group_id = local.service_security_group_ids[each.key]
  from_port                    = 4000
  to_port                      = 4000
  ip_protocol                  = "tcp"
  description                  = "Regional app access to private meta DB endpoint"
}

output "vpc_id" {
  description = "Create the TiDB private endpoint in this VPC (private DNS on)"
  value       = module.network.vpc_id
}

output "private_subnet_ids" {
  value = module.network.private_subnet_ids
}

output "private_route_table_ids" {
  description = "Add peering routes here to reach other VPCs"
  value       = module.network.private_route_table_ids
}

output "nat_public_ips" {
  value = module.network.nat_public_ips
}

output "hostnames" {
  value = module.region.hostnames
}

output "service_security_groups" {
  description = "Allow these on the TiDB private endpoint (4000) / Aurora (3306) security groups"
  value       = local.service_security_group_ids
}

output "meta_db_endpoint_dns" {
  description = "Diagnostic only: do NOT set TIDB_HOST to this vpce-* name. Use the TiDB Cloud private hostname."
  value       = module.network.meta_db_endpoint_dns
}
