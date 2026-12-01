# Alarms by email, to the bootstrap stack's SNS topic, once when they start and once when they end.
#
# The app's own metrics reach CloudWatch through the ADOT collector with the OTel name as is
# (crossexam.pool.stuck), the code's labels (pool) and OTelLib, the name of the code that made the number
# (crossexam.monitor). An alarm on them must name every dimension: one without OTelLib would watch a metric
# that never gets a point. One point a minute (METRICS_EVERY_S=60), so every period is 60 s.

data "aws_sns_topic" "alerts" {
  name = "crossexam-alerts" # infra/bootstrap
}

locals {
  alarm_actions = [data.aws_sns_topic.alerts.arn]
}

# ---- The database is down ----
# Two signals, because "down" has two meanings:
#   a) seen from the app: the load balancer's health check is /api/health, which runs `select 1` (through the
#      screen server and the API). No healthy target for 3 minutes = nobody can work. It also fires when the
#      API itself is down: the email says which to check first.
#   b) seen by AWS: RDS's own events (the instance failed, rebooted, ran out of storage), sent as they happen.
resource "aws_cloudwatch_metric_alarm" "database_unreachable" {
  alarm_name          = "${local.name}-database-unreachable"
  alarm_description   = "The screen's health check (/api/health: web -> API -> database) has failed for 3 minutes. Look at RDS (console: Databases > crossexam) first, then the API's log group /crossexam/api."
  namespace           = "AWS/ApplicationELB"
  metric_name         = "HealthyHostCount"
  dimensions          = { LoadBalancer = aws_lb.main.arn_suffix, TargetGroup = aws_lb_target_group.web.arn_suffix }
  statistic           = "Minimum"
  period              = 60
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  treat_missing_data  = "breaching"
  alarm_actions       = local.alarm_actions
  ok_actions          = local.alarm_actions
}

resource "aws_db_event_subscription" "db" {
  name             = "${local.name}-db-events"
  sns_topic        = data.aws_sns_topic.alerts.arn
  source_type      = "db-instance"
  source_ids       = [aws_db_instance.db.identifier]
  event_categories = ["availability", "failure", "low storage", "failover"]
}

# ---- A message in a dead-letter queue ----
# It kept crashing in a way the job could not record (app/workers/lambdas.py): a bug, not a busy month end.
resource "aws_cloudwatch_metric_alarm" "dead_letters" {
  for_each            = local.work
  alarm_name          = "${local.name}-${each.key}-dead-letters"
  alarm_description   = "A message reached ${aws_sqs_queue.dead[each.key].name}. Look at the ${each.value.pool} function's log (/${local.name}/${each.value.pool}) for \"message failed\", fix, then move the message back with the SQS console's redrive."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.dead[each.key].name }
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_actions
  ok_actions          = local.alarm_actions
}

# ---- A pool is stuck: work waits and nothing moves ----
# The verdict is code (app/observability/system.py), published once a minute by the monitor Lambda as EMF: the
# metric's only dimension is `pool`. Waiting 2 minutes keeps one slow minute from paging anyone.
resource "aws_cloudwatch_metric_alarm" "pool_stuck" {
  for_each            = toset(["reader", "agent"])
  alarm_name          = "${local.name}-${each.key}-pool-stuck"
  alarm_description   = "The ${each.key} pool is stuck: work waits and nothing finished in 5 minutes. Open /api/ops, then the ${each.key} function's log (/${local.name}/${each.key}) and its SQS trigger (enabled? throttled?)."
  namespace           = var.metrics_namespace
  metric_name         = "crossexam.pool.stuck"
  dimensions          = { pool = each.key }
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 2
  datapoints_to_alarm = 2
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "notBreaching" # silence is the next alarm's job
  alarm_actions       = local.alarm_actions
  ok_actions          = local.alarm_actions
}

# ---- The monitor is silent ----
# No pool numbers for 3 minutes: the monitor Lambda fails or its schedule stopped. The work may be fine, but the
# alarm above can no longer see it, so missing points ARE the problem here.
resource "aws_cloudwatch_metric_alarm" "monitor_silent" {
  alarm_name          = "${local.name}-monitor-silent"
  alarm_description   = "No numbers from the monitor for 3 minutes. Look at its log (/${local.name}/monitor) and its schedule (EventBridge rule ${local.name}-monitor)."
  namespace           = var.metrics_namespace
  metric_name         = "crossexam.pool.waiting"
  dimensions          = { pool = "reader" }
  statistic           = "SampleCount"
  period              = 60
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  treat_missing_data  = "breaching"
  alarm_actions       = local.alarm_actions
  ok_actions          = local.alarm_actions
}
