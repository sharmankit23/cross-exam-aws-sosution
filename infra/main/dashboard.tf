# One CloudWatch dashboard for whoever runs CrossExam. Each row answers one question, top to bottom:
#
#   is anything wrong?          the alarms
#   is the work moving?         work waiting per pool (the database's view), finished, SQS queues, dead letters
#   are the machines healthy?   Lambda runs, errors, throttles and the account's concurrency; work by outcome
#   are the agents healthy?     AgentCore Runtime and Gateway (AWS's own metrics)
#   what do the models cost?    model calls, cost, tokens and rate-limiter waits from the cost ledger
#   what came out?              shipments by route, automatic approvals, the confidence gate and the guards
#   what went wrong, in words?  the latest warnings and errors from every log group
#
# Where the numbers come from:
#   CrossExam namespace   the app's own metrics: EMF lines from the Lambdas (only our labels), the ADOT sidecar
#                         of the API task (also an OTelLib label), and the monitor Lambda once a minute: the
#                         system's view from SQS and PostgreSQL, and the cost ledger's previous whole minute.
#                         The agents in Runtime publish no metrics of their own: their model calls are counted
#                         in the ledger like every other call.
#   AWS/*                 what AWS publishes by itself (Lambda, SQS, Bedrock-AgentCore).
#
# Labels the code chooses at run time (agent, model, route, doc_type ...) are found with SEARCH(), so a new
# agent or model shows up without a change here. Up to 3 dashboards are free (CloudWatch's always-free tier).

locals {
  ns = var.metrics_namespace

  dashboard_functions = merge({ for k, f in aws_lambda_function.fn : k => f.function_name },
  { tools = aws_lambda_function.tools.function_name })

  alarm_arns = concat(
    [aws_cloudwatch_metric_alarm.database_unreachable.arn, aws_cloudwatch_metric_alarm.monitor_silent.arn],
    [for a in aws_cloudwatch_metric_alarm.pool_stuck : a.arn],
    [for a in aws_cloudwatch_metric_alarm.dead_letters : a.arn],
  )

  # Our own log groups (Terraform makes them), and the Runtime's: AgentCore makes and names that one when the
  # agents first write ("-DEFAULT" is the endpoint), so it has a widget of its own (empty until then).
  log_groups        = concat(["/${local.name}/api"], [for g in aws_cloudwatch_log_group.lambda : g.name], [aws_cloudwatch_log_group.tools.name])
  runtime_log_group = "/aws/bedrock-agentcore/runtimes/${aws_bedrockagentcore_agent_runtime.agents.agent_runtime_id}-DEFAULT"
  problems          = "fields @timestamp, @log, level, event, error | filter level in ['warning', 'error', 'critical'] | sort @timestamp desc | limit 50"

  # AgentCore's metrics name the runtime or gateway they are about in their Resource dimension (its ARN).
  this_agentcore = "(Resource=\"${aws_bedrockagentcore_agent_runtime.agents.agent_runtime_arn}\" OR Resource=\"${aws_bedrockagentcore_gateway.tools.gateway_arn}\")"

  # SEARCH() terms: {namespace, the exact label set} and the metric's name. The label sets are what the code
  # gives each metric (EMF writes them as the metric's dimensions).
  search = {
    ledger_cost   = "{${local.ns},agent,model} MetricName=\"crossexam.ledger.cost\""
    ledger_calls  = "{${local.ns},agent,model,ok} MetricName=\"crossexam.ledger.calls\""
    ledger_tokens = "{${local.ns},agent,direction} MetricName=\"crossexam.ledger.tokens\""
    ledger_waited = "{${local.ns},agent} MetricName=\"crossexam.ledger.waited\""
    packs         = "{${local.ns},route,status} MetricName=\"crossexam.packs\""
    low_conf      = "{${local.ns},doc_type,outcome} MetricName=\"crossexam.reading.low_confidence\""
    tasks         = "{${local.ns},state,task} MetricName=\"crossexam.task.duration.count\""
    auto_approve  = "{${local.ns},outcome} MetricName=\"crossexam.auto_approve\""
  }

  widgets = [
    # ---- is anything wrong? ----
    {
      type = "text", x = 0, y = 0, width = 24, height = 2,
      properties = { markdown = join("\n", [
        "# CrossExam",
        "The screen: [http://${aws_lb.main.dns_name}](http://${aws_lb.main.dns_name}) · **/api/ops**, **/api/stats**: the same numbers as JSON · model numbers: the cost ledger, one minute behind",
      ]) }
    },
    {
      type       = "alarm", x = 0, y = 2, width = 24, height = 3,
      properties = { title = "Alarms", alarms = local.alarm_arns, sortBy = "stateUpdatedTimestamp" }
    },

    # ---- is the work moving? ----
    {
      type = "metric", x = 0, y = 5, width = 6, height = 6,
      properties = {
        title   = "Work waiting (the database's view)", region = var.region, view = "timeSeries", period = 60, stat = "Maximum",
        metrics = [for p in ["reader", "agent"] : [local.ns, "crossexam.pool.waiting", "pool", p, { label = p }]]
      }
    },
    {
      type = "metric", x = 6, y = 5, width = 6, height = 6,
      properties = {
        title   = "Work finished in the last 5 minutes", region = var.region, view = "timeSeries", period = 60, stat = "Maximum",
        metrics = [for p in ["reader", "agent"] : [local.ns, "crossexam.pool.done", "pool", p, { label = p }]]
      }
    },
    {
      type = "metric", x = 12, y = 5, width = 6, height = 6,
      properties = {
        title   = "Messages waiting in SQS", region = var.region, view = "timeSeries", period = 60, stat = "Maximum",
        metrics = [for k, q in aws_sqs_queue.work : ["AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", q.name, { label = k }]]
      }
    },
    {
      type = "metric", x = 18, y = 5, width = 6, height = 6,
      properties = {
        title   = "Dead letters (should stay 0)", region = var.region, view = "timeSeries", period = 60, stat = "Maximum",
        metrics = [for k, q in aws_sqs_queue.dead : ["AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", q.name, { label = k }]]
      }
    },

    # ---- are the machines healthy? ----
    {
      type = "metric", x = 0, y = 11, width = 6, height = 6,
      properties = {
        title   = "Lambda runs", region = var.region, view = "timeSeries", period = 300, stat = "Sum",
        metrics = [for k, f in local.dashboard_functions : ["AWS/Lambda", "Invocations", "FunctionName", f, { label = k }]]
      }
    },
    {
      type = "metric", x = 6, y = 11, width = 6, height = 6,
      properties = {
        title = "Lambda errors and throttles", region = var.region, view = "timeSeries", period = 300, stat = "Sum",
        metrics = concat(
          [for k, f in local.dashboard_functions : ["AWS/Lambda", "Errors", "FunctionName", f, { label = "${k} errors" }]],
          [for k, f in local.dashboard_functions : ["AWS/Lambda", "Throttles", "FunctionName", f, { label = "${k} throttled" }]],
        )
      }
    },
    {
      type = "metric", x = 12, y = 11, width = 6, height = 6,
      properties = {
        title       = "Lambdas running at once (the account)", region = var.region, view = "timeSeries", period = 60, stat = "Maximum",
        metrics     = [["AWS/Lambda", "ConcurrentExecutions", { label = "running" }]],
        annotations = { horizontal = [{ label = "account quota", value = var.lambda_concurrency_quota }] }
      }
    },
    {
      type = "metric", x = 18, y = 11, width = 6, height = 6,
      properties = {
        title   = "Work by task and outcome (Lambdas)", region = var.region, view = "timeSeries", period = 300, stat = "Sum",
        metrics = [[{ expression = "SEARCH('${local.search.tasks}', 'Sum', 300)", id = "tasks" }]]
      }
    },

    # ---- are the agents healthy? (AWS's own metrics; the docs give no dimensions, so SEARCH finds them, kept to
    # THIS stack's runtime and gateway: the account may hold other AgentCore resources, and every apply after a
    # destroy makes a new runtime and gateway, whose old series CloudWatch keeps) ----
    {
      type = "metric", x = 0, y = 17, width = 12, height = 6,
      properties = {
        title   = "AgentCore calls (Runtime and Gateway)", region = var.region, view = "timeSeries", period = 300, stat = "Sum",
        metrics = [[{ expression = "SEARCH('Namespace=\"AWS/Bedrock-AgentCore\" MetricName=\"Invocations\" ${local.this_agentcore}', 'Sum', 300)", id = "calls" }]]
      }
    },
    {
      type = "metric", x = 12, y = 17, width = 12, height = 6,
      properties = {
        title = "AgentCore errors and throttles", region = var.region, view = "timeSeries", period = 300, stat = "Sum",
        metrics = [for i, m in ["SystemErrors", "UserErrors", "Throttles"] :
        [{ expression = "SEARCH('Namespace=\"AWS/Bedrock-AgentCore\" MetricName=\"${m}\" ${local.this_agentcore}', 'Sum', 300)", id = "e${i}" }]]
      }
    },

    # ---- what do the models cost? (the cost ledger: every call, Lambdas and Runtime alike) ----
    {
      type = "metric", x = 0, y = 23, width = 6, height = 6,
      properties = {
        # RUNNING_SUM over the time range: its latest point is the total so far, which is what the widget shows
        title  = "Model spend (US$) and calls in this time range", region = var.region, view = "singleValue",
        period = 300, stat = "Sum",
        metrics = [
          [{ expression = "RUNNING_SUM(SUM(SEARCH('${local.search.ledger_cost}', 'Sum', 300)))", id = "cost", label = "US$" }],
          [{ expression = "RUNNING_SUM(SUM(SEARCH('${local.search.ledger_calls}', 'Sum', 300)))", id = "calls", label = "model calls" }],
        ]
      }
    },
    {
      type = "metric", x = 6, y = 23, width = 9, height = 6,
      properties = {
        title   = "Spend by agent and model (US$ per 5 min)", region = var.region, view = "timeSeries", stacked = true,
        period  = 300, stat = "Sum",
        metrics = [[{ expression = "SEARCH('${local.search.ledger_cost}', 'Sum', 300)", id = "cost" }]]
      }
    },
    {
      type = "metric", x = 15, y = 23, width = 9, height = 6,
      properties = {
        title   = "Model calls by agent, model and ok (failed = ok false)", region = var.region, view = "timeSeries",
        period  = 300, stat = "Sum",
        metrics = [[{ expression = "SEARCH('${local.search.ledger_calls}', 'Sum', 300)", id = "calls" }]]
      }
    },
    {
      type = "metric", x = 0, y = 29, width = 12, height = 6,
      properties = {
        title   = "Tokens by agent", region = var.region, view = "timeSeries", stacked = true, period = 300, stat = "Sum",
        metrics = [[{ expression = "SEARCH('${local.search.ledger_tokens}', 'Sum', 300)", id = "tokens" }]]
      }
    },
    {
      type = "metric", x = 12, y = 29, width = 12, height = 6,
      properties = {
        title   = "Seconds waited for the shared rate limiter (rising: the provider's limit is the bottleneck)",
        region  = var.region, view = "timeSeries", period = 300, stat = "Sum",
        metrics = [[{ expression = "SEARCH('${local.search.ledger_waited}', 'Sum', 300)", id = "waited" }]]
      }
    },

    # ---- what came out? ----
    {
      type = "metric", x = 0, y = 35, width = 6, height = 6,
      properties = {
        title = "Decided automatically (% of decisions)", region = var.region, view = "singleValue", period = 300,
        stat  = "Maximum",
        metrics = [
          [local.ns, "crossexam.decisions", "by", "system", { id = "system", visible = false }],
          [local.ns, "crossexam.decisions", "by", "people", { id = "people", visible = false }],
          [{ expression = "100 * system / (system + people)", id = "rate", label = "automatic %" }],
          [local.ns, "crossexam.people.proposals_waiting", { label = "proposals waiting for a person" }],
        ]
      }
    },
    {
      type = "metric", x = 6, y = 35, width = 9, height = 6,
      properties = {
        title   = "Shipments by route and status", region = var.region, view = "timeSeries", period = 300, stat = "Maximum",
        metrics = [[{ expression = "SEARCH('${local.search.packs}', 'Maximum', 300)", id = "packs" }]]
      }
    },
    {
      type = "metric", x = 15, y = 35, width = 9, height = 6,
      properties = {
        title  = "The confidence gate, automatic approvals and the guards", region = var.region, view = "timeSeries",
        period = 300, stat = "Sum",
        metrics = [
          [{ expression = "SEARCH('${local.search.low_conf}', 'Sum', 300)", id = "unsure" }],
          [{ expression = "SEARCH('${local.search.auto_approve}', 'Sum', 300)", id = "auto" }],
          [{ expression = "SEARCH('Namespace=\"${local.ns}\" MetricName=\"crossexam.injection.lines\"', 'Sum', 300)", id = "injection" }],
          [{ expression = "SEARCH('Namespace=\"${local.ns}\" MetricName=\"crossexam.audit.refused\"', 'Sum', 300)", id = "refused" }],
        ]
      }
    },

    # ---- what went wrong, in words? ----
    {
      type = "log", x = 0, y = 41, width = 14, height = 7,
      properties = {
        title = "Latest warnings and errors: API and Lambdas", region = var.region, view = "table",
        query = "${join(" | ", [for g in local.log_groups : "SOURCE '${g}'"])} | ${local.problems}"
      }
    },
    {
      type = "log", x = 14, y = 41, width = 10, height = 7,
      properties = {
        title = "Latest warnings and errors: the agents (Runtime)", region = var.region, view = "table",
        query = "SOURCE '${local.runtime_log_group}' | ${local.problems}"
      }
    },
  ]
}

resource "aws_cloudwatch_dashboard" "main" {
  dashboard_name = local.name
  dashboard_body = jsonencode({ widgets = local.widgets })
}
