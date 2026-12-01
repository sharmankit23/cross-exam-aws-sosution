# One log group per container, kept 7 days. The app writes JSON lines to stdout (LOG_FORMAT=json);
# ECS's awslogs driver sends them here, where CloudWatch Logs Insights can query their fields
# (e.g. `filter pack_id = 42`). Terraform owns the groups, so `destroy` removes them too.

locals {
  containers = ["api", "web", "adot"]
}

resource "aws_cloudwatch_log_group" "app" {
  for_each          = toset(local.containers)
  name              = "/${local.name}/${each.key}"
  retention_in_days = var.log_retention_days
}

# Where the ADOT sidecar writes metrics as EMF (otel-collector.yaml: log_group_name).
resource "aws_cloudwatch_log_group" "metrics" {
  name              = "/${local.name}/metrics"
  retention_in_days = var.log_retention_days
}
