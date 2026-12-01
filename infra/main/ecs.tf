# The cluster and its one service: the API and the screen, the only part of CrossExam that runs all the time
# (the work runs in Lambda and AgentCore Runtime, fed by SQS). A task is one or more containers that share a
# network (localhost) and a size:
#
#   service          task size          containers                        capacity
#   web-api          0.5 vCPU, 1 GB     api, web, adot                    Fargate      exactly 1 (it migrates)
#
# The settings: the database in parts with sslmode=require, STORAGE_BACKEND=s3, JSON logs, OTLP to the
# sidecar on localhost.

resource "aws_ecs_cluster" "main" {
  name = local.name
  setting {
    name  = "containerInsights"
    value = "disabled" # its extra metrics are billed; the app's own metrics (ADOT) cover what we watch
  }
}

resource "aws_ecs_cluster_capacity_providers" "main" {
  cluster_name       = aws_ecs_cluster.main.name
  capacity_providers = ["FARGATE", "FARGATE_SPOT"]
}

locals {
  # local.image: image.tf (built by apply, or the image_tag given)

  # Every app container gets these.
  app_env = {
    DB_HOST                     = aws_db_instance.db.address
    DB_PORT                     = tostring(aws_db_instance.db.port)
    DB_NAME                     = aws_db_instance.db.db_name
    DB_USER                     = aws_db_instance.db.username
    DB_SSLMODE                  = "require"
    STORAGE_BACKEND             = "s3"
    S3_BUCKET                   = aws_s3_bucket.originals.bucket
    S3_PREFIX                   = "originals/"
    SQS_QUEUE_URL_TEMPLATE      = local.queue_url_template
    QUEUE_VISIBILITY_TIMEOUT_S  = tostring(var.queue_visibility_timeout_s)
    TASK_TIME_LIMIT_S           = tostring(var.task_time_limit_s)
    TASK_MAX_RETRIES            = tostring(var.task_max_retries)
    SWEEP_EVERY_S               = tostring(var.sweep_every_s)
    RATELIMIT_TABLE             = aws_dynamodb_table.ratelimit.name
    AWS_REGION                  = var.region
    AWS_DEFAULT_REGION          = var.region
    LLM_PROVIDER                = var.llm_provider
    LOG_FORMAT                  = "json"
    METRICS_EXPORTER            = "otlp"
    TRACES_EXPORTER             = "otlp"
    TRACES_SAMPLE_RATIO         = tostring(var.traces_sample_ratio)
    METRICS_EVERY_S             = "60"                    # CloudWatch's resolution: pushing more often only costs more
    OTEL_EXPORTER_OTLP_ENDPOINT = "http://localhost:4318" # the ADOT sidecar, in the same task
    TRACE_URL                   = "https://${var.region}.console.aws.amazon.com/cloudwatch/home?region=${var.region}#xray:traces/{xray_trace_id}"
  }

  # Read from SSM by ECS when the task starts (secrets.tf). The fake model needs no key.
  app_secrets = concat(
    [{ name = "DB_PASSWORD", valueFrom = aws_ssm_parameter.db_password.arn }],
    var.llm_provider == "openrouter" ? [{ name = "OPENROUTER_API_KEY", valueFrom = local.openrouter_key_arn }] : []
  )

  env_list = [for k, v in local.app_env : { name = k, value = v }]

  logs = { for c in local.containers : c => {
    logDriver = "awslogs"
    options = {
      awslogs-group         = aws_cloudwatch_log_group.app[c].name
      awslogs-region        = var.region
      awslogs-stream-prefix = "ecs" # stream name: ecs/<container>/<task id>
    }
  } }

  # The collector next to every task (infra/main/otel-collector.yaml, put in an environment variable so
  # nothing has to be mounted into Fargate). Not essential: if it dies, the app keeps working without telemetry.
  adot = {
    name             = "adot"
    image            = var.adot_image
    essential        = false
    environment      = [{ name = "AOT_CONFIG_CONTENT", value = file("${path.module}/otel-collector.yaml") }]
    healthCheck      = { command = ["/healthcheck"], interval = 15, timeout = 5, retries = 3, startPeriod = 10 }
    logConfiguration = local.logs["adot"]
  }
}

# ---------- web + api ----------
resource "aws_ecs_task_definition" "web_api" {
  family                   = "${local.name}-web-api"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64" # Graviton: the one image is ARM64, as AgentCore Runtime requires
  }

  container_definitions = jsonencode([
    {
      name         = "api"
      image        = local.image
      essential    = true
      command      = ["uvicorn", "app.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
      environment  = concat(local.env_list, [{ name = "SERVICE_NAME", value = "api" }])
      secrets      = local.app_secrets
      portMappings = [{ containerPort = 8000, protocol = "tcp" }]
      # /livez, not /readyz: a database outage is not cured by restarting the API.
      # startPeriod: the first start creates the tables and loads the master data.
      healthCheck      = { command = ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8000/livez')"], interval = 15, timeout = 5, retries = 3, startPeriod = 120 }
      logConfiguration = local.logs["api"]
    },
    {
      name             = "web"
      image            = local.image
      essential        = true
      command          = ["uvicorn", "app.ui.server:app", "--host", "0.0.0.0", "--port", "8080"]
      environment      = [{ name = "API_URL", value = "http://localhost:8000" }, { name = "SERVICE_NAME", value = "web" }, { name = "LOG_FORMAT", value = "json" }]
      portMappings     = [{ containerPort = 8080, protocol = "tcp" }]
      dependsOn        = [{ containerName = "api", condition = "HEALTHY" }]
      logConfiguration = local.logs["web"]
    },
    local.adot,
  ])
}

resource "aws_ecs_service" "web_api" {
  name            = "web-api"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.web_api.arn
  desired_count   = 1

  capacity_provider_strategy {
    capacity_provider = "FARGATE"
    weight            = 1
  }

  # One API task, ever: it migrates the database when it starts, and two at once could
  # both try. So a deploy stops the old task before it starts the new one: a minute without the screen.
  deployment_minimum_healthy_percent = 0
  deployment_maximum_percent         = 100
  deployment_circuit_breaker {
    enable   = true
    rollback = true # a new version that never gets healthy is replaced by the last one that did
  }
  health_check_grace_period_seconds = 180
  wait_for_steady_state             = true # `apply` returns when the screen answers, not before

  network_configuration {
    # The load balancer's own two subnets (network.tf, alb_subnets), never all three: a load balancer cannot use a
    # target in an Availability Zone it is not in. With all three, a task placed in the third zone failed its health
    # checks without ever receiving one.
    subnets          = local.alb_subnets
    security_groups  = [aws_security_group.tasks.id]
    assign_public_ip = true # how it reaches ECR, SSM and CloudWatch without a NAT Gateway (network.tf)
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.web.arn
    container_name   = "web"
    container_port   = 8080
  }

  depends_on = [aws_lb_listener.http, aws_ecs_cluster_capacity_providers.main]
}
