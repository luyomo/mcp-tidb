variable "name" {
  description = "Service name; also its Service Connect DNS name (e.g. tidb-mcp)"
  type        = string
}

variable "image" {
  description = "Container image, e.g. <account>.dkr.ecr.<region>.amazonaws.com/yomo-mcp-server:<tag>"
  type        = string
}

variable "container_port" {
  type    = number
  default = 8080
}

variable "internal_port" {
  description = "Optional private HTTP listener port published only through Service Connect"
  type        = number
  default     = null

  validation {
    condition     = var.internal_port == null || (var.internal_port > 0 && var.internal_port <= 65535 && var.internal_port != var.container_port)
    error_message = "internal_port must be a valid TCP port distinct from container_port."
  }
}

variable "internal_discovery_suffix" {
  description = "Suffix for the private Service Connect discovery name"
  type        = string
  default     = "-internal"
}

variable "public" {
  description = "Whether cloudflared may reach and publish the public container port"
  type        = bool
  default     = true
}

variable "cpu" {
  type    = number
  default = 256
}

variable "memory" {
  type    = number
  default = 512
}

variable "cpu_architecture" {
  description = "ARM64 or X86_64; must match the image"
  type        = string
  default     = "X86_64"
}

variable "desired_count" {
  type    = number
  default = 1
}

variable "stateful" {
  description = "True if the server keeps state in memory (e.g. unlocked credentials): never run two copies during deploys"
  type        = bool
  default     = true
}

variable "environment" {
  description = "Plain, non-secret environment variables"
  type        = map(string)
  default     = {}
}

variable "secrets" {
  description = <<-EOT
    Env var name -> Secrets Manager reference. Either a secret ARN (whole value) or
    "<secret-arn>:<json-key>::" to pick one key of a JSON secret.
  EOT
  type        = map(string)
  default     = {}
}

variable "task_role_policy_json" {
  description = "Optional IAM policy for the app's own AWS calls at runtime"
  type        = string
  default     = null
}

variable "health_check_command" {
  description = "Optional container health check, e.g. [\"CMD-SHELL\", \"curl -fs http://localhost:8080/health || exit 1\"]"
  type        = list(string)
  default     = null
}

variable "service_connect_names" {
  description = "Service Connect discovery names (\"name:port\") this service must resolve. This service is redeployed whenever the set changes because a running task keeps the endpoints it saw when it started (R26)."
  type        = list(string)
  default     = []
}

variable "hardened_runtime" {
  description = "Run the container with a read-only root filesystem, as run_as_user, with every Linux capability dropped and core dumps disabled; /tmp is the only writable path. Needs an image built with the matching Dockerfile (non-root user, VOLUME /tmp). A read-only root filesystem also makes ECS Exec impossible."
  type        = bool
  default     = true
}

variable "run_as_user" {
  description = "uid:gid the container runs as when hardened_runtime is true (the images create uid 10001)"
  type        = string
  default     = "10001:10001"
}

variable "kms_key_arn" {
  description = "Customer-managed KMS key used by the secrets, if any"
  type        = string
  default     = null
}

# --- From the mcp-region module -------------------------------------------

variable "cluster_arn" {
  type = string
}

variable "cluster_name" {
  type = string
}

variable "namespace_arn" {
  type = string
}

variable "cloudflared_security_group_id" {
  type = string
}

variable "vpc_id" {
  type = string
}

variable "private_subnet_ids" {
  type = list(string)
}

variable "log_retention_days" {
  type    = number
  default = 30
}

variable "tags" {
  type    = map(string)
  default = {}
}
