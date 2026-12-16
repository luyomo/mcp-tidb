variable "name" {
  description = "Name prefix, e.g. mcp-apne1"
  type        = string
}

variable "cidr" {
  description = "VPC CIDR (/16). Keep it unique across regions and VPCs you may peer with."
  type        = string
}

variable "az_count" {
  description = "Number of AZs (one public + one private subnet in each)"
  type        = number
  default     = 2

  validation {
    condition     = var.az_count >= 2 && var.az_count <= 4
    error_message = "az_count must be between 2 and 4."
  }
}

variable "single_nat_gateway" {
  description = "true: one NAT gateway for all AZs (cheaper). false: one per AZ (survives an AZ outage)."
  type        = bool
  default     = true
}

variable "meta_db_endpoint_service_name" {
  description = "Optional TiDB Cloud PrivateLink endpoint service name"
  type        = string
  default     = null
}

variable "meta_db_private_dns_enabled" {
  description = "Whether the TiDB endpoint service supports private DNS"
  type        = bool
  default     = true
}

variable "endpoint_only_azs" {
  description = "Extra AZs that get a small subnet used only for the meta DB endpoint (no ECS tasks, no routes). Needed when the TiDB endpoint service is not offered in any of the VPC's AZs."
  type        = list(string)
  default     = []
}

variable "meta_db_client_security_group_ids" {
  description = "Optional security groups allowed to reach the meta DB endpoint on TCP 4000"
  type        = list(string)
  default     = []
}

variable "tags" {
  type    = map(string)
  default = {}
}
