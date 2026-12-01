# allowed_cidr has no default: terraform.tfvars by hand (terraform.tfvars.example), or run.ps1 / run.sh (TF_VAR_...).
# The rest have defaults that are the decisions in STEP.md.

variable "region" {
  type    = string
  default = "ap-south-1"
}

variable "image_tag" {
  description = "Empty (the default): `apply` builds and pushes the image itself, tagged with a hash of its files (image.tf). Set: an image already in the bootstrap stack's ECR repository, and nothing is built (run.ps1 deploy sets it)."
  type        = string
  default     = ""
}

variable "image_refresh" {
  description = "Change it (e.g. to today's date) to rebuild the image with the base system's newest security updates although no app file changed: when ECR's scan reports a CVE that Debian has since fixed."
  type        = string
  default     = "2026-11-28"
}

variable "bash_path" {
  description = "The bash that runs scripts/build-image.sh during apply. Empty: Git Bash on Windows, `bash` elsewhere."
  type        = string
  default     = ""
}

variable "allowed_cidr" {
  description = "The only addresses that may open the screen. The API trusts its X-User header (there is no login yet), so this must be one IP: x.x.x.x/32."
  type        = string
  validation {
    condition     = can(cidrhost(var.allowed_cidr, 0)) && endswith(var.allowed_cidr, "/32")
    error_message = "allowed_cidr must be a single address, x.x.x.x/32."
  }
}

# ---- sizes (the smallest that work) ----
variable "db_instance_class" {
  type    = string
  default = "db.t4g.micro"
}

variable "postgres_version" {
  description = "Major version only: RDS picks the newest minor and keeps it updated."
  type        = string
  default     = "16"
}

variable "adot_image" {
  description = "The AWS Distro for OpenTelemetry collector (the sidecar)."
  type        = string
  default     = "public.ecr.aws/aws-observability/aws-otel-collector:v0.51.0"
}

variable "traces_sample_ratio" {
  description = "Share of new traces kept (TRACES_SAMPLE_RATIO). 1.0: all. X-Ray stores 100,000 traces a month free, then US$5 per million (ap-south-1, 26 Nov 2026); one trace per piece of work plus the screen's requests stays far below that."
  type        = number
  default     = 1.0
  validation {
    condition     = var.traces_sample_ratio >= 0 && var.traces_sample_ratio <= 1
    error_message = "traces_sample_ratio is between 0 and 1."
  }
}

variable "log_retention_days" {
  type    = number
  default = 7
}

variable "openrouter_key_parameter" {
  description = "The SSM parameter that holds the OpenRouter key. run.ps1 puts it there from .env before each apply, so the key never enters Terraform's state."
  type        = string
  default     = "/crossexam/openrouter-api-key"
}

variable "openrouter_key_version" {
  description = "Raise by one after changing the OpenRouter key during a session, so the agents' copy in AgentCore Identity is replaced (identity.tf: Terraform never sees the key, so it cannot notice the change)."
  type        = number
  default     = 1
}

variable "llm_provider" {
  description = "openrouter for real reading; fake for a run with the scripted model (no key needed, no cost)."
  type        = string
  default     = "openrouter"
  validation {
    condition     = contains(["openrouter", "fake"], var.llm_provider)
    error_message = "llm_provider is openrouter or fake."
  }
}

# ---- the work: SQS, Lambda (STEP.md, decisions 13, 17) ----
variable "task_time_limit_s" {
  description = "How long one piece of work may run: each worker Lambda's timeout, and the lease on a file, an investigation or a resolution (TASK_TIME_LIMIT_S)."
  type        = number
  default     = 600
}

variable "queue_visibility_timeout_s" {
  description = "A message taken but not deleted comes back after this long (QUEUE_VISIBILITY_TIMEOUT_S). Must be longer than task_time_limit_s."
  type        = number
  default     = 900
  validation {
    condition     = var.queue_visibility_timeout_s <= 43200
    error_message = "SQS allows at most 12 hours (43200 s)."
  }
}

variable "task_max_retries" {
  description = "Tries after the first for a temporary error (TASK_MAX_RETRIES). A message goes to its dead-letter queue after task_max_retries + 2 receives: on the last try the job records the failure itself, so only a message that keeps crashing gets there."
  type        = number
  default     = 3
}

variable "sweep_every_s" {
  description = "How often the sweeper runs (SWEEP_EVERY_S), in whole minutes."
  type        = number
  default     = 300
}

variable "max_concurrency" {
  description = "Most copies of a worker Lambda one queue may keep busy at once (the SQS trigger's maximum concurrency; 2 is the least AWS allows). Urgent gets more than bulk: a bigger share, not strict priority."
  type        = map(number)
  default = {
    reader-urgent = 4, reader-normal = 2, reader-bulk = 2,
    agent-urgent  = 2, agent-normal = 2, agent-bulk = 2,
  }
  validation {
    condition     = alltrue([for v in values(var.max_concurrency) : v >= 2 && v <= 1000])
    error_message = "Each value is between 2 and 1000 (AWS's limits for an SQS trigger)."
  }
}

variable "reader_memory_mb" {
  description = "The reader Lambda's memory (Lambda gives CPU in proportion): rendering scanned pages is the heaviest work."
  type        = number
  default     = 2048
}

variable "agent_memory_mb" {
  description = "The agent Lambda's memory: grouping and matching, and handing the agents' jobs to AgentCore Runtime."
  type        = number
  default     = 1024
}

# ---- the way out for what runs in the private subnets (STEP.md, decision 2) ----
variable "nat_type" {
  description = "instance: a small EC2 instance does the NAT (a few US$ a month); gateway: AWS's managed NAT Gateway (more per hour, nothing to look after)."
  type        = string
  default     = "instance"
  validation {
    condition     = contains(["instance", "gateway"], var.nat_type)
    error_message = "nat_type is instance or gateway."
  }
}

variable "nat_instance_type" {
  type    = string
  default = "t4g.nano"
}

variable "private_subnet_cidrs" {
  description = "Two private subnets inside the default VPC (172.31.0.0/16; its own subnets use 172.31.0.0/20, 16.0/20 and 32.0/20)."
  type        = list(string)
  default     = ["172.31.128.0/20", "172.31.144.0/20"]
}

variable "metrics_namespace" {
  description = "The CloudWatch namespace of the app's own metrics (METRICS_NAMESPACE; the ADOT config uses CrossExam too)."
  type        = string
  default     = "CrossExam"
}

# ---- the agents in AgentCore Runtime (agentcore.tf) ----
variable "agent_idle_timeout_s" {
  description = "How long a job's microVM stays after its job ended (Runtime's idle timeout). Short: an idle session still costs its memory."
  type        = number
  default     = 300
}

variable "agent_max_lifetime_s" {
  description = "The longest a job's microVM may live (Runtime's maximum lifetime; AgentCore allows up to 8 hours). An investigation takes minutes; one that runs this long is stuck."
  type        = number
  default     = 3600
}

# ---- the tool gateway (gateway.tf) ----
variable "gateway_mcp_version" {
  description = "The MCP protocol version the gateway accepts and the agents speak (GATEWAY_MCP_VERSION). A gateway left to its default accepted only 2025-03-26."
  type        = string
  default     = "2025-03-26"
}

# ---- the dashboard (dashboard.tf) ----
variable "lambda_concurrency_quota" {
  description = "The account's Lambda concurrency quota (Service Quotas, \"Concurrent executions\"; 10 on this account on 30 Nov 2026). Only drawn as a line on the dashboard; raise it here when AWS raises the quota."
  type        = number
  default     = 10
}
