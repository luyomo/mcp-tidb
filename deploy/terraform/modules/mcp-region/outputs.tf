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

# Inputs for the mcp-cloudflared module (R26).

output "cloudflared_execution_role_arn" {
  value = aws_iam_role.cloudflared_exec.arn
}

output "cloudflared_task_role_arn" {
  value = aws_iam_role.cloudflared_task.arn
}

output "cloudflared_log_group_name" {
  value = aws_cloudwatch_log_group.cloudflared.name
}

output "tunnel_token_secret_arn" {
  description = "Tunnel-token secret ARN; references the current version so cloudflared starts only after the token is written"
  value       = aws_secretsmanager_secret_version.tunnel_token.secret_arn
}

output "tunnel_id" {
  value = cloudflare_zero_trust_tunnel_cloudflared.this.id
}

output "hostnames" {
  value = [for r in var.routes : r.hostname]
}
