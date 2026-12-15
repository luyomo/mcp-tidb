# One region: ECS cluster, Service Connect namespace, Cloudflare tunnel,
# its token in Secrets Manager, and the cloudflared ECS service.

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws        = { source = "hashicorp/aws", version = "~> 6.0" }
    cloudflare = { source = "cloudflare/cloudflare", version = "~> 5.0" }
  }
}

data "aws_region" "current" {}

locals {
  prefix = "mcp-${var.region_short}"
  tags   = merge(var.tags, { "mcp:region" = var.region_short })
}

# --- ECS cluster + Service Connect namespace -------------------------------

resource "aws_service_discovery_http_namespace" "this" {
  name        = var.region_short
  description = "Service Connect namespace for MCP services in ${data.aws_region.current.region}"
  tags        = local.tags
}

resource "aws_ecs_cluster" "this" {
  name = local.prefix

  setting {
    name  = "containerInsights"
    value = "enabled"
  }

  service_connect_defaults {
    namespace = aws_service_discovery_http_namespace.this.arn
  }

  tags = local.tags
}

# --- Cloudflare tunnel (remotely managed) ----------------------------------

resource "cloudflare_zero_trust_tunnel_cloudflared" "this" {
  account_id = var.cloudflare_account_id
  name       = local.prefix
  config_src = "cloudflare"
}

data "cloudflare_zero_trust_tunnel_cloudflared_token" "this" {
  account_id = var.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.this.id
}

# Hostname -> Service Connect name inside this region's namespace.
resource "cloudflare_zero_trust_tunnel_cloudflared_config" "this" {
  account_id = var.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.this.id

  config = {
    ingress = concat(
      [for r in var.routes : {
        hostname = r.hostname
        service  = "http://${r.service_name}:${r.port}"
      }],
      [{ service = "http_status:404" }] # catch-all, required last rule
    )
  }
}

resource "cloudflare_dns_record" "routes" {
  for_each = { for r in var.routes : r.hostname => r }

  zone_id = var.cloudflare_zone_id
  name    = each.key
  type    = "CNAME"
  content = "${cloudflare_zero_trust_tunnel_cloudflared.this.id}.cfargotunnel.com"
  proxied = true
  ttl     = 1
  comment = "MCP ${each.value.service_name} (${var.region_short}), managed by Terraform"
}

# --- Tunnel token -> Secrets Manager ---------------------------------------
# The token also lands in Terraform state (it comes from a data source), so
# keep the state bucket encrypted and tightly restricted.

resource "aws_secretsmanager_secret" "tunnel_token" {
  name        = "cloudflared/${var.region_short}/tunnel-token"
  description = "Cloudflare tunnel token for ${local.prefix}"
  kms_key_id  = var.kms_key_arn
  tags        = local.tags
}

resource "aws_secretsmanager_secret_version" "tunnel_token" {
  secret_id     = aws_secretsmanager_secret.tunnel_token.id
  secret_string = data.cloudflare_zero_trust_tunnel_cloudflared_token.this.token
}

# --- cloudflared: IAM ------------------------------------------------------

data "aws_iam_policy_document" "ecs_tasks_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "cloudflared_exec" {
  name               = "${local.prefix}-cloudflared-exec"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
  tags               = local.tags
}

resource "aws_iam_role_policy_attachment" "cloudflared_exec_managed" {
  role       = aws_iam_role.cloudflared_exec.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

data "aws_iam_policy_document" "cloudflared_exec_secret" {
  statement {
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.tunnel_token.arn]
  }
  dynamic "statement" {
    for_each = var.kms_key_arn == null ? [] : [1]
    content {
      actions   = ["kms:Decrypt"]
      resources = [var.kms_key_arn]
    }
  }
}

resource "aws_iam_role_policy" "cloudflared_exec_secret" {
  name   = "read-tunnel-token"
  role   = aws_iam_role.cloudflared_exec.id
  policy = data.aws_iam_policy_document.cloudflared_exec_secret.json
}

# cloudflared makes no AWS calls: task role with no permissions.
resource "aws_iam_role" "cloudflared_task" {
  name               = "${local.prefix}-cloudflared-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
  tags               = local.tags
}

# --- cloudflared: network --------------------------------------------------

resource "aws_security_group" "cloudflared" {
  name        = "${local.prefix}-cloudflared-sg"
  description = "cloudflared connectors: no inbound, outbound to Cloudflare and MCP services"
  vpc_id      = var.vpc_id
  tags        = merge(local.tags, { Name = "${local.prefix}-cloudflared-sg" })
}

resource "aws_vpc_security_group_egress_rule" "cloudflared_all" {
  security_group_id = aws_security_group.cloudflared.id
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"
}

# --- cloudflared: task + service -------------------------------------------

resource "aws_cloudwatch_log_group" "cloudflared" {
  name              = "/ecs/${local.prefix}/cloudflared"
  retention_in_days = var.log_retention_days
  tags              = local.tags
}

resource "aws_ecs_task_definition" "cloudflared" {
  family                   = "${local.prefix}-cloudflared"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = "256"
  memory                   = "512"
  execution_role_arn       = aws_iam_role.cloudflared_exec.arn
  task_role_arn            = aws_iam_role.cloudflared_task.arn

  runtime_platform {
    cpu_architecture        = "ARM64"
    operating_system_family = "LINUX"
  }

  container_definitions = jsonencode([{
    name      = "cloudflared"
    image     = var.cloudflared_image
    essential = true
    # cloudflared reads TUNNEL_TOKEN from the environment; never on the command line.
    command = ["tunnel", "--no-autoupdate", "--metrics", "0.0.0.0:2000", "run"]
    secrets = [{
      name      = "TUNNEL_TOKEN"
      valueFrom = aws_secretsmanager_secret.tunnel_token.arn
    }]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.cloudflared.name
        awslogs-region        = data.aws_region.current.region
        awslogs-stream-prefix = "cloudflared"
      }
    }
  }])

  tags = local.tags
}

resource "aws_ecs_service" "cloudflared" {
  name            = "cloudflared"
  cluster         = aws_ecs_cluster.this.id
  task_definition = aws_ecs_task_definition.cloudflared.arn
  launch_type     = "FARGATE"
  desired_count   = var.cloudflared_count

  deployment_minimum_healthy_percent = 50
  deployment_maximum_percent         = 200

  network_configuration {
    subnets          = var.private_subnet_ids
    security_groups  = [aws_security_group.cloudflared.id]
    assign_public_ip = false
  }

  # Client only: resolves the MCP services' Service Connect names.
  service_connect_configuration {
    enabled   = true
    namespace = aws_service_discovery_http_namespace.this.arn
  }

  # The token secret must hold a value before the first task starts.
  depends_on = [aws_secretsmanager_secret_version.tunnel_token]

  tags = local.tags
}
