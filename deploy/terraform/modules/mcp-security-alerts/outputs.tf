output "topic_arn" {
  description = "SNS topic that receives the security alerts (subscribe more endpoints here)"
  value       = aws_sns_topic.alerts.arn
}

output "rule_names" {
  value = [for r in aws_cloudwatch_event_rule.this : r.name]
}
