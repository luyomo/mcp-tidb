variable "name" {
  description = "ECS cluster name prefix, e.g. mcp-use1 (used in the task family)"
  type        = string
}

variable "region_short" {
  description = "Short region name used for the mcp:region tag, e.g. use1 or apne1"
  type        = string
}

variable "cluster_arn" {
  type = string
}

variable "namespace_arn" {
  description = "Service Connect namespace for MCP services in this region"
  type        = string
}

variable "private_subnet_ids" {
  type = list(string)
}

variable "security_group_id" {
  type = string
}

variable "execution_role_arn" {
  type = string
}

variable "task_role_arn" {
  type = string
}

variable "log_group_name" {
  type = string
}

variable "tunnel_token_secret_arn" {
  description = "Secrets Manager ARN of the Cloudflare tunnel token (its current version must exist first)"
  type        = string
}

variable "image" {
  description = "Pin a real version, not :latest"
  type        = string
  default     = "cloudflare/cloudflared:2026.12.0"
}

variable "desired_count" {
  description = "Number of cloudflared connectors (stateless, 2 for availability)"
  type        = number
  default     = 2
}

variable "service_connect_names" {
  description = "All Service Connect discovery names (\"name:port\") in this region. cloudflared is redeployed whenever this set changes because a running task keeps the endpoints it saw when it started (R26)."
  type        = list(string)
  default     = []
}

variable "hardened_runtime" {
  description = "Read-only root filesystem, every Linux capability dropped and core dumps disabled. The upstream cloudflared image already runs as the non-root user 65532 and writes nothing to disk in token mode."
  type        = bool
  default     = true
}

variable "tags" {
  type    = map(string)
  default = {}
}
