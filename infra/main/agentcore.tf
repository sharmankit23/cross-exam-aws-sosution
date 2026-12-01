# The agents' runtime: Amazon Bedrock AgentCore Runtime runs investigations and resolutions (app/workers/agentcore.py,
# app/workers/runtime_server.py). The agent Lambda hands each such job to it and is done in seconds; the job runs
# on a microVM of its own, for as long as it needs (up to max_lifetime), and the microVM goes when it is idle.
#
#   agent Lambda ──InvokeAgentRuntime──► crossexam_agents (the app's image, APP_ROLE=agents, ARM64)
#                                           ├─► the tool gateway    the agents' tools (gateway.tf)
#                                           ├─► RDS (5432)          checkpoints
#                                           ├─► S3, DynamoDB         gateway endpoints (network.tf)
#                                           ├─► AgentCore Identity  the model key (identity.tf)
#                                           └─► NAT ─► OpenRouter, SQS (the next step, a retry), SSM, logs
#
# VPC mode: Runtime puts its network interfaces in the private subnets, with the Lambdas' security group (the
# database already admits it; nothing needs to reach Runtime from inside the VPC). Those subnets must be in the
# Availability Zones AgentCore supports; for ap-south-1 that is all three (aps1-az1, az2, az3). The first VPC runtime
# in an account makes the service-linked role AWSServiceRoleForBedrockAgentCoreNetwork by itself.
#
# Telemetry: logs go to CloudWatch Logs under /aws/bedrock-agentcore/runtimes/. Metrics are off here
# (METRICS_EXPORTER=none): whether EMF lines in Runtime's log groups become metrics is still to be checked; the cost
# of every model call is in the database's ledger either way. No traces yet, as for the Lambdas.

# ---- the role Runtime runs the agents as ----
data "aws_iam_policy_document" "agentcore_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["bedrock-agentcore.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["arn:aws:bedrock-agentcore:${var.region}:${local.account_id}:*"]
    }
  }
}

resource "aws_iam_role" "agentcore" {
  name               = "${local.name}-agentcore"
  assume_role_policy = data.aws_iam_policy_document.agentcore_assume.json
}

data "aws_iam_policy_document" "agentcore" {
  statement {
    sid       = "PullTheImage"
    actions   = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
    resources = ["arn:aws:ecr:${var.region}:${local.account_id}:repository/${local.name}"]
  }
  statement {
    sid       = "EcrToken"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"] # this call cannot be limited to one repository
  }
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"]
    resources = ["arn:aws:logs:${var.region}:${local.account_id}:log-group:/aws/bedrock-agentcore/runtimes/*"]
  }
  statement {
    sid       = "DescribeLogGroups"
    actions   = ["logs:DescribeLogGroups"]
    resources = ["*"]
  }
  statement {
    sid       = "RuntimeMetrics" # Runtime's own metrics (sessions, invocations), in its namespace only
    actions   = ["cloudwatch:PutMetricData"]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "cloudwatch:namespace"
      values   = ["bedrock-agentcore"]
    }
  }
  statement {
    sid       = "NextStepAndRetries" # an investigation sends its resolution; a temporary error sends the job again
    actions   = ["sqs:SendMessage", "sqs:GetQueueAttributes"]
    resources = [for q in aws_sqs_queue.work : q.arn]
  }
  statement {
    sid       = "RateLimiter"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem"]
    resources = [aws_dynamodb_table.ratelimit.arn]
  }
  statement {
    sid       = "Tools" # the agents' tools, through the gateway (gateway.tf)
    actions   = ["bedrock-agentcore:InvokeGateway"]
    resources = [aws_bedrockagentcore_gateway.tools.gateway_arn]
  }
  statement {
    sid       = "Secrets" # the database password only: the model key comes from Identity (identity.tf)
    actions   = ["ssm:GetParameter"]
    resources = [aws_ssm_parameter.db_password.arn]
  }
  dynamic "statement" {
    for_each = local.key_from_identity ? [1] : []
    content {
      sid       = "WorkloadToken" # a token for the stack's workload identity, when Runtime passes none
      actions   = ["bedrock-agentcore:GetWorkloadAccessToken"]
      resources = [local.identity_directory, aws_bedrockagentcore_workload_identity.agents[0].workload_identity_arn]
    }
  }
  dynamic "statement" {
    for_each = local.key_from_identity ? [1] : []
    content {
      sid     = "ModelKey" # the OpenRouter key, from this one provider only
      actions = ["bedrock-agentcore:GetResourceApiKey"]
      resources = concat([
        local.identity_directory,
        "arn:aws:bedrock-agentcore:${var.region}:${local.account_id}:token-vault/default",
        aws_bedrockagentcore_api_key_credential_provider.openrouter[0].credential_provider_arn,
      ], local.agent_workload_identities)
    }
  }
  dynamic "statement" {
    for_each = local.key_from_identity ? [1] : []
    content {
      sid       = "ModelKeySecret" # the secret behind the provider (whether Identity reads it as the caller: to check)
      actions   = ["secretsmanager:GetSecretValue"]
      resources = [aws_bedrockagentcore_api_key_credential_provider.openrouter[0].api_key_secret_arn[0].secret_arn]
    }
  }
}

resource "aws_iam_role_policy" "agentcore" {
  name   = "app"
  role   = aws_iam_role.agentcore.id
  policy = data.aws_iam_policy_document.agentcore.json
}

# ---- the runtime ----
resource "aws_bedrockagentcore_agent_runtime" "agents" {
  agent_runtime_name = "${local.name}_agents" # letters, digits and underscores
  description        = "CrossExam's investigating agents and resolver"
  role_arn           = aws_iam_role.agentcore.arn

  agent_runtime_artifact {
    container_configuration {
      container_uri = local.image
    }
  }

  network_configuration {
    network_mode = "VPC"
    network_mode_config {
      subnets         = aws_subnet.private[*].id
      security_groups = [aws_security_group.lambda.id]
    }
  }

  lifecycle_configuration {
    idle_runtime_session_timeout = var.agent_idle_timeout_s # a job's microVM goes this long after its job ended
    max_lifetime                 = var.agent_max_lifetime_s # and never lives longer than this
  }

  environment_variables = merge(
    { for k, v in local.lambda_env : k => v if k != "OPENROUTER_API_KEY_PARAMETER" }, # the key: from Identity
    {
      APP_ROLE                = "agents"                                       # app/main.py starts the Runtime server
      AGENT_TOOLS_GATEWAY_URL = aws_bedrockagentcore_gateway.tools.gateway_url # the tools run behind the gateway
      GATEWAY_MCP_VERSION     = var.gateway_mcp_version                        # the version the gateway accepts
      SERVICE_NAME            = "agents"
      METRICS_EXPORTER        = "none"
      AWS_DEFAULT_REGION      = var.region
    },
    local.key_from_identity ? {
      OPENROUTER_KEY_PROVIDER = aws_bedrockagentcore_api_key_credential_provider.openrouter[0].name
      AGENT_WORKLOAD_IDENTITY = aws_bedrockagentcore_workload_identity.agents[0].name
    } : {}
  )

  depends_on = [aws_iam_role_policy.agentcore, aws_route.private_out, aws_bedrockagentcore_gateway_target.crossexam]
}
