# The work: four Lambda functions from the app's one image (app/workers/lambdas.py).
#
#   function   handler           triggered by                          does
#   reader     sqs_handler       crossexam-reader-{urgent,normal,bulk}  read one file
#   agent      sqs_handler       crossexam-agent-{urgent,normal,bulk}   group a batch; hand investigations and
#                                                                         resolutions to AgentCore Runtime
#   sweeper    sweep_handler     every sweep_every_s (EventBridge)      send lost work again
#   monitor    monitor_handler   every minute (EventBridge)             the system's numbers as metrics
#
# Each runs in the private subnets (network.tf): the database has no public address, and the way out to
# OpenRouter, SQS, SSM and CloudWatch Logs is the NAT (nat.tf). An SQS trigger hands over one message at a
# time (batch_size 1) and keeps at most max_concurrency copies busy per queue; a failed message is reported on
# its own (ReportBatchItemFailures), so it alone comes back.
#
# Secrets: Lambda has no `secrets` like an ECS task. It gets the SSM parameter's NAME and reads the value at
# start (app/config.py: DB_PASSWORD_PARAMETER, OPENROUTER_API_KEY_PARAMETER), so neither value is ever in the
# function's configuration.
#
# Telemetry: logs are the app's JSON lines; metrics are EMF lines in the same log (METRICS_EXPORTER=emf), which
# CloudWatch turns into metrics. No traces from the Lambdas yet (STEP.md, part 9b).

locals {
  functions = {
    reader  = { handler = "app.workers.lambdas.sqs_handler", memory = var.reader_memory_mb, timeout = var.task_time_limit_s }
    agent   = { handler = "app.workers.lambdas.sqs_handler", memory = var.agent_memory_mb, timeout = var.task_time_limit_s }
    sweeper = { handler = "app.workers.lambdas.sweep_handler", memory = 512, timeout = 120 }
    monitor = { handler = "app.workers.lambdas.monitor_handler", memory = 512, timeout = 60 }
  }

  # The ECS task's settings, without what Lambda sets itself (AWS_REGION is reserved) or what only the ECS task
  # has (the collector next to it).
  lambda_env = merge(
    { for k, v in local.app_env : k => v if !contains(
    ["AWS_REGION", "AWS_DEFAULT_REGION", "OTEL_EXPORTER_OTLP_ENDPOINT", "METRICS_EXPORTER", "METRICS_EVERY_S", "TRACES_EXPORTER"], k) },
    {
      METRICS_EXPORTER        = "emf"
      TRACES_EXPORTER         = "none"
      DB_PASSWORD_PARAMETER   = aws_ssm_parameter.db_password.name
      DB_POOL_SIZE            = "1" # one message at a time; many Lambdas at once must not exhaust the database
      DB_MAX_OVERFLOW         = "2"
      DB_CHECKPOINT_POOL_SIZE = "2"
    },
    var.llm_provider == "openrouter" ? { OPENROUTER_API_KEY_PARAMETER = var.openrouter_key_parameter } : {}
  )
}

# ---- the role every function runs as ----
data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_iam_role" "lambda" {
  name               = "${local.name}-lambda"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

# Network interfaces in the VPC, and writing its logs.
resource "aws_iam_role_policy_attachment" "lambda_vpc" {
  role       = aws_iam_role.lambda.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole"
}

data "aws_iam_policy_document" "lambda" {
  statement {
    sid       = "Originals"
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = ["${aws_s3_bucket.originals.arn}/originals/*"]
  }
  statement {
    sid       = "ListForHead" # see iam.tf: without it a HEAD on a missing key answers 403, not 404
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.originals.arn]
  }
  statement {
    sid = "Queues" # take its own messages (the trigger), send the next step, delay a retry, count for the sweeper
    actions = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueAttributes",
    "sqs:SendMessage"]
    resources = [for q in aws_sqs_queue.work : q.arn]
  }
  statement {
    sid       = "RateLimiter"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem"]
    resources = [aws_dynamodb_table.ratelimit.arn]
  }
  statement {
    sid       = "StartAgents" # the agent function starts a job in AgentCore Runtime (agentcore.tf)
    actions   = ["bedrock-agentcore:InvokeAgentRuntime"]
    resources = [aws_bedrockagentcore_agent_runtime.agents.agent_runtime_arn, "${aws_bedrockagentcore_agent_runtime.agents.agent_runtime_arn}/*"]
  }
  statement {
    sid       = "Secrets"
    actions   = ["ssm:GetParameter"]
    resources = [aws_ssm_parameter.db_password.arn, local.openrouter_key_arn]
  }
}

resource "aws_iam_role_policy" "lambda" {
  name   = "app"
  role   = aws_iam_role.lambda.id
  policy = data.aws_iam_policy_document.lambda.json
}

# ---- the functions ----
resource "aws_cloudwatch_log_group" "lambda" {
  for_each          = local.functions
  name              = "/${local.name}/${each.key}"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "fn" {
  for_each      = local.functions
  function_name = "${local.name}-${each.key}"
  role          = aws_iam_role.lambda.arn
  package_type  = "Image"
  image_uri     = local.image
  architectures = ["arm64"] # Graviton: the image is built for linux/arm64 (scripts/build-image.sh), as Runtime needs
  memory_size   = each.value.memory
  timeout       = each.value.timeout

  image_config {
    entry_point       = ["python", "-m", "awslambdaric"] # Lambda's runtime client, inside our own image
    command           = [each.value.handler]
    working_directory = "/app"
  }

  vpc_config {
    subnet_ids         = aws_subnet.private[*].id
    security_group_ids = [aws_security_group.lambda.id]
  }

  environment {
    # AGENT_RUNTIME_ARN: the agent function hands investigations and resolutions to AgentCore Runtime (agentcore.tf)
    variables = merge(local.lambda_env, { SERVICE_NAME = each.key,
    AGENT_RUNTIME_ARN = aws_bedrockagentcore_agent_runtime.agents.agent_runtime_arn })
  }

  logging_config {
    log_format = "Text" # the app writes its own JSON lines (and EMF lines); Lambda must not wrap them
    log_group  = aws_cloudwatch_log_group.lambda[each.key].name
  }

  depends_on = [aws_iam_role_policy_attachment.lambda_vpc, aws_iam_role_policy.lambda, aws_route.private_out]
}

# ---- SQS -> the reader and agent functions ----
resource "aws_lambda_event_source_mapping" "work" {
  for_each                = local.work
  event_source_arn        = aws_sqs_queue.work[each.key].arn
  function_name           = aws_lambda_function.fn[each.value.pool].arn
  batch_size              = 1
  function_response_types = ["ReportBatchItemFailures"]
  scaling_config {
    maximum_concurrency = var.max_concurrency[each.key]
  }
}

# ---- the clock -> the sweeper and the monitor ----
locals {
  sweep_minutes = max(1, ceil(var.sweep_every_s / 60))
  schedules = {
    sweeper = local.sweep_minutes == 1 ? "rate(1 minute)" : "rate(${local.sweep_minutes} minutes)"
    monitor = "rate(1 minute)"
  }
}

resource "aws_cloudwatch_event_rule" "clock" {
  for_each            = local.schedules
  name                = "${local.name}-${each.key}"
  schedule_expression = each.value
}

resource "aws_cloudwatch_event_target" "clock" {
  for_each = local.schedules
  rule     = aws_cloudwatch_event_rule.clock[each.key].name
  arn      = aws_lambda_function.fn[each.key].arn
}

resource "aws_lambda_permission" "clock" {
  for_each      = local.schedules
  statement_id  = "clock"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.fn[each.key].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.clock[each.key].arn
}
