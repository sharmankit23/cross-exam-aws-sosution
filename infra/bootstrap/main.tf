# What must exist BEFORE the main stack (infra/main), and stays when the main stack is destroyed.
#
#   the state bucket   where the main stack's Terraform state lives (S3, versioned, encrypted, locked by a
#                      lock file in the bucket itself: Terraform >= 1.10 needs no DynamoDB table for that)
#   the ECR repository the app's image. Kept across sessions, so a deploy pushes only the layers that changed
#                      instead of ~1 GB every time. A few images cost about US$0.10 a month.
#   the AWS Budget     an email when the month's spend passes the limit. It must exist before the first
#                      `apply` of anything that costs money, and it must outlive every `destroy`.
#   the alerts topic   SNS: where the main stack's alarms send their emails. Confirmed once.
#
# Applied once, on its own: `.\run.ps1 aws-bootstrap`, or by hand in this folder (terraform init, then
# terraform apply; terraform.tfvars.example lists its values). Its own state is a local file
# (infra/bootstrap/terraform.tfstate, git-ignored): the bucket it creates cannot hold the state of the code that creates it. Lose that file and
# these three things still exist; `terraform import` brings them back under control.

terraform {
  required_version = ">= 1.11"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.74" }
  }
}

variable "region" {
  type    = string
  default = "ap-south-1"
}

variable "alert_email" {
  description = "Who gets the budget emails (ALERT_EMAIL in .env). AWS sends a confirmation mail first."
  type        = string
  validation {
    condition     = can(regex("^[^@ ]+@[^@ ]+\\.[^@ ]+$", var.alert_email))
    error_message = "Set ALERT_EMAIL in .env to an email address."
  }
}

variable "budget_usd" {
  description = "Monthly limit. Emails at 50% and 100% of it (actual), and when the forecast passes 100%."
  type        = number
  default     = 20
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = "crossexam", Stack = "bootstrap" }
  }
}

data "aws_caller_identity" "me" {}

# ---- the state bucket ----
resource "aws_s3_bucket" "state" {
  bucket = "crossexam-tfstate-${data.aws_caller_identity.me.account_id}" # bucket names are global: the account id makes it ours
}

resource "aws_s3_bucket_versioning" "state" {
  bucket = aws_s3_bucket.state.id
  versioning_configuration { status = "Enabled" } # an earlier state can be restored if an apply goes wrong
}

resource "aws_s3_bucket_server_side_encryption_configuration" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" } # the state holds the database password
  }
}

resource "aws_s3_bucket_public_access_block" "state" {
  bucket                  = aws_s3_bucket.state.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# ---- the image repository ----
resource "aws_ecr_repository" "app" {
  name                 = "crossexam"
  image_tag_mutability = "IMMUTABLE" # a tag always means the same image: a task never runs code nobody deployed
  force_delete         = true        # destroying the bootstrap stack may delete the images in it
  image_scanning_configuration { scan_on_push = true }
}

resource "aws_ecr_lifecycle_policy" "app" {
  repository = aws_ecr_repository.app.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the last 5 images (enough to go back a few deploys)"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 5 }
      action       = { type = "expire" }
    }]
  })
}

# ---- the budget ----
resource "aws_budgets_budget" "monthly" {
  name         = "crossexam-monthly"
  budget_type  = "COST"
  limit_amount = tostring(var.budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 50
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.alert_email]
  }
  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.alert_email]
  }
  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED" # e.g. a stack left running: the forecast passes the limit days early
    subscriber_email_addresses = [var.alert_email]
  }
}

# ---- where alarms go ----
# Here, not in the main stack: an email subscription must be confirmed (AWS mails a link), and a topic made
# again on every deploy would need confirming again every session. The main stack's alarms (infra/main/alarms.tf)
# and the database's events publish to it.
resource "aws_sns_topic" "alerts" {
  name = "crossexam-alerts"
}

resource "aws_sns_topic_subscription" "alerts_email" {
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

# Who may publish: CloudWatch alarms and RDS event notifications, of this account only. (Setting a policy
# replaces SNS's default one, so the owner's own rights are listed again first.)
data "aws_iam_policy_document" "alerts" {
  statement {
    sid       = "Owner"
    actions   = ["SNS:GetTopicAttributes", "SNS:SetTopicAttributes", "SNS:Subscribe", "SNS:ListSubscriptionsByTopic", "SNS:Publish", "SNS:DeleteTopic", "SNS:AddPermission", "SNS:RemovePermission", "SNS:Receive"]
    resources = [aws_sns_topic.alerts.arn]
    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${data.aws_caller_identity.me.account_id}:root"]
    }
  }
  statement {
    sid       = "AlarmsAndDatabaseEvents"
    actions   = ["SNS:Publish"]
    resources = [aws_sns_topic.alerts.arn]
    principals {
      type        = "Service"
      identifiers = ["cloudwatch.amazonaws.com", "events.rds.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.me.account_id]
    }
  }
}

resource "aws_sns_topic_policy" "alerts" {
  arn    = aws_sns_topic.alerts.arn
  policy = data.aws_iam_policy_document.alerts.json
}

output "state_bucket" { value = aws_s3_bucket.state.bucket }
output "alerts_topic_arn" { value = aws_sns_topic.alerts.arn }
output "ecr_repository_url" { value = aws_ecr_repository.app.repository_url }
