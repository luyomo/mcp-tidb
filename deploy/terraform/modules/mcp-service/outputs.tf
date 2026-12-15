output "service_name" {
  value = aws_ecs_service.this.name
}

output "security_group_id" {
  description = "Allow this SG on the TiDB endpoint (4000) and Aurora (3306) security groups"
  value       = aws_security_group.this.id
}

output "task_role_arn" {
  value = aws_iam_role.task.arn
}

output "execution_role_arn" {
  value = aws_iam_role.exec.arn
}
