# MCP services in Tokyo, served as <service>-ap-northeast-1.tidbkit.com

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
    key          = "terraform-repo/mcp/ap-northeast-1/terraform.tfstate"
    region       = "us-east-1" # region of the state bucket, not of the resources
    encrypt      = true
    use_lockfile = true # S3-native locking, no DynamoDB table needed
  }
}

provider "aws" {
  region = "ap-northeast-1"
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
  region_short = "apne1"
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
}

module "network" {
  source = "../../modules/mcp-network"

  name                          = "mcp-${local.region_short}"
  cidr                          = var.vpc_cidr
  az_count                      = var.az_count
  single_nat_gateway            = var.single_nat_gateway
  meta_db_endpoint_service_name = var.meta_db_endpoint_service_name
  meta_db_private_dns_enabled   = var.meta_db_private_dns_enabled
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
  cloudflared_image     = var.cloudflared_image
  tags                  = var.tags

  routes = local.public_routes
}

module "service" {
  source   = "../../modules/mcp-service"
  for_each = var.services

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

resource "aws_vpc_security_group_ingress_rule" "internal" {
  for_each = {
    for p in local.internal_pairs : "${p.client}->${p.server}" => p
  }

  security_group_id            = module.service[each.value.server].security_group_id
  referenced_security_group_id = module.service[each.value.client].security_group_id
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
  referenced_security_group_id = module.service[each.key].security_group_id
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
  value       = { for k, m in module.service : k => m.security_group_id }
}

output "meta_db_endpoint_dns" {
  description = "Diagnostic only: do NOT set TIDB_HOST to this vpce-* name. Use the TiDB Cloud private hostname."
  value       = module.network.meta_db_endpoint_dns
}
