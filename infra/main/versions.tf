# The main stack. Applied at the start of a session, destroyed at its end (`.\run.ps1 deploy` /
# `.\run.ps1 aws-destroy`). What outlives it is in infra/bootstrap/, a stack of its own, applied once before this one.
#
# By hand, in this folder: copy backend.hcl.example to backend.hcl and terraform.tfvars.example to
# terraform.tfvars (both git-ignored), then `terraform init -backend-config=backend.hcl`, plan, apply.
#
# One flat folder, one file per kind of thing:
#   network.tf  the default VPC (read, not created), its two private subnets and gateway endpoints, the
#               security groups: who may talk to whom
#   nat.tf      the way out of the private subnets: a NAT instance (or a NAT Gateway)
#   queues.tf   the six SQS queues and their dead-letter queues; the rate limiter's DynamoDB table
#   lambda.tf   the four functions (reader, agent, sweeper, monitor), their SQS triggers and schedules
#   agentcore.tf  AgentCore Runtime for the agents, in the private subnets, and its role
#   gateway.tf  AgentCore Gateway for the agents' tools, its one Lambda target, and the tool function
#   identity.tf AgentCore Identity: the agents' model key (from SSM, never in the state) and their workload identity
#   image.tf    the image, built and pushed by apply when its files change
#   data.tf     RDS PostgreSQL 16
#   storage.tf  the S3 bucket for originals
#   secrets.tf  the database password, generated, in SSM Parameter Store
#   iam.tf      two roles per task: one for ECS to start it, one for the code inside it
#   ecs.tf      the cluster and the web+api service (with the ADOT sidecar)
#   alb.tf      the load balancer in front of the screen, open to one IP only
#   logs.tf     one CloudWatch log group per container
#   alarms.tf   database down, dead letters, a pool stuck, the monitor silent -> SNS -> email
#   otel-collector.yaml  the ADOT sidecar's config: metrics to CloudWatch (EMF), traces to X-Ray
#
# Versions checked on 26 Nov 2026: Terraform 1.17.2, AWS provider 6.74.0, random 3.9.1.

terraform {
  required_version = ">= 1.11"
  required_providers {
    aws    = { source = "hashicorp/aws", version = "~> 6.74" }
    random = { source = "hashicorp/random", version = "~> 3.9" }
  }
  # The bucket name has the account id in it, so it is passed at `init` (run.ps1: -backend-config).
  # use_lockfile: a lock file next to the state, so two applies at once cannot both write it.
  backend "s3" {}
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = "crossexam", Stack = "main" } # Cost Explorer can then group the bill by these
  }
}

data "aws_caller_identity" "me" {}

locals {
  account_id = data.aws_caller_identity.me.account_id
  name       = "crossexam"
}
