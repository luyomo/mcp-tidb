variable "vpc_cidr" {
  description = "CIDR of the dedicated MCP VPC in this region"
  type        = string
  default     = "10.60.0.0/16"
}

variable "az_count" {
  type    = number
  default = 2
}

variable "single_nat_gateway" {
  description = "One NAT for all AZs (cheaper) instead of one per AZ"
  type        = bool
  default     = true
}

variable "cloudflare_account_id" {
  type = string
}

variable "cloudflare_api_token_secret_id" {
  description = "Secrets Manager secret holding the Cloudflare API token (plain string). null = use $CLOUDFLARE_API_TOKEN."
  type        = string
  default     = "terraform/cloudflare-api-token"
}

variable "cloudflare_api_token_secret_region" {
  type    = string
  default = "us-east-1"
}

variable "cloudflare_zone_id" {
  description = "Zone ID of the base domain (tidbkit.com)"
  type        = string
}

variable "base_domain" {
  type    = string
  default = "tidbkit.com"
}

variable "cloudflared_image" {
  type    = string
  default = "cloudflare/cloudflared:2026.12.0"
}

variable "meta_db_endpoint_service_name" {
  description = "TiDB Cloud private endpoint service name for the regional meta DB"
  type        = string
  default     = null
}

variable "endpoint_only_azs" {
  description = "Extra AZs with an endpoint-only subnet for the meta DB endpoint (e.g. when the TiDB service is only offered in us-east-1d)"
  type        = list(string)
  default     = []
}

variable "meta_db_private_dns_enabled" {
  description = "Enable private DNS for the TiDB Cloud interface endpoint"
  type        = bool
  default     = true
}

variable "services" {
  description = "Regional app services; public hostname is configurable per service"
  type = map(object({
    image                     = string
    container_port            = optional(number, 8080)
    internal_port             = optional(number)
    internal_discovery_suffix = optional(string, "-internal")
    internal_clients          = optional(list(string), [])
    meta_db_client            = optional(bool, false)
    public                    = optional(bool, true)
    hostname_prefix           = optional(string)
    extra_hostnames           = optional(list(string), [])
    cpu                       = optional(number, 256)
    memory                    = optional(number, 512)
    cpu_architecture          = optional(string, "X86_64")
    desired_count             = optional(number, 1)
    stateful                  = optional(bool, true)
    environment               = optional(map(string), {})
    secrets                   = optional(map(string), {})
    task_role_policy_json     = optional(string)
    health_check_command      = optional(list(string))
  }))

  validation {
    condition = alltrue(flatten([
      for s in values(var.services) : [
        for client in s.internal_clients :
        s.internal_port != null && contains(keys(var.services), client)
      ]
    ]))
    error_message = "Each internal_clients entry must name an existing service and its server must define internal_port."
  }

  validation {
    condition     = contains(keys(var.services), "tidb-mcp") && var.services["tidb-mcp"].desired_count == 1
    error_message = "The regional tidb-mcp service must run exactly one task because unlock state is process-local."
  }

  # R27: a placeholder image tag once deployed and caused a CannotPullContainerError
  # outage, so refuse to plan while any REPLACE placeholder remains.
  validation {
    condition = alltrue(flatten([
      for name, s in var.services : concat(
        [!can(regex("REPLACE", s.image))],
        [for v in values(s.environment) : !can(regex("REPLACE", v))],
        [for v in values(s.secrets) : !can(regex("REPLACE", v))],
      )
    ]))
    error_message = "No REPLACE placeholder may remain in services.*.image, services.*.environment or services.*.secrets; replace every placeholder before planning (a placeholder image tag took us-east-1 MCP down with CannotPullContainerError)."
  }
}

variable "tags" {
  type = map(string)
  default = {
    Project   = "mcp"
    ManagedBy = "terraform"
  }
}
