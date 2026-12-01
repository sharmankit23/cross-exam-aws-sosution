# The agents' tools behind AgentCore Gateway (app/agents/gateway.py, app/workers/lambdas.py: tool_handler).
#
#   AgentCore Runtime (the agents) ──MCP, signed with its role (IAM)──► gateway crossexam-tools
#                                    target crossexam (11 tools) ──lambda:InvokeFunction──► function crossexam-tools
#                                                                                             └─► RDS, S3, DynamoDB
#
# One function serves every tool (it reads the tool's name from Gateway's context): one deploy, one place for the
# checks code makes on every call (the shipment exists, a paper is that shipment's, a resolution is that shipment's,
# an email is exactly what a person approved). No API Gateway in between: Gateway calls a Lambda target directly.
#
# What the gateway advertises for each tool comes from tools.json, written from the code
# (python -m app.agents.gateway > infra/main/tools.json); a test fails when the two disagree. The ids the agent's
# code adds (pack_id, resolution_id) are required arguments there; the model's own view of the tools never has them.

locals {
  tools = jsondecode(file("${path.module}/tools.json"))
}

# ---- the function the gateway calls, with a role of its own ----
# Smaller than the other functions' role: it reads the database and calls the model only to embed a question
# (similar_cases); it sends no work to the queues and cannot start agents.
resource "aws_iam_role" "tools" {
  name               = "${local.name}-tools"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

resource "aws_iam_role_policy_attachment" "tools_vpc" {
  role       = aws_iam_role.tools.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole"
}

data "aws_iam_policy_document" "tools" {
  statement {
    sid       = "RateLimiter"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem"]
    resources = [aws_dynamodb_table.ratelimit.arn]
  }
  statement {
    sid       = "Secrets"
    actions   = ["ssm:GetParameter"]
    resources = [aws_ssm_parameter.db_password.arn, local.openrouter_key_arn]
  }
}

resource "aws_iam_role_policy" "tools" {
  name   = "tools"
  role   = aws_iam_role.tools.id
  policy = data.aws_iam_policy_document.tools.json
}

resource "aws_cloudwatch_log_group" "tools" {
  name              = "/${local.name}/tools"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "tools" {
  function_name = "${local.name}-tools"
  role          = aws_iam_role.tools.arn
  package_type  = "Image"
  image_uri     = local.image
  architectures = ["arm64"]
  memory_size   = 512
  timeout       = 60 # a tool reads the database (similar_cases also embeds its question once)

  image_config {
    entry_point       = ["python", "-m", "awslambdaric"]
    command           = ["app.workers.lambdas.tool_handler"]
    working_directory = "/app"
  }

  vpc_config {
    subnet_ids         = aws_subnet.private[*].id
    security_group_ids = [aws_security_group.lambda.id]
  }

  environment {
    variables = merge(local.lambda_env, { SERVICE_NAME = "tools" })
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.tools.name
  }

  depends_on = [aws_iam_role_policy_attachment.tools_vpc, aws_iam_role_policy.tools, aws_route.private_out]
}

# ---- the gateway's own role: it may call that one function, nothing else ----
data "aws_iam_policy_document" "gateway_assume" {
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
  }
}

resource "aws_iam_role" "gateway" {
  name               = "${local.name}-gateway"
  assume_role_policy = data.aws_iam_policy_document.gateway_assume.json
}

data "aws_iam_policy_document" "gateway" {
  statement {
    actions   = ["lambda:InvokeFunction"]
    resources = [aws_lambda_function.tools.arn]
  }
}

resource "aws_iam_role_policy" "gateway" {
  name   = "invoke-tools"
  role   = aws_iam_role.gateway.id
  policy = data.aws_iam_policy_document.gateway.json
}

# ---- the gateway and its one target ----
resource "aws_bedrockagentcore_gateway" "tools" {
  name            = "${local.name}-tools"
  description     = "CrossExam's agent tools: read-only views of one shipment, and two writes a person approved"
  role_arn        = aws_iam_role.gateway.arn
  protocol_type   = "MCP"
  authorizer_type = "AWS_IAM" # callers sign with their AWS role (the agents' runtime); no token or key to keep

  # The MCP version the agents speak (GATEWAY_MCP_VERSION in the Runtime, agentcore.tf): stated here, not left
  # to the gateway's default, so the two cannot drift apart.
  protocol_configuration {
    mcp {
      supported_versions = [var.gateway_mcp_version]
    }
  }
}

resource "aws_bedrockagentcore_gateway_target" "crossexam" {
  gateway_identifier = aws_bedrockagentcore_gateway.tools.gateway_id
  name               = "crossexam" # app/agents/gateway.py TARGET: tools are crossexam___<tool>
  description        = "The tool function"

  credential_provider_configuration {
    gateway_iam_role {}
  }

  target_configuration {
    mcp {
      lambda {
        lambda_arn = aws_lambda_function.tools.arn
        tool_schema {
          dynamic "inline_payload" {
            for_each = local.tools
            content {
              name        = inline_payload.value.name
              description = inline_payload.value.description
              input_schema {
                type = "object"
                dynamic "property" {
                  for_each = inline_payload.value.properties
                  content {
                    name        = property.value.name
                    type        = property.value.type
                    description = property.value.description
                    required    = property.value.required
                  }
                }
              }
            }
          }
        }
      }
    }
  }

  depends_on = [aws_iam_role_policy.gateway]
}
