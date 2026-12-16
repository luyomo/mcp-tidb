# Dedicated VPC for the MCP services:
#   public subnets  (/24) -> internet gateway; hold only the NAT gateway(s)
#   private subnets (/20) -> NAT gateway; ECS tasks run here, no public IPs

data "aws_availability_zones" "available" {
  state = "available"
  filter {
    name   = "opt-in-status"
    values = ["opt-in-not-required"] # skip Local Zones / Wavelength
  }
}

locals {
  azs     = slice(data.aws_availability_zones.available.names, 0, var.az_count)
  nat_azs = var.single_nat_gateway ? [local.azs[0]] : local.azs

  # 10.x.0.0/24, 10.x.1.0/24, ...      (inside 10.x.0.0/20)
  public_cidrs = [for i, _ in local.azs : cidrsubnet(var.cidr, 8, i)]
  # 10.x.16.0/20, 10.x.32.0/20, ...
  private_cidrs = [for i, _ in local.azs : cidrsubnet(var.cidr, 4, i + 1)]
}

resource "aws_vpc" "this" {
  cidr_block           = var.cidr
  enable_dns_support   = true
  enable_dns_hostnames = true # required for interface endpoints with private DNS (TiDB, AWS services)
  tags                 = merge(var.tags, { Name = var.name })
}

# Lock down the default security group so nothing uses it by accident.
resource "aws_default_security_group" "this" {
  vpc_id = aws_vpc.this.id
  tags   = merge(var.tags, { Name = "${var.name}-default-unused" })
}

resource "aws_internet_gateway" "this" {
  vpc_id = aws_vpc.this.id
  tags   = merge(var.tags, { Name = var.name })
}

# ---- public ----

resource "aws_subnet" "public" {
  for_each = { for i, az in local.azs : az => i }

  vpc_id                  = aws_vpc.this.id
  availability_zone       = each.key
  cidr_block              = local.public_cidrs[each.value]
  map_public_ip_on_launch = false
  tags                    = merge(var.tags, { Name = "${var.name}-public-${each.key}", Tier = "public" })
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.this.id
  tags   = merge(var.tags, { Name = "${var.name}-public" })
}

resource "aws_route" "public_internet" {
  route_table_id         = aws_route_table.public.id
  destination_cidr_block = "0.0.0.0/0"
  gateway_id             = aws_internet_gateway.this.id
}

resource "aws_route_table_association" "public" {
  for_each       = aws_subnet.public
  subnet_id      = each.value.id
  route_table_id = aws_route_table.public.id
}

# ---- NAT ----

resource "aws_eip" "nat" {
  for_each = toset(local.nat_azs)
  domain   = "vpc"
  tags     = merge(var.tags, { Name = "${var.name}-nat-${each.key}" })

  depends_on = [aws_internet_gateway.this]
}

resource "aws_nat_gateway" "this" {
  for_each = toset(local.nat_azs)

  allocation_id = aws_eip.nat[each.key].id
  subnet_id     = aws_subnet.public[each.key].id
  tags          = merge(var.tags, { Name = "${var.name}-nat-${each.key}" })

  depends_on = [aws_internet_gateway.this]
}

# ---- private ----

resource "aws_subnet" "private" {
  for_each = { for i, az in local.azs : az => i }

  vpc_id            = aws_vpc.this.id
  availability_zone = each.key
  cidr_block        = local.private_cidrs[each.value]
  tags              = merge(var.tags, { Name = "${var.name}-private-${each.key}", Tier = "private" })
}

resource "aws_route_table" "private" {
  for_each = toset(local.azs)
  vpc_id   = aws_vpc.this.id
  tags     = merge(var.tags, { Name = "${var.name}-private-${each.key}" })
}

resource "aws_route" "private_nat" {
  for_each = toset(local.azs)

  route_table_id         = aws_route_table.private[each.key].id
  destination_cidr_block = "0.0.0.0/0"
  nat_gateway_id         = aws_nat_gateway.this[var.single_nat_gateway ? local.azs[0] : each.key].id
}

resource "aws_route_table_association" "private" {
  for_each       = aws_subnet.private
  subnet_id      = each.value.id
  route_table_id = aws_route_table.private[each.key].id
}

# Free gateway endpoint: ECR image layers and other S3 traffic skip the NAT.
resource "aws_vpc_endpoint" "s3" {
  vpc_id            = aws_vpc.this.id
  service_name      = "com.amazonaws.${data.aws_region.current.region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [for rt in aws_route_table.private : rt.id]
  tags              = merge(var.tags, { Name = "${var.name}-s3" })
}

resource "aws_security_group" "meta_db_endpoint" {
  count       = var.meta_db_endpoint_service_name == null ? 0 : 1
  name        = "${var.name}-meta-db-endpoint-sg"
  description = "Private TiDB meta DB endpoint; ingress is limited to app service SGs"
  vpc_id      = aws_vpc.this.id
  tags        = merge(var.tags, { Name = "${var.name}-meta-db-endpoint-sg" })
}

resource "aws_vpc_security_group_ingress_rule" "meta_db_clients" {
  for_each = var.meta_db_endpoint_service_name == null ? toset([]) : toset(var.meta_db_client_security_group_ids)

  security_group_id            = aws_security_group.meta_db_endpoint[0].id
  referenced_security_group_id = each.value
  ip_protocol                  = "tcp"
  from_port                    = 4000
  to_port                      = 4000
  description                  = "TiDB meta DB from an approved app service"
}

# Endpoint-only subnets (10.x.200.0/24, ...): they hold the meta DB endpoint's
# network interfaces when the service is not offered in the VPC's own AZs.
resource "aws_subnet" "endpoint" {
  for_each = { for i, az in var.endpoint_only_azs : az => i }

  vpc_id            = aws_vpc.this.id
  availability_zone = each.key
  cidr_block        = cidrsubnet(var.cidr, 8, 200 + each.value)
  tags              = merge(var.tags, { Name = "${var.name}-endpoint-${each.key}", Tier = "endpoint" })
}

data "aws_vpc_endpoint_service" "meta_db" {
  count        = var.meta_db_endpoint_service_name == null ? 0 : 1
  service_name = var.meta_db_endpoint_service_name
}

locals {
  # One subnet per AZ the endpoint service supports (private subnets first).
  meta_db_endpoint_subnet_ids = var.meta_db_endpoint_service_name == null ? [] : [
    for az, id in merge(
      { for az, s in aws_subnet.endpoint : az => s.id },
      { for az, s in aws_subnet.private : az => s.id },
    ) : id if contains(data.aws_vpc_endpoint_service.meta_db[0].availability_zones, az)
  ]
}

resource "aws_vpc_endpoint" "meta_db" {
  count = var.meta_db_endpoint_service_name == null ? 0 : 1

  lifecycle {
    precondition {
      condition     = length(local.meta_db_endpoint_subnet_ids) > 0
      error_message = "The meta DB endpoint service is offered in none of this VPC's AZs; add one of its AZs to endpoint_only_azs."
    }
  }

  vpc_id              = aws_vpc.this.id
  service_name        = var.meta_db_endpoint_service_name
  vpc_endpoint_type   = "Interface"
  private_dns_enabled = var.meta_db_private_dns_enabled
  subnet_ids          = local.meta_db_endpoint_subnet_ids
  security_group_ids  = [aws_security_group.meta_db_endpoint[0].id]
  tags                = merge(var.tags, { Name = "${var.name}-meta-db-endpoint" })
}

data "aws_region" "current" {}
