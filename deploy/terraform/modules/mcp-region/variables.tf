variable "region_short" {
  description = "Short region name used in resource names and the Service Connect namespace, e.g. apne1 or use1"
  type        = string
}

variable "vpc_id" {
  description = "VPC that hosts the MCP services"
  type        = string
}

variable "private_subnet_ids" {
  description = "Private subnets with a NAT route, in 2-3 AZs"
  type        = list(string)
}

variable "cloudflare_account_id" {
  type = string
}

variable "cloudflare_zone_id" {
  description = "Zone ID of tidbkit.com"
  type        = string
}

variable "routes" {
  description = "Public hostname -> MCP service (Service Connect name and port) in this region"
  type = list(object({
    hostname     = string
    service_name = string
    port         = number
  }))
}

variable "cloudflared_image" {
  description = "Pin a real version, not :latest"
  type        = string
  default     = "cloudflare/cloudflared:2026.12.0"
}

variable "cloudflared_count" {
  description = "Number of cloudflared connectors (stateless, 2 for availability)"
  type        = number
  default     = 2
}

variable "kms_key_arn" {
  description = "Optional customer-managed KMS key for the tunnel token secret"
  type        = string
  default     = null
}

variable "log_retention_days" {
  type    = number
  default = 30
}

variable "tags" {
  type    = map(string)
  default = {}
}
