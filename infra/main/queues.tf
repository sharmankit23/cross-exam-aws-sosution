# The queues and the rate limiter's table.
#
# Six SQS standard queues, crossexam-{pool}-{priority} (app/workers/queue.py), each with its own dead-letter
# queue. Standard, not FIFO (STEP.md, decision 13): "exactly once" is already the database's job (leases, the
# one-winner claims, unique keys), and FIFO's deduplication lasts only 5 minutes.
#
# A message goes to its dead-letter queue after task_max_retries + 2 receives. Temporary errors are retried
# task_max_retries times, and on the last try the job records the failure itself and the message is deleted
# (app/workers/lambdas.py). So a message in a dead-letter queue is one that kept crashing: an alarm (alarms.tf).

locals {
  work = { for pair in setproduct(["reader", "agent"], ["urgent", "normal", "bulk"]) :
  "${pair[0]}-${pair[1]}" => { pool = pair[0], priority = pair[1] } }
  # what app/config.py's SQS_QUEUE_URL_TEMPLATE expects ({pool} and {priority} are filled in by the app)
  queue_url_template = "https://sqs.${var.region}.amazonaws.com/${local.account_id}/${local.name}-{pool}-{priority}"
}

resource "aws_sqs_queue" "dead" {
  for_each                  = local.work
  name                      = "${local.name}-${each.key}-dlq"
  message_retention_seconds = 1209600 # 14 days, the longest SQS keeps a message: time to look
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue" "work" {
  for_each                   = local.work
  name                       = "${local.name}-${each.key}"
  visibility_timeout_seconds = var.queue_visibility_timeout_s # must be at least the Lambda's timeout
  message_retention_seconds  = 345600                         # 4 days: a long weekend's backlog survives
  receive_wait_time_seconds  = 20                             # long polling: fewer empty receives
  sqs_managed_sse_enabled    = true
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.dead[each.key].arn
    maxReceiveCount     = var.task_max_retries + 2
  })
}

# The rate limiter's bucket (app/agents/ratelimit.py): one small item per bucket, a few writes a second at most.
resource "aws_dynamodb_table" "ratelimit" {
  name         = "${local.name}-ratelimit"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "bucket"

  attribute {
    name = "bucket"
    type = "S"
  }
  ttl {
    attribute_name = "expires_at" # a bucket nobody used for 10 minutes goes by itself
    enabled        = true
  }
}
