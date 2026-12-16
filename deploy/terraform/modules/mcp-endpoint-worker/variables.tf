variable "name" {
  description = "Service name, e.g. endpoint-worker"
  type        = string
}

variable "image" {
  description = "Endpoint worker container image"
  type        = string
}

variable "cluster_arn" {
  type = string
}

variable "cluster_name" {
  type = string
}

variable "vpc_id" {
  type = string
}

variable "private_subnet_ids" {
  type = list(string)
}

variable "endpoint_subnets_by_az" {
  description = "Map of AZ -> subnet ID where customer VPC endpoints are placed. Must overlap the service's AZs."
  type        = map(string)
}

variable "allowed_service_owners" {
  description = "AWS account IDs that own the TiDB Cloud VPC endpoint services; the task role only allows creating endpoints owned by one of these"
  type        = list(string)
}

variable "meta_db_endpoint_security_group_id" {
  description = "Security group of the regional meta DB VPC endpoint, so the worker can reach the meta DB on 4000"
  type        = string
}

variable "customer_endpoint_client_sg_ids" {
  description = "Security groups allowed to reach customer endpoints on TCP 4000 (the MCP server SG)"
  type        = list(string)
  default     = []
}

variable "environment" {
  description = "Plain environment variables (REGION, VPC_ID, ENDPOINT_SUBNETS_BY_AZ, etc.)"
  type        = map(string)
  default     = {}
}

variable "secrets" {
  description = "Env var name -> Secrets Manager reference"
  type        = map(string)
  default     = {}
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
  type    = string
  default = "X86_64"
}

variable "log_retention_days" {
  type    = number
  default = 30
}

variable "tags" {
  type    = map(string)
  default = {}
}
