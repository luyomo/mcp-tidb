output "security_group_id" {
  description = "Worker security group (no ingress; egress to AWS APIs + meta DB)"
  value       = aws_security_group.worker.id
}

output "customer_endpoints_security_group_id" {
  description = "Security group attached to customer VPC endpoints (ingress 4000 from MCP server SGs)"
  value       = aws_security_group.customer_endpoints.id
}

output "task_role_arn" {
  value = aws_iam_role.task.arn
}
