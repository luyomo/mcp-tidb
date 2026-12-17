# The cloudflared connector for one region: its task definition and ECS service.
#
# These two resources live outside mcp-region on purpose. A running ECS task only
# sees the Service Connect endpoints that existed when it started, so cloudflared
# must be redeployed after a service (or internal alias) is added. Keeping the
# ECS service here lets the environment `depends_on = [module.service]`, which
# would be a cycle if the service stayed inside mcp-region (the services already
# depend on mcp-region for the cluster and namespace) -- see R26.

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.0" }
  }
}

data "aws_region" "current" {}

locals {
  tags = merge(var.tags, { "mcp:region" = var.region_short })

  # Runtime hardening (see var.hardened_runtime); also rules out ECS Exec.
  # (A tuple index, not `cond ? {...} : {}`: the two objects differ in shape.)
  hardening = [{}, {
    readonlyRootFilesystem = true
    linuxParameters = {
      capabilities       = { drop = ["ALL"] }
      initProcessEnabled = true
    }
    ulimits = [{ name = "core", softLimit = 0, hardLimit = 0 }]
  }][var.hardened_runtime ? 1 : 0]
}

resource "aws_ecs_task_definition" "this" {
  family                   = "${var.name}-cloudflared"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = "256"
  memory                   = "512"
  execution_role_arn       = var.execution_role_arn
  task_role_arn            = var.task_role_arn

  runtime_platform {
    cpu_architecture        = "ARM64"
    operating_system_family = "LINUX"
  }

  container_definitions = jsonencode([merge({
    name      = "cloudflared"
    image     = var.image
    essential = true
    # cloudflared reads TUNNEL_TOKEN from the environment; never on the command line.
    command = ["tunnel", "--no-autoupdate", "--metrics", "0.0.0.0:2000", "run"]
    secrets = [{
      name      = "TUNNEL_TOKEN"
      valueFrom = var.tunnel_token_secret_arn
    }]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = var.log_group_name
        awslogs-region        = data.aws_region.current.region
        awslogs-stream-prefix = "cloudflared"
      }
    }
  }, local.hardening)])

  tags = local.tags
}

resource "aws_ecs_service" "this" {
  name            = "cloudflared"
  cluster         = var.cluster_arn
  task_definition = aws_ecs_task_definition.this.arn
  launch_type     = "FARGATE"
  desired_count   = var.desired_count

  deployment_minimum_healthy_percent = 50
  deployment_maximum_percent         = 200

  # A connector that cannot start (bad image, bad task definition) rolls back
  # to the previous one instead of leaving the tunnel without connectors.
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  # No shell into the connector (also blocked by the read-only root
  # filesystem and the task role's explicit deny).
  enable_execute_command = false

  network_configuration {
    subnets          = var.private_subnet_ids
    security_groups  = [var.security_group_id]
    assign_public_ip = false
  }

  # Client only: resolves the MCP services' Service Connect names.
  service_connect_configuration {
    enabled   = true
    namespace = var.namespace_arn
  }

  # `triggers` only makes the diff non-empty; ECS starts new tasks only when the
  # update carries ForceNewDeployment, so pair it with force_new_deployment (the
  # provider's "Redeploy Service On Every Apply" pattern). The environment also
  # depends_on the services, so the new task starts after the service whose
  # discovery name it must resolve exists in the same apply (R26).
  force_new_deployment = true
  triggers = {
    service_connect_names = sha1(jsonencode(sort(var.service_connect_names)))
  }

  tags = local.tags
}
