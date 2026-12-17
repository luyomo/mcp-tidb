# Isolated endpoint worker: creates/deletes AWS PrivateLink endpoints on behalf
# of the admin backend. It exposes no network port and gets its work from a
# request table in the meta DB. Its task role is the only principal in the
# deployment with EC2 write permission, scoped to endpoints tagged as ours.

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.0" }
  }
}

data "aws_region" "current" {}

data "aws_caller_identity" "current" {}

locals {
  full_name = "${var.cluster_name}-${var.name}"
  tags      = merge(var.tags, { "mcp:service" = var.name })

  # Account/region and the ownership tag shared with endpoint_worker/aws.py
  # (MANAGED_BY_TAG / MANAGED_BY_VALUE). Keep these in step with the code.
  account          = data.aws_caller_identity.current.account_id
  region           = data.aws_region.current.region
  managed_by_tag   = "managed-by"
  managed_by_value = "mcp-endpoint-worker"

  secret_arns = distinct([
    for v in values(var.secrets) : join(":", slice(split(":", v), 0, 7))
  ])

  # Runtime hardening, as in modules/mcp-service: read-only root filesystem
  # (also rules out ECS Exec), unprivileged user, no Linux capabilities, no
  # core dumps. /tmp is a per-task scratch volume (the health check's
  # heartbeat file lives there).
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

# --- IAM -------------------------------------------------------------------

data "aws_iam_policy_document" "ecs_tasks_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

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
}

resource "aws_iam_role_policy" "exec_secrets" {
  count  = length(local.secret_arns) > 0 ? 1 : 0
  name   = "read-own-secrets"
  role   = aws_iam_role.exec.id
  policy = data.aws_iam_policy_document.exec_secrets[0].json
}

# Task role: read-only EC2 describes + create/modify/delete of VPC endpoints
# that are tagged as ours and live in our VPC. The admin backend and MCP server
# get NO EC2 write permission; only this worker does. Conditions follow the EC2
# service authorization reference: the request tag is checked at create time,
# the resource tag on every later modify/delete, and CreateTags is pinned to
# CreateVpcEndpoint so a tag can never be added to someone else's endpoint.
data "aws_iam_policy_document" "task" {
  # Read-only discovery the worker needs to validate service names and AZs.
  statement {
    sid = "Read"
    actions = [
      "ec2:DescribeVpcEndpoints",
      "ec2:DescribeVpcEndpointServices",
      "ec2:DescribeSubnets",
      "ec2:DescribeAvailabilityZones",
      "ec2:DescribeSecurityGroups",
      "ec2:DescribeVpcs",
    ]
    resources = ["*"]
  }

  # Create endpoints only for TiDB Cloud services and only with our ownership tag.
  statement {
    sid       = "CreateOnlyTiDBCloudEndpointsWithOurTag"
    actions   = ["ec2:CreateVpcEndpoint"]
    resources = ["arn:aws:ec2:${local.region}:${local.account}:vpc-endpoint/*"]
    condition {
      test     = "StringEquals"
      variable = "ec2:VpceServiceOwner"
      values   = var.allowed_service_owners
    }
    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/${local.managed_by_tag}"
      values   = [local.managed_by_value]
    }
  }

  # Create endpoints only in our VPC, our subnets and our customer-endpoints SG.
  statement {
    sid     = "CreateOnlyInOurNetwork"
    actions = ["ec2:CreateVpcEndpoint"]
    resources = concat(
      [
        "arn:aws:ec2:${local.region}:${local.account}:vpc/${var.vpc_id}",
        "arn:aws:ec2:${local.region}:${local.account}:security-group/${aws_security_group.customer_endpoints.id}",
      ],
      [for s in values(var.endpoint_subnets_by_az) : "arn:aws:ec2:${local.region}:${local.account}:subnet/${s}"],
    )
  }

  # Tags may be applied only while creating a VPC endpoint (never afterwards).
  statement {
    sid       = "TagOnlyAtCreate"
    actions   = ["ec2:CreateTags"]
    resources = ["arn:aws:ec2:${local.region}:${local.account}:vpc-endpoint/*"]
    condition {
      test     = "StringEquals"
      variable = "ec2:CreateAction"
      values   = ["CreateVpcEndpoint"]
    }
  }

  # Enabling private DNS makes EC2 associate our VPC with the AWS-managed
  # (hidden) private hosted zone of the endpoint service, and EC2 checks the
  # caller's route53:AssociateVPCWithHostedZone permission for that. No
  # condition: EC2's call does not carry route53:VPCs (a VPC-scoped condition
  # was tried and still denied). The worker cannot create hosted zones or
  # records, and the EC2 statements above already limit which endpoints it may
  # touch, so this only lets it attach VPCs to existing private zones.
  statement {
    sid       = "AssociateVpcForPrivateDns"
    actions   = ["route53:AssociateVPCWithHostedZone"]
    resources = ["*"]
  }

  # Enable private DNS / delete only endpoints that carry our ownership tag.
  statement {
    sid       = "ModifyDeleteOnlyOurs"
    actions   = ["ec2:ModifyVpcEndpoint", "ec2:DeleteVpcEndpoints"]
    resources = ["arn:aws:ec2:${local.region}:${local.account}:vpc-endpoint/*"]
    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/${local.managed_by_tag}"
      values   = [local.managed_by_value]
    }
  }
}

resource "aws_iam_role" "task" {
  name               = "${local.full_name}-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
  tags               = local.tags
}

resource "aws_iam_role_policy" "task" {
  name   = "endpoint-worker"
  role   = aws_iam_role.task.id
  policy = data.aws_iam_policy_document.task.json
}

# ECS Exec needs ssmmessages:* on the task role; deny it explicitly so turning
# Exec on also needs an (alerted) IAM change on this role.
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

# Worker SG: no ingress at all (it pulls work from the DB, never receives
# connections). Egress to AWS APIs (443) and the meta DB endpoint (4000).
resource "aws_security_group" "worker" {
  name        = "${local.full_name}-sg"
  description = "Endpoint worker: no ingress; egress to AWS APIs and meta DB"
  vpc_id      = var.vpc_id
  tags        = merge(local.tags, { Name = "${local.full_name}-sg" })
}

resource "aws_vpc_security_group_egress_rule" "https" {
  security_group_id = aws_security_group.worker.id
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = "0.0.0.0/0"
  description       = "AWS APIs (EC2, Secrets Manager, STS, logs)"
}

resource "aws_vpc_security_group_egress_rule" "meta_db" {
  security_group_id            = aws_security_group.worker.id
  referenced_security_group_id = var.meta_db_endpoint_security_group_id
  ip_protocol                  = "tcp"
  from_port                    = 4000
  to_port                      = 4000
  description                  = "Regional meta DB over PrivateLink"
}

# The matching ingress on the meta DB endpoint SG. The services get theirs in
# the environment (services[*].meta_db_client); without this rule the worker's
# egress above has nothing to land on and every DB connection times out.
resource "aws_vpc_security_group_ingress_rule" "meta_db_from_worker" {
  security_group_id            = var.meta_db_endpoint_security_group_id
  referenced_security_group_id = aws_security_group.worker.id
  ip_protocol                  = "tcp"
  from_port                    = 4000
  to_port                      = 4000
  description                  = "Endpoint worker access to private meta DB endpoint"
}

# Customer endpoints SG: attached to every VPC endpoint the worker creates.
# Ingress TCP 4000 only from the MCP server SG(s).
resource "aws_security_group" "customer_endpoints" {
  name        = "${local.full_name}-customer-endpoints-sg"
  description = "Customer VPC endpoints: ingress 4000 from MCP server SGs"
  vpc_id      = var.vpc_id
  tags        = merge(local.tags, { Name = "${local.full_name}-customer-endpoints-sg" })
}

resource "aws_vpc_security_group_ingress_rule" "from_clients" {
  for_each = toset(var.customer_endpoint_client_sg_ids)

  security_group_id            = aws_security_group.customer_endpoints.id
  referenced_security_group_id = each.value
  ip_protocol                  = "tcp"
  from_port                    = 4000
  to_port                      = 4000
  description                  = "TiDB traffic from MCP server"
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

  # No port mappings and no Service Connect: the worker exposes nothing and
  # is reached only through the meta DB request table.
  container_definitions = jsonencode([merge({
    name      = var.name
    image     = var.image
    essential = true
    environment = concat(
      [for k, v in var.environment : { name = k, value = v }],
      [{
        name  = "ENDPOINT_SECURITY_GROUP_ID"
        value = aws_security_group.customer_endpoints.id
      }],
    )
    secrets = [for k, v in var.secrets : { name = k, valueFrom = v }]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.this.name
        awslogs-region        = data.aws_region.current.region
        awslogs-stream-prefix = var.name
      }
    }
    healthCheck = {
      command     = ["CMD-SHELL", "test -f /tmp/heartbeat && test $(($(date +%s) - $(stat -c %Y /tmp/heartbeat))) -lt 120"]
      interval    = 60
      timeout     = 10
      retries     = 3
      startPeriod = 60
    }
  }, local.hardening)])

  tags = local.tags
}

resource "aws_ecs_service" "this" {
  name            = var.name
  cluster         = var.cluster_arn
  task_definition = aws_ecs_task_definition.this.arn
  launch_type     = "FARGATE"
  desired_count   = 1

  # No shell into the worker (also blocked by the read-only root filesystem
  # and the task role's explicit deny).
  enable_execute_command = false

  # Single worker: never run two copies, so lease claims are not contended.
  deployment_minimum_healthy_percent = 0
  deployment_maximum_percent         = 100

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = var.private_subnet_ids
    security_groups  = [aws_security_group.worker.id]
    assign_public_ip = false
  }

  # No service_connect_configuration: the worker is not discoverable.
  force_new_deployment = true

  tags = local.tags
}
