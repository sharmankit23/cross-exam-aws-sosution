"""Every setting in one place, typed and checked once at start.

Values come from environment variables: on AWS the ECS task definitions and Lambda configurations set them
(Terraform), and secrets arrive from SSM Parameter Store. The names are the variable names, case-insensitive:
`database_url` <- DATABASE_URL. Nothing else in app/ reads os.environ.

A wrong value fails here, at start, with the variable's name, instead of somewhere deep in a Lambda an hour later.
"""

from __future__ import annotations

from decimal import Decimal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # env_ignore_empty: `MODEL_SMALL=` (empty) means "use the default"
    model_config = SettingsConfigDict(extra="ignore", env_ignore_empty=True)

    # ---- the model ----
    llm_provider: str = "openrouter"  # openrouter | fake (the scripted model: tests, a run without a key)
    openrouter_api_key: str = ""
    openrouter_api_key_parameter: str = ""  # as db_password_parameter, for the model key
    # The agents in AgentCore Runtime get the key from AgentCore Identity instead (app/workers/identity.py):
    # the API key credential provider's name, and the workload identity to ask a token for when Runtime sends none.
    openrouter_key_provider: str = ""
    agent_workload_identity: str = ""
    # The three tiers (OpenRouter model IDs; prices from OpenRouter's model list, 1 Dec 2026, US$ per million
    # tokens in / out). The medium and large tiers are one model for now: gemini-3.8-flash (0.825 / 4.125) is
    # newer and cheaper than what they had, gemini-3.5-flash (1.50 / 9.00) and gemini-2.5-pro (1.25 / 10.00).
    # Two settings still, so the large tier (the exception analyst) can get a stronger model alone later.
    model_small: str = "google/gemini-3.5-flash-lite"
    model_medium: str = "google/gemini-3.8-flash"
    model_large: str = "google/gemini-3.8-flash"

    # ---- the database ----
    database_url: str = "postgresql+psycopg://crossexam:crossexam@localhost:5432/crossexam"
    # The database in parts. When DB_HOST is set, DATABASE_URL is built from these instead. On AWS the password
    # arrives on its own, from SSM Parameter Store: it never sits inside a longer string, and a password with
    # @ / : # needs no hand-escaping. sslmode=require: RDS for PostgreSQL 16 refuses unencrypted connections.
    db_host: str = ""
    db_port: int = 5432
    db_name: str = "crossexam"
    db_user: str = "crossexam"
    db_password: str = ""
    # Lambda cannot have secrets injected the way an ECS task can: it is given the SSM parameter's NAME and
    # reads the value itself at start (one call per cold start). Empty = the value above is used as is.
    db_password_parameter: str = ""
    db_sslmode: str = Field("", pattern="^(|disable|allow|prefer|require|verify-ca|verify-full)$")
    db_pool_size: int = Field(5, gt=0)      # connections kept open per process (app/db/session.py)
    db_max_overflow: int = Field(10, ge=0)  # and how many more it may open for a moment
    db_checkpoint_pool_size: int = Field(4, gt=0)  # the agents' checkpointer has a pool of its own

    # ---- the queue (app/workers/queue.py) ----
    # The six SQS queues' addresses, e.g. https://sqs.ap-south-1.amazonaws.com/<account>/crossexam-{pool}-{priority}
    sqs_queue_url_template: str = ""
    sqs_endpoint_url: str = ""  # empty = AWS itself; a fake SQS otherwise
    # A message taken but not deleted (its Lambda died) is handed out again after this many seconds. It must be
    # longer than any piece of work can run (task_time_limit_s), or a slow one would be given to a second Lambda.
    queue_visibility_timeout_s: int = Field(900, gt=0)
    # How long one piece of work may run (the Lambda's timeout), and how long a claim on a file, an investigation
    # or a resolution (its lease) lasts: after that, a message handed out again may take it over.
    task_time_limit_s: int = Field(600, gt=0)
    task_max_retries: int = Field(3, ge=0)  # temporary errors only (network, rate limit, database)
    # One model call may take this long; with about 6 calls a file, this keeps a file inside its lease.
    llm_timeout_s: int = Field(60, gt=0)

    # ---- where the agents run (app/workers/agentcore.py) ----
    # The AgentCore Runtime that runs investigations and resolutions. Empty: they run where their message is
    # handled (the agent Lambda, or the tests' memory queue).
    agent_runtime_arn: str = ""
    # What `python -m app.main` (the image's default command) starts: api, or agents (the AgentCore Runtime
    # server, app/workers/runtime_server.py, on port 8080).
    app_role: str = Field("api", pattern="^(api|agents)$")
    # The agents' tools behind AgentCore Gateway (app/agents/gateway.py): its MCP address. Empty: the tools run
    # in the agent's own process. The gateway admits callers by IAM; requests are signed for this service name.
    agent_tools_gateway_url: str = ""
    gateway_sigv4_service: str = "bedrock-agentcore"
    # The MCP version the agents speak to the gateway; the gateway accepts only the versions it is configured
    # for (infra/main/gateway.tf, from the same Terraform variable).
    gateway_mcp_version: str = "2025-03-26"

    # ---- the agents' harness (app/agents/middleware.py) ----
    # One shared budget of model calls per minute for everything that calls the model (app/agents/ratelimit.py):
    # more Lambdas past the provider's limit only produce "too many requests" errors.
    llm_requests_per_minute: int = Field(120, gt=0)
    ratelimit_table: str = "crossexam-ratelimit"  # the DynamoDB table that holds the bucket
    dynamodb_endpoint_url: str = ""               # empty = AWS itself; a fake DynamoDB otherwise
    # When a model call fails for good (after its retries), the same request goes to this model.
    # Empty = the medium model. A tier whose model IS the fallback gets no fallback, so it is a model of its own:
    # with the medium and large tiers on one model, the medium model would leave both without one.
    model_fallback: str = "google/gemini-3.5-flash"
    llm_retries: int = Field(2, ge=0)  # per call, transient errors only (ModelRetryMiddleware)
    # A confused agent stops after this many model calls in one run (ModelCallLimitMiddleware).
    agent_model_call_limit: int = Field(6, gt=0)
    # How much the READING models (classifier, extractor, re-read) may think before they answer (OpenRouter
    # `reasoning.effort`: low | medium | high; empty = the model's own default). Measured 1 Dec 2026: left to its
    # default, the medium model thought about 2,500 tokens per re-read of a blurred photo (paid as output, about
    # 37 times a first reading); a form is a couple of hundred tokens. "low", like the agents.
    reading_reasoning_effort: str = Field("low", pattern="^(|low|medium|high)$")

    # ---- the confidence gate ----
    # A model's own confidence is a weak signal (models tend to be sure of themselves), so it only ever makes
    # a route stricter, on top of the code checks. A paper read with less than reading_confidence_min is read
    # again by the medium model; still below, its pack goes to a person (LOW_CONFIDENCE), never approved
    # automatically. An exception finding below finding_confidence_min cannot send a pack to `wait`.
    reading_confidence_min: float = Field(0.8, ge=0, le=1)
    finding_confidence_min: float = Field(0.8, ge=0, le=1)

    # ---- the investigating agents ----
    # Investigate every `investigate` pack automatically after its batch is grouped (and from the sweeper).
    # Off: packs stay with a person, and the agents run only when asked (POST /packs/{id}/investigate).
    auto_investigate: bool = True
    # The model tier of each agent. The supervisor only decides who to ask; the specialists think.
    tier_supervisor: str = "small"
    tier_reconciler: str = "medium"
    tier_exception: str = "large"
    tier_resolver: str = "medium"  # turns a finding into actions that wait for a person
    # How hard the thinking models think (OpenRouter `reasoning.effort`: low | medium | high; empty = the
    # model's default). Reasoning tokens are paid as output: "low" keeps an investigation cheap.
    agent_reasoning_effort: str = "low"
    # Per agent run. The TOOL limit is the guard against a confused agent; the model limit leaves room for every
    # tool call (one per model turn, at worst), the answer and one retry, so it is at least tool limit + 2
    # (checked below). Found 1 Dec 2026: at 10 model / 12 tool calls a thorough run of gemini-3.8-flash, which
    # works in smaller steps than gemini-2.5-pro, stopped at the model limit with tool calls left.
    investigation_tool_call_limit: int = Field(12, gt=0)
    investigation_model_call_limit: int = Field(14, gt=0)
    # The embedding model for similar past cases (pgvector). Its vectors have embedding_dims numbers;
    # changing the model means re-embedding (the column's size is fixed by a migration).
    embedding_model: str = "openai/text-embedding-3-small"
    embedding_dims: int = 1536

    # ---- the sweeper (app/workers/jobs.py: sweep) ----
    # The database says which work is still to do; the queue only holds the messages that will do it. If the
    # two disagree (a message lost, or the API died between saving a batch and sending it), work would wait
    # forever. Every sweep_every_s a schedule runs a sweep that re-sends what has waited longer than
    # sweep_after_s while its queue is empty.
    sweep_every_s: int = Field(300, gt=0)
    sweep_after_s: int = Field(300, gt=0)

    # ---- the originals (app/ingestion/storage.py) ----
    storage_backend: str = Field("s3", pattern="^(local|s3)$")  # local: a folder (the tests)
    storage_dir: str = "data/originals"  # local
    s3_bucket: str = ""                  # s3: the bucket (Terraform makes it)
    s3_prefix: str = "originals/"        # s3: every key starts with this
    s3_endpoint_url: str = ""            # s3: empty = AWS itself; a fake S3 otherwise
    demo_data_dir: str = "demo-data"
    api_url: str = "http://localhost:8000"  # where the screen server finds the API (same ECS task)
    web_dist: str = "web/dist"

    # ---- limits ----
    max_upload_mb: int = Field(20, gt=0)
    # Clean shipments (every check passed) up to this payable amount are approved automatically by `system`,
    # through the same rules and audit as a person (app/services/auto_approve.py). 0 = off.
    auto_approve_limit: Decimal = Field(Decimal("500000.00"), ge=0)

    # ---- seeing inside ----
    # Which process wrote a line (api, web, the Lambda's name ...).
    service_name: str = "crossexam"
    log_level: str = Field("INFO", pattern="(?i)^(DEBUG|INFO|WARNING|ERROR)$")
    # json: one JSON object per line (CloudWatch Logs Insights). console: for people.
    log_format: str = Field("json", pattern="^(json|console)$")
    # Metrics. otlp: pushed to the collector (OTEL_EXPORTER_OTLP_ENDPOINT, the ADOT sidecar of the ECS task);
    # emf: printed as CloudWatch Embedded Metric Format lines, which CloudWatch Logs turns into metrics (Lambda:
    # no collector needed); console: printed; none: off; memory: kept for the tests.
    metrics_exporter: str = Field("none", pattern="^(otlp|emf|console|none|memory)$")
    metrics_namespace: str = "CrossExam"  # emf: the CloudWatch namespace
    metrics_every_s: int = Field(60, gt=0)  # how often a process pushes (CloudWatch's resolution is a minute)
    # A pool with work waiting, nothing finished in 5 minutes, and its oldest work older than this is "stuck".
    stuck_after_s: int = Field(600, gt=0)
    # Traces: otlp (to the collector) | console | none | memory (tests).
    traces_exporter: str = Field("none", pattern="^(otlp|console|none|memory)$")
    # Share of new traces kept (1.0: all). At month-end volume a lower share keeps X-Ray's bill small.
    traces_sample_ratio: float = Field(1.0, ge=0, le=1)
    # Where a trace is shown; {trace_id} is replaced, {xray_trace_id} is the same id in X-Ray's form
    # (1-<first 8 hex>-<other 24 hex>) for the CloudWatch console. Empty: no links.
    trace_url: str = ""

    def model_post_init(self, _context) -> None:
        if self.db_password_parameter and not self.db_password:
            self.db_password = read_parameter(self.db_password_parameter)
        if self.openrouter_api_key_parameter and not self.openrouter_api_key:
            self.openrouter_api_key = read_parameter(self.openrouter_api_key_parameter)
        if self.db_host:  # the parts win; everything else keeps reading database_url
            self.database_url = database_url_from_parts(self.db_host, self.db_port, self.db_name, self.db_user,
                                                        self.db_password, self.db_sslmode)
        if self.sqs_queue_url_template and not all(k in self.sqs_queue_url_template for k in ("{pool}", "{priority}")):
            raise ValueError("SQS_QUEUE_URL_TEMPLATE needs {pool} and {priority} in it")
        if self.task_time_limit_s >= self.queue_visibility_timeout_s:
            raise ValueError(
                f"TASK_TIME_LIMIT_S ({self.task_time_limit_s}) must be shorter than QUEUE_VISIBILITY_TIMEOUT_S "
                f"({self.queue_visibility_timeout_s}): work still running would be handed to a second Lambda")
        if self.investigation_model_call_limit < self.investigation_tool_call_limit + 2:
            raise ValueError(
                f"INVESTIGATION_MODEL_CALL_LIMIT ({self.investigation_model_call_limit}) must be at least "
                f"INVESTIGATION_TOOL_CALL_LIMIT + 2 ({self.investigation_tool_call_limit + 2}): an agent that uses its "
                f"tool calls must still have model calls left for its answer")
        longest_retry_wait = 10 * 2 ** max(self.task_max_retries - 1, 0)  # a retried message waits 10 s, 20 s, 40 s
        if self.sweep_after_s <= longest_retry_wait:
            raise ValueError(
                f"SWEEP_AFTER_S ({self.sweep_after_s}) must be longer than the longest retry wait "
                f"({longest_retry_wait} s): work waiting for its retry would be sent a second time")

    @property
    def fallback_model(self) -> str:
        return self.model_fallback or self.model_medium

    def model_for(self, tier: str) -> str:
        """The model ID for a tier: small, medium or large."""
        try:
            return {"small": self.model_small, "medium": self.model_medium, "large": self.model_large}[tier]
        except KeyError:
            raise ValueError(f"unknown model tier {tier!r} (small, medium or large)") from None


def read_parameter(name: str) -> str:
    """A SecureString from SSM Parameter Store, decrypted (the function's role may read only its own two)."""
    import boto3

    return boto3.client("ssm").get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]


def database_url_from_parts(host: str, port: int, name: str, user: str, password: str, sslmode: str = "") -> str:
    """A SQLAlchemy URL with the password percent-encoded (so `p@ss:w/rd` cannot break it)."""
    from sqlalchemy import URL

    url = URL.create("postgresql+psycopg", username=user, password=password or None, host=host, port=port,
                     database=name, query={"sslmode": sslmode} if sslmode else {})
    return url.render_as_string(hide_password=False)


def xray_trace_id(trace_id: str) -> str:
    """A W3C trace id (32 hex) as X-Ray writes it: 1-<first 8 hex>-<other 24 hex>."""
    return f"1-{trace_id[:8]}-{trace_id[8:]}"


settings = Settings()
