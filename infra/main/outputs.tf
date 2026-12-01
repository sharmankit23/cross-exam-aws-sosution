output "url" {
  description = "The screen (from allowed_cidr only)"
  value       = "http://${aws_lb.main.dns_name}"
}

output "cluster" { value = aws_ecs_cluster.main.name }
output "originals_bucket" { value = aws_s3_bucket.originals.bucket }
output "db_endpoint" { value = aws_db_instance.db.address }
output "image" { value = local.image }

output "logs" {
  description = "CloudWatch log groups, one per container"
  value       = { for k, g in aws_cloudwatch_log_group.app : k => g.name }
}
output "queues" { value = { for k, q in aws_sqs_queue.work : k => q.url } }
output "agent_runtime" { value = aws_bedrockagentcore_agent_runtime.agents.agent_runtime_arn }
output "tool_gateway" { value = aws_bedrockagentcore_gateway.tools.gateway_url }
output "functions" { value = { for k, f in aws_lambda_function.fn : k => f.function_name } }
output "nat" { value = var.nat_type == "instance" ? aws_instance.nat[0].id : aws_nat_gateway.nat[0].id }

output "dashboard" {
  description = "The CloudWatch dashboard"
  value       = "https://${var.region}.console.aws.amazon.com/cloudwatch/home?region=${var.region}#dashboards/dashboard/${aws_cloudwatch_dashboard.main.dashboard_name}"
}
