output "cluster_arn" {
  value = aws_ecs_cluster.this.arn
}

output "cluster_name" {
  value = aws_ecs_cluster.this.name
}

output "namespace_arn" {
  description = "Service Connect namespace for MCP services in this region"
  value       = aws_service_discovery_http_namespace.this.arn
}

output "cloudflared_security_group_id" {
  description = "MCP services allow their port from this security group"
  value       = aws_security_group.cloudflared.id
}

output "tunnel_id" {
  value = cloudflare_zero_trust_tunnel_cloudflared.this.id
}

output "hostnames" {
  value = [for r in var.routes : r.hostname]
}
