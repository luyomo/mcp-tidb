variable "name" {
  description = "Name prefix, e.g. mcp-use1 (topic <name>-security-alerts, rules <name>-sec-*)"
  type        = string
}

variable "ecs_cluster_name" {
  type = string
}

variable "ecs_cluster_arn" {
  type = string
}

variable "task_family_prefix" {
  description = "Task definition family prefix of this deployment, e.g. mcp-use1-"
  type        = string
}

variable "watch_iam" {
  description = "Add the IAM role rule. IAM is global and CloudTrail delivers its events to EventBridge in us-east-1 only, so enable it in exactly one environment: us-east-1."
  type        = bool
  default     = false
}

variable "watched_role_prefix" {
  description = "IAM role name prefix to watch (all regions' deployment roles start with it)"
  type        = string
  default     = "mcp-"
}

variable "trusted_role_prefix" {
  description = "Role name prefix of the principals allowed to read the secrets without an alert (the ECS execution roles, mcp-<region>-*-exec)"
  type        = string
}

variable "watched_secret_prefixes" {
  description = "Secrets Manager secret name prefixes to watch, e.g. [\"tidb-mcp/use1/\", \"cloudflared/use1/\"]"
  type        = list(string)
}

variable "alert_emails" {
  description = "E-mail addresses subscribed to the alert topic. Each address must confirm the subscription from the e-mail AWS sends."
  type        = list(string)
  default     = []
}

variable "tags" {
  type    = map(string)
  default = {}
}
