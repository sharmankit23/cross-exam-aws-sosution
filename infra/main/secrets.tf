# Secrets live in SSM Parameter Store (SecureString, encrypted with AWS's own key; standard parameters are
# free). ECS reads them when it starts a task and hands them to the container as environment variables
# (`secrets` in ecs.tf): they are never in the task definition, the image or a log line.
#
#   /crossexam/db-password         generated here, new for every stack
#   /crossexam/openrouter-api-key  NOT managed here: run.ps1 puts it from .env before each apply. A value
#                                  Terraform sets is kept in its state; the model key should not be.
#                                  The agents in Runtime do not read it here: identity.tf copies it into
#                                  AgentCore Identity, and they get it from there.
#
# The database password IS in the state (RDS needs it at creation). The state bucket is private and
# encrypted (infra/bootstrap), and the password dies with the stack.

resource "random_password" "db" {
  length = 32
  # RDS refuses / @ " and spaces in a master password. : # and the others are fine, and the app
  # percent-encodes them when it builds DATABASE_URL.
  override_special = "!#$%&*()-_=+[]{}<>:?"
}

resource "aws_ssm_parameter" "db_password" {
  name  = "/${local.name}/db-password"
  type  = "SecureString"
  value = random_password.db.result
}

locals {
  openrouter_key_arn = "arn:aws:ssm:${var.region}:${local.account_id}:parameter${var.openrouter_key_parameter}"
}
