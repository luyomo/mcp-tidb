# Security alerts for one region: an SNS topic and EventBridge rules on the
# CloudTrail management events that could expose unlocked keys or secrets.
#
# The account's own administrators can still change ECS and IAM (an SCP is
# the only way to forbid that, and it lives in the organization's management
# account). What this module guarantees is that every such change is seen:
#
#   * ECS on this cluster: ExecuteCommand, UpdateService, RunTask, ...
#   * a new task definition revision for this deployment (image or settings
#     change, e.g. a different image that could log keys)
#   * an IAM change on any mcp-* role (e.g. removing the ECS Exec deny or
#     widening the endpoint worker's EC2 rights) -- IAM is global and its
#     events are delivered only in us-east-1, so watch_iam is set there only
#   * a read or change of the deployment's secrets by anyone other than the
#     ECS execution roles (which read them at every task start)
#
# Terraform applies show up too (they register task definitions and update
# services); the alert carries the principal, so expected deploys are easy to
# recognise.

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.0" }
  }
}

data "aws_region" "current" {}

data "aws_caller_identity" "current" {}

locals {
  region  = data.aws_region.current.region
  account = data.aws_caller_identity.current.account_id

  # One readable JSON message per alert, delivered through SNS.
  input_paths = {
    event     = "$.detail.eventName"
    principal = "$.detail.userIdentity.arn"
    source_ip = "$.detail.sourceIPAddress"
    time      = "$.time"
    region    = "$.region"
    request   = "$.detail.requestParameters"
  }
  input_template = <<-EOT
    {"alert": "mcp security: ${var.name}", "event": <event>, "principal": <principal>, "source_ip": <source_ip>, "time": <time>, "region": <region>, "request": <request>}
  EOT

  # The ECS execution roles read the secrets at every task start; everyone
  # else reading them is worth an alert.
  trusted_secret_reader_prefix = "arn:aws:sts::${local.account}:assumed-role/${var.trusted_role_prefix}"

  secret_id_patterns = flatten([
    for p in var.watched_secret_prefixes : [
      { prefix = p },
      { prefix = "arn:aws:secretsmanager:${local.region}:${local.account}:secret:${p}" },
    ]
  ])

  rules = merge(
    {
      ecs_cluster = {
        description = "ECS API calls on cluster ${var.ecs_cluster_name} (exec, service and task changes)"
        state       = "ENABLED"
        pattern = jsonencode({
          source        = ["aws.ecs"]
          "detail-type" = ["AWS API Call via CloudTrail"]
          detail = {
            eventName = [
              "ExecuteCommand", "UpdateService", "CreateService", "DeleteService",
              "RunTask", "StartTask", "UpdateCluster", "UpdateClusterSettings",
              "PutClusterCapacityProviders", "DeleteCluster",
            ]
            requestParameters = { cluster = [var.ecs_cluster_name, var.ecs_cluster_arn] }
          }
        })
      }
      ecs_task_definitions = {
        description = "New task definition revisions for ${var.task_family_prefix}*"
        state       = "ENABLED"
        pattern = jsonencode({
          source        = ["aws.ecs"]
          "detail-type" = ["AWS API Call via CloudTrail"]
          detail = {
            eventName         = ["RegisterTaskDefinition"]
            requestParameters = { family = [{ prefix = var.task_family_prefix }] }
          }
        })
      }
      secrets = {
        description = "Reads or changes of the deployment's secrets by anyone but the ECS execution roles"
        # GetSecretValue is a read-only management event; EventBridge delivers
        # those only to rules in this state.
        state = "ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS"
        pattern = jsonencode({
          source        = ["aws.secretsmanager"]
          "detail-type" = ["AWS API Call via CloudTrail"]
          detail = {
            eventName = [
              "GetSecretValue", "BatchGetSecretValue", "PutSecretValue", "UpdateSecret",
              "DeleteSecret", "RestoreSecret", "PutResourcePolicy", "DeleteResourcePolicy",
              "RotateSecret", "CancelRotateSecret",
            ]
            requestParameters = { secretId = local.secret_id_patterns }
            userIdentity      = { arn = [{ "anything-but" = { prefix = local.trusted_secret_reader_prefix } }] }
          }
        })
      }
    },
    var.watch_iam ? {
      iam_roles = {
        description = "IAM changes on ${var.watched_role_prefix}* roles (all regions; IAM events arrive in us-east-1)"
        state       = "ENABLED"
        pattern = jsonencode({
          source        = ["aws.iam"]
          "detail-type" = ["AWS API Call via CloudTrail"]
          detail = {
            eventName = [
              "PutRolePolicy", "DeleteRolePolicy", "AttachRolePolicy", "DetachRolePolicy",
              "UpdateAssumeRolePolicy", "PutRolePermissionsBoundary",
              "DeleteRolePermissionsBoundary", "CreateRole", "DeleteRole",
            ]
            requestParameters = { roleName = [{ prefix = var.watched_role_prefix }] }
          }
        })
      }
    } : {},
  )
}

resource "aws_sns_topic" "alerts" {
  # Not KMS-encrypted on purpose: EventBridge cannot publish to a topic that
  # uses the AWS-managed aws/sns key, and the messages carry API metadata only
  # (never secret values).
  name = "${var.name}-security-alerts"
  tags = var.tags
}

data "aws_iam_policy_document" "alerts" {
  statement {
    sid       = "EventBridgePublish"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.alerts.arn]
    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }
    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [for r in aws_cloudwatch_event_rule.this : r.arn]
    }
  }
}

resource "aws_sns_topic_policy" "alerts" {
  arn    = aws_sns_topic.alerts.arn
  policy = data.aws_iam_policy_document.alerts.json
}

resource "aws_sns_topic_subscription" "email" {
  for_each  = toset(var.alert_emails)
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = each.value
}

resource "aws_cloudwatch_event_rule" "this" {
  for_each = local.rules

  name          = "${var.name}-sec-${replace(each.key, "_", "-")}"
  description   = each.value.description
  state         = each.value.state
  event_pattern = each.value.pattern
  tags          = var.tags
}

resource "aws_cloudwatch_event_target" "this" {
  for_each = local.rules

  rule      = aws_cloudwatch_event_rule.this[each.key].name
  target_id = "sns"
  arn       = aws_sns_topic.alerts.arn

  input_transformer {
    input_paths    = local.input_paths
    input_template = local.input_template
  }
}
