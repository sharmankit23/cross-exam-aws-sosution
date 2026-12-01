# Two roles, because two different things act:
#
#   execution role  ECS itself, before the code runs: pull the image from ECR, read the two secrets from
#                   SSM, create the log streams. The code inside the task never gets these rights.
#   task role       the code inside the task (and its ADOT sidecar): the originals bucket, CloudWatch
#                   (metrics arrive as EMF log lines) and X-Ray. No AWS keys anywhere: the SDK (boto3)
#                   and the collector find the role's short-lived credentials themselves.
#
# Each allows only what is listed, on only these resources.

data "aws_iam_policy_document" "ecs_tasks_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
    condition { # only tasks of this account may take the role (protects against the "confused deputy")
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

# ---- execution role ----
resource "aws_iam_role" "execution" {
  name               = "${local.name}-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy" # ECR pull + log streams
}

data "aws_iam_policy_document" "execution_secrets" {
  statement {
    actions   = ["ssm:GetParameters"]
    resources = [aws_ssm_parameter.db_password.arn, local.openrouter_key_arn]
  }
}

resource "aws_iam_role_policy" "execution_secrets" {
  name   = "read-secrets"
  role   = aws_iam_role.execution.id
  policy = data.aws_iam_policy_document.execution_secrets.json
}

# ---- task role ----
resource "aws_iam_role" "task" {
  name               = "${local.name}-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

data "aws_iam_policy_document" "task" {
  statement {
    sid       = "Originals"
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = ["${aws_s3_bucket.originals.arn}/originals/*"] # S3_PREFIX
  }
  statement {
    # S3Storage asks HEAD before each PUT. Without ListBucket, S3 answers a HEAD on a missing key with
    # 403 instead of 404, and "not there yet" would look like "not allowed". (No s3:prefix condition: a HEAD
    # request has no prefix, so such a condition would never match and bring the 403 back.)
    sid       = "ListForHead"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.originals.arn]
  }
  statement {
    sid       = "MetricsAsEMF" # the collector writes metrics as log lines; CloudWatch turns them into metrics
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams", "logs:PutRetentionPolicy", "logs:CreateLogGroup"]
    resources = ["${aws_cloudwatch_log_group.metrics.arn}", "${aws_cloudwatch_log_group.metrics.arn}:*"]
  }
  statement {
    sid       = "DescribeLogGroups"
    actions   = ["logs:DescribeLogGroups"]
    resources = ["*"] # this call cannot be limited to one group
  }
  statement {
    sid       = "SendWork" # an upload, a person's answer, the investigate button: the API only sends
    actions   = ["sqs:SendMessage", "sqs:GetQueueAttributes"]
    resources = [for q in aws_sqs_queue.work : q.arn]
  }
  statement {
    sid       = "Traces"
    actions   = ["xray:PutTraceSegments", "xray:PutTelemetryRecords", "xray:GetSamplingRules", "xray:GetSamplingTargets", "xray:GetSamplingStatisticSummaries"]
    resources = ["*"] # X-Ray has no resource-level permissions for these
  }
}

resource "aws_iam_role_policy" "task" {
  name   = "app"
  role   = aws_iam_role.task.id
  policy = data.aws_iam_policy_document.task.json
}
