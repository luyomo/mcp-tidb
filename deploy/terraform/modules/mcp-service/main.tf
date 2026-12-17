# One MCP server in one region: task definition, ECS service with a
# Service Connect name, its own IAM roles, security group and logs.

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.0" }
  }
}

data "aws_region" "current" {}

locals {
  full_name         = "${var.cluster_name}-${var.name}"
  tags              = merge(var.tags, { "mcp:service" = var.name })
  health_check_port = var.internal_port == null ? var.container_port : var.internal_port
  # The /healthz probe is only safe for images that serve it: our MCP image
  # exposes /healthz on the internal listener. Enable it when the caller passes
  # health_check_command explicitly, or when internal_port is set. Otherwise
  # leave healthCheck unset so older images are not marked UNHEALTHY.
  use_health_check = var.health_check_command != null || var.internal_port != null
  health_check_command = var.health_check_command != null ? var.health_check_command : [
    "CMD",
    "python",
    "-c",
    "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${local.health_check_port}/healthz', timeout=3)",
  ]

  # Secret ARNs without the optional ":json-key:version-stage:version-id" suffix,
  # for the execution role policy.
  secret_arns = distinct([
    for v in values(var.secrets) : join(":", slice(split(":", v), 0, 7))
  ])

  # Runtime hardening (see var.hardened_runtime). Nobody needs a shell in these
  # containers: the root filesystem is read-only (which also rules out ECS
  # Exec, whose agent must write to it), the process runs unprivileged with
  # no Linux capabilities, and a crash never writes a core file that could
  # hold unlocked keys. /tmp is a per-task scratch volume.
  # (A tuple index, not `cond ? {...} : {}`: the two objects differ in shape.)
  hardening = [{}, {
    user                   = var.run_as_user
    readonlyRootFilesystem = true
    mountPoints            = [{ sourceVolume = "tmp", containerPath = "/tmp", readOnly = false }]
    linuxParameters = {
      capabilities       = { drop = ["ALL"] }
      initProcessEnabled = true
    }
    ulimits = [{ name = "core", softLimit = 0, hardLimit = 0 }]
  }][var.hardened_runtime ? 1 : 0]
}

# --- IAM (the ECS equivalent of IRSA: per-service roles) -------------------

data "aws_iam_policy_document" "ecs_tasks_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

# Execution role: ECS pulls the image, writes logs and injects `secrets`.
resource "aws_iam_role" "exec" {
  name               = "${local.full_name}-exec"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
  tags               = local.tags
}

resource "aws_iam_role_policy_attachment" "exec_managed" {
  role       = aws_iam_role.exec.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

data "aws_iam_policy_document" "exec_secrets" {
  count = length(local.secret_arns) > 0 ? 1 : 0

  statement {
    actions   = ["secretsmanager:GetSecretValue"]
    resources = local.secret_arns
  }
  dynamic "statement" {
    for_each = var.kms_key_arn == null ? [] : [1]
    content {
      actions   = ["kms:Decrypt"]
      resources = [var.kms_key_arn]
    }
  }
}

resource "aws_iam_role_policy" "exec_secrets" {
  count  = length(local.secret_arns) > 0 ? 1 : 0
  name   = "read-own-secrets"
  role   = aws_iam_role.exec.id
  policy = data.aws_iam_policy_document.exec_secrets[0].json
}

# Task role: what the MCP server's own code may call at runtime.
resource "aws_iam_role" "task" {
  name               = "${local.full_name}-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
  tags               = local.tags
}

resource "aws_iam_role_policy" "task" {
  count  = var.task_role_policy_json == null ? 0 : 1
  name   = "app"
  role   = aws_iam_role.task.id
  policy = var.task_role_policy_json
}

# ECS Exec needs ssmmessages:* on the task role. Deny it explicitly, so turning
# Exec on also needs an IAM change on this role (alerted on by the
# mcp-security-alerts module), not just a flag on the service.
resource "aws_iam_role_policy" "task_deny_exec" {
  name = "deny-ecs-exec"
  role = aws_iam_role.task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "DenyEcsExecChannel"
      Effect   = "Deny"
      Action   = ["ssmmessages:*"]
      Resource = "*"
    }]
  })
}

# --- Network ---------------------------------------------------------------

resource "aws_security_group" "this" {
  name        = "${local.full_name}-sg"
  description = "MCP ${var.name}: inbound only from cloudflared"
  vpc_id      = var.vpc_id
  tags        = merge(local.tags, { Name = "${local.full_name}-sg" })
}

resource "aws_vpc_security_group_ingress_rule" "from_cloudflared" {
  count                        = var.public ? 1 : 0
  security_group_id            = aws_security_group.this.id
  referenced_security_group_id = var.cloudflared_security_group_id
  ip_protocol                  = "tcp"
  from_port                    = var.container_port
  to_port                      = var.container_port
  description                  = "MCP traffic from cloudflared"
}

# Outbound: TiDB endpoint (4000), Aurora (3306), Keycloak, meta DB, AWS APIs.
resource "aws_vpc_security_group_egress_rule" "all" {
  security_group_id = aws_security_group.this.id
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"
}

# --- Task + service --------------------------------------------------------

resource "aws_cloudwatch_log_group" "this" {
  name              = "/ecs/${var.cluster_name}/${var.name}"
  retention_in_days = var.log_retention_days
  tags              = local.tags
}

resource "aws_ecs_task_definition" "this" {
  family                   = local.full_name
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = tostring(var.cpu)
  memory                   = tostring(var.memory)
  execution_role_arn       = aws_iam_role.exec.arn
  task_role_arn            = aws_iam_role.task.arn

  runtime_platform {
    cpu_architecture        = var.cpu_architecture
    operating_system_family = "LINUX"
  }

  # Per-task scratch space for /tmp (the root filesystem is read-only).
  dynamic "volume" {
    for_each = var.hardened_runtime ? ["tmp"] : []
    content {
      name = volume.value
    }
  }

  container_definitions = jsonencode([merge(
    {
      name      = var.name
      image     = var.image
      essential = true
      portMappings = concat(
        [{
          name          = "http"
          containerPort = var.container_port
          protocol      = "tcp"
          appProtocol   = "http"
        }],
        var.internal_port == null ? [] : [{
          name          = "internal"
          containerPort = var.internal_port
          protocol      = "tcp"
          appProtocol   = "http"
        }]
      )
      environment = [for k, v in var.environment : { name = k, value = v }]
      secrets     = [for k, v in var.secrets : { name = k, valueFrom = v }]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.this.name
          awslogs-region        = data.aws_region.current.region
          awslogs-stream-prefix = var.name
        }
      }
    },
    local.use_health_check ? {
      healthCheck = {
        command     = local.health_check_command
        interval    = 30
        timeout     = 5
        retries     = 3
        startPeriod = 30
      }
    } : {},
    local.hardening,
  )])

  tags = local.tags
}

resource "aws_ecs_service" "this" {
  name            = var.name
  cluster         = var.cluster_arn
  task_definition = aws_ecs_task_definition.this.arn
  launch_type     = "FARGATE"
  desired_count   = var.desired_count

  # No shell into running tasks (the read-only root filesystem and the task
  # role's explicit deny block it as well).
  enable_execute_command = false

  # Stateful servers (in-memory unlock state, like tidb-mcp): stop the old task
  # before starting the new one, so two copies never run at once.
  deployment_minimum_healthy_percent = var.stateful ? 0 : 50
  deployment_maximum_percent         = var.stateful ? 100 : 200

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = var.private_subnet_ids
    security_groups  = [aws_security_group.this.id]
    assign_public_ip = false
  }

  service_connect_configuration {
    enabled   = true
    namespace = var.namespace_arn

    service {
      port_name      = "http"
      discovery_name = var.name
      client_alias {
        dns_name = var.name # cloudflared reaches it as http://<name>:<port>
        port     = var.container_port
      }
    }

    dynamic "service" {
      for_each = var.internal_port == null ? [] : [var.internal_port]
      content {
        port_name      = "internal"
        discovery_name = "${var.name}${var.internal_discovery_suffix}"
        client_alias {
          dns_name = "${var.name}${var.internal_discovery_suffix}"
          port     = service.value
        }
      }
    }
  }

  # Service Connect gives a task only the endpoints that existed when it started,
  # so a running client keeps a frozen view of the namespace.  Redeploy this
  # service when the discovery names it must resolve change (R26).  `triggers`
  # only makes the diff non-empty; force_new_deployment turns that in-place
  # update into new tasks.
  force_new_deployment = true
  triggers = {
    service_connect_names = sha1(jsonencode(sort(var.service_connect_names)))
  }

  tags = local.tags
}
