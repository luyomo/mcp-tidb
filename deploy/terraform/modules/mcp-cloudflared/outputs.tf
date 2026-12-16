output "service_name" {
  description = "Name of the cloudflared ECS service"
  value       = aws_ecs_service.this.name
}
