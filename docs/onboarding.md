# CrossExam — Engineering Onboarding Guide

> **Audience:** Software engineers and QA engineers joining the CrossExam team. Assumes 5+ years of professional experience with Python, cloud services (AWS), and distributed systems.  
> **What this covers:** what the system does, how to run and test it locally, how the code is organised, how to make and deploy changes, and how to operate it in production.

---

## Table of Contents

1. [What CrossExam Does](#1-what-crossexam-does)
2. [The One Rule You Must Internalise](#2-the-one-rule-you-must-internalise)
3. [Before You Start — Tooling Setup](#3-before-you-start--tooling-setup)
4. [Running the System Locally](#4-running-the-system-locally)
5. [Running the Tests](#5-running-the-tests)
6. [Codebase Tour](#6-codebase-tour)
7. [The Processing Pipeline — Step by Step](#7-the-processing-pipeline--step-by-step)
8. [The Agent Layer — How AI Fits In](#8-the-agent-layer--how-ai-fits-in)
9. [The Database — What Every Table Is For](#9-the-database--what-every-table-is-for)
10. [Configuration — How Settings Work](#10-configuration--how-settings-work)
11. [Making a Change](#11-making-a-change)
12. [Deploying to AWS](#12-deploying-to-aws)
13. [Operating in Production](#13-operating-in-production)
14. [Common Debugging Scenarios](#14-common-debugging-scenarios)
15. [What You Should Not Change Without Discussion](#15-what-you-should-not-change-without-discussion)

---

## 1. What CrossExam Does

A wholesale distributor buys goods against purchase orders. When a lorry arrives, the supplier submits a pile of paperwork — invoices, packing lists, lorry receipts, e-way bills, quality certificates — in every format: scanned PDFs, photos, Excel sheets, and government JSON files.

CrossExam reads all those files, groups the ones that belong to one shipment, checks them against each other and against what was ordered and received, and routes each shipment to one of four outcomes:

| Route | Meaning |
|---|---|
| `auto_approve` | Everything checks out; system approves within the monetary limit |
| `wait` | A document hasn't arrived yet (no invoice, no GRN) |
| `investigate` | Something is wrong; agents investigate and propose a fix |
| `human_review` | A model was uncertain, or a suspicious line was found; a person must decide |

The AP team and finance manager interact via the web screen. They see only the shipments that need attention.

---

## 2. The One Rule You Must Internalise

> **AI reads documents and investigates problems. Code makes every money decision.**

This is the system's architectural spine. If you find code where a model is computing a rupee amount, routing a shipment to `auto_approve`, or deciding what to export — that is a bug.

The formal enforcement points are:

- `app/rules/match_engine.py` — all money (`payable`, `debit_note`) and routing is here, in `Decimal` arithmetic.
- `app/rules/routes.py` — `stricter(a, b)` applies after every investigation; an agent can never make a route less strict than the match engine's.
- `app/services/decisions.py` — `decide()` applies role limits and records every decision. No agent tool calls this directly.
- `app/services/export.py` — the ERP export is a person's API action, not an agent tool.

---

## 3. Before You Start — Tooling Setup

### Required

| Tool | Purpose |
|---|---|
| Docker Desktop | Everything runs in containers; tests use fake AWS services in Docker |
| Python 3.12 | The application language (use a virtualenv for IDE support) |
| Node.js 20+ | To build or develop the React frontend locally |
| Git | Version control |

### Optional (for AWS deployments)

| Tool | Purpose |
|---|---|
| `aws-vault` | Signs AWS CLI calls without long-lived credentials in env vars |
| Terraform ≥ 1.11 | Infrastructure as code; runs inside Docker via `run.ps1` |

### First-time setup

```powershell
# Windows
.\run.ps1 setup          # creates .env from .env.example

# macOS / Linux
./run.sh setup
```

Open `.env` and fill in:
- `AWS_PROFILE` — your SSO profile name (for deployments; not needed for tests)
- `ALERT_EMAIL` — where CloudWatch alarms go
- `LLM_PROVIDER` — `fake` for local runs without an API key

---

## 4. Running the System Locally

### Local development stack (`docker-compose.yml`)

```
docker compose up
```

This starts:
- PostgreSQL 16
- Fake SQS (Elasticmq), Fake S3 (MinIO), Fake DynamoDB (LocalStack)
- The API process (`http://localhost:8000`)
- The UI dev server (`http://localhost:5173`)

The API migrates the database and seeds master data on startup.

### Uploading demo data

```powershell
# Load the 51 fictional demo files
.\run.ps1 demo            # or: python -m app.db.seed --demo
```

After uploading, the system will process the files using the **fake model** (scripted, deterministic responses), group them into shipment packs, and run the match engine. You can watch progress at `http://localhost:8000/ops`.

### Running without the full stack

For quick code experiments, the in-memory queue and local file storage work without Docker:

```python
# .env overrides:
STORAGE_BACKEND=local
SQS_QUEUE_URL_TEMPLATE=         # empty = in-process queue
LLM_PROVIDER=fake
DATABASE_URL=postgresql+psycopg://crossexam:crossexam@localhost:5432/crossexam
```

---

## 5. Running the Tests

```powershell
.\run.ps1 test                   # full suite in Docker
.\run.ps1 test tests/test_api.py # one file
.\run.ps1 test -k "test_match"   # by name pattern
```

The test suite runs entirely in Docker with:
- **Fake model** (`app/fake_llm.py`) — scripted responses, no API key, deterministic
- **Fake S3** (MinIO), **Fake SQS** (Elasticmq), **Fake DynamoDB** (LocalStack)
- Real PostgreSQL (Docker container)
- Real Alembic migrations (run once at session start)

There is no mocking at the function level. The tests run the full pipeline end-to-end with the scripted model, then assert on what ended up in the database and what the API returned.

### Test structure

```
tests/
  conftest.py           session-scoped fixtures: DB, queues, storage, fake model
  test_api.py           HTTP endpoint tests (upload → process → decide → export)
  test_pipeline.py      read_and_check, ingest_bytes, regroup, match, grouping
  test_agents.py        classify, extract, investigate, resolve — with fake model
  test_rules.py         match_engine, routes, dedupe, normalise — pure unit tests
  test_workers.py       jobs (read_file, group_batch, investigate_pack, sweep)
```

### Writing a new test

The key fixtures are:

```python
def test_something(db_session, api_client, demo_files):
    # db_session: SQLAlchemy session connected to the test DB
    # api_client: TestClient for the FastAPI app
    # demo_files: path to demo-data/
    ...
```

Look at `tests/conftest.py` to see how they're built. The fake model returns pre-scripted answers from `app/fake_llm.py` — if you add a new document type, add its scripted response there.

---

## 6. Codebase Tour

```
app/
├── config.py           All settings in one place (Pydantic BaseSettings, env vars)
├── main.py             Entry point: api (port 8000) or agents (port 8080, AgentCore)
├── schemas.py          Typed Pydantic forms for each document type (Invoice, EwayBill, etc.)
├── llm.py              LangChain model setup: chat_model_named(), TRANSIENT_LLM_ERRORS
├── fake_llm.py         The scripted fake model used by tests
│
├── ingestion/
│   ├── readers.py      Read files: PDF, Excel, photos, gov JSON → pages + forms
│   ├── pii.py          PII masking (phone, email, account numbers)
│   └── storage.py      S3 / local file storage abstraction
│
├── agents/
│   ├── agents.py       classify() and extract(): the reading agents
│   ├── investigators.py investigate(): supervisor → reconciler → exception agent
│   ├── resolver.py     resolve(): the HITL resolver agent
│   ├── tools.py        The 11 agent tools (read-only + 2 gated write tools)
│   ├── middleware.py   The 7-layer middleware stack (rate limit, ledger, fallback, ...)
│   ├── gateway.py      AgentCore Gateway MCP client (wraps tools with pack_id/res_id)
│   ├── checkpoint.py   LangGraph PostgresSaver for HITL state
│   ├── ratelimit.py    DynamoDB token-bucket rate limiter
│   └── ledger.py       Cost ledger (context vars for batch_item_id, pack_id)
│
├── rules/
│   ├── match_engine.py The match engine: 22 issue codes, money, routing — all in code
│   ├── routes.py       stricter() and after_investigation() — route enforcement
│   ├── normalize.py    Canonical spellings: PO numbers, GSTINs, vehicle numbers
│   ├── validation.py   Per-document and cross-document checks
│   ├── dedupe.py       Duplicate invoice detection
│   └── authority.py    Role → approval limit mapping
│
├── services/
│   ├── pipeline.py     The database layer: read_item, finish_batch, regroup, investigations
│   ├── grouping.py     Group documents into shipment packs by PO number
│   ├── decisions.py    decide(): apply role limits, write decision + audit row
│   ├── auto_approve.py system approval of clean packs within the limit
│   ├── resolutions.py  run_resolution(), answer(), find_stale()
│   ├── export.py       ERP export: exactly-once CSV
│   ├── audit.py        audit.record(): every material action, refusals included
│   ├── numbers.py      Numbers view data: spend, decisions, reading quality
│   └── cases.py        similar_cases lookup via pgvector
│
├── workers/
│   ├── jobs.py         What each job does: read_file, group_batch, investigate_pack, ...
│   ├── runner.py       handle(body, receive_count): runs one SQS message
│   ├── queue.py        SQS / in-process queue abstraction
│   ├── lambdas.py      Lambda handler: sqs_handler() + tool_handler()
│   ├── agentcore.py    start() → AgentCore Runtime start_session()
│   ├── runtime_server.py POST /invocations + GET /ping for AgentCore Runtime
│   └── identity.py     Model key retrieval from AgentCore Identity
│
├── api/main.py         FastAPI: all 25 endpoints
├── ui/server.py        Serves the React frontend
│
├── db/
│   ├── models.py       SQLAlchemy ORM: all tables
│   ├── session.py      Connection pool setup (init_db, session context manager)
│   ├── seed.py         master() — loads master data; seed() — users + demo data
│   └── migrations/     Alembic: 11 migrations, numbered 0001–0011
│
└── observability/
    ├── logging.py      JSON-line logger with structured bind()
    ├── metrics.py      OTEL counters/histograms; EMF for Lambdas
    ├── tracing.py      X-Ray/OTEL span helpers; task-level trace separation
    └── system.py       /ops snapshot: pool status, queue depths
```

### Where to look for a given concern

| I want to know... | Look here |
|---|---|
| Which document types are supported | `app/schemas.py` |
| How an invoice form is extracted | `app/agents/agents.py: extract()` |
| Why a pack has issue code X | `app/rules/match_engine.py` (every code is documented) |
| What `payable` means | `app/rules/match_engine.py` (line-by-line comment) |
| How the supervisor decides which agents to call | `app/agents/investigators.py: SUPERVISOR` prompt |
| How a person's approval reaches the agent | `app/services/resolutions.py: answer()` → `app/agents/resolver.py: resume()` |
| How a file is never read twice | `app/db/models.py: File.sha256` (UNIQUE) + `app/services/pipeline.py: ingest_bytes()` |
| How an invoice is never exported twice | `app/db/models.py: ExportRecord (supplier_gstin, invoice_key)` UNIQUE |
| How the sweeper works | `app/workers/jobs.py: sweep()` |
| What a pack's fingerprint means | `app/services/pipeline.py: fingerprint()` |
| How concurrent Lambdas don't double-read a file | `app/services/pipeline.py: claim_item()` |

---

## 7. The Processing Pipeline — Step by Step

Understanding this flow is essential. Everything else plugs into it.

### Step 1: Upload (`POST /batches`)

```python
# app/api/main.py: new_batch()
batch = create_batch(s, name, priority, x_user, uploads)  # stores files + creates DB rows
enqueue_batch(batch)                                        # sends read_file per file to SQS
# returns 202 immediately
```

The API does no reading. It stores bytes in S3, creates DB rows, and sends SQS messages.

### Step 2: Reader Lambda reads one file

```python
# app/workers/runner.py: handle(body, receive_count)
# → app/workers/jobs.py: read_file(item_id)
# → app/services/pipeline.py: read_item(s, item_id)

claim_item(s, item_id)       # one Lambda gets the file; lease = task_time_limit_s
data = storage.get(sha, name)
f, usage, known = ingest_bytes(s, item_id, data)  # read + save
# If this was the last file: claim_finish() returns True → send group_batch
```

Inside `ingest_bytes` → `read_and_check`:
1. `read(path)` — PDF/Excel/JSON/photo → pages or forms
2. `split_suspicious(text)` — remove injection lines
3. `mask_pii(text)` — mask phone/email/account
4. `classify(pages)` — AI: which pages are which document
5. `repair_segments(...)` — code corrects the model's output
6. `extract(doc_type, pages)` — AI: fill the typed form
7. Check failed or low confidence? → `extract(..., tier="medium", problems=...)` — re-read
8. `normalize.form(fields)` — canonical spellings
9. `validation.check()` — per-document rules
10. Save `File + Documents + Extractions` in one transaction

### Step 3: Agent Lambda groups and matches the batch

```python
# app/workers/jobs.py: group_batch(batch_id)
finish_batch(s, batch_id)    # calls regroup() under pg_advisory lock
auto_approve.run(s)          # system approves clean packs within limit
request_investigations(s)    # queues investigate_pack for every 'investigate' pack
```

Inside `regroup()`:
- Rebuilds ALL open packs from scratch (papers can arrive in multiple batches)
- Calls `group()` to assign documents to packs by PO number
- Calls `match(pack, master)` on each pack → issues + money + route
- Preserves pack IDs where documents didn't change (someone may be looking)

### Step 4: Investigation (AgentCore Runtime)

```python
# app/workers/jobs.py: investigate_pack(inv_id)
run_investigation(s, inv_id)
# → agentcore.start() → Runtime /invocations
# → app/agents/investigators.py: investigate(pack_id)

# After investigation completes:
route, why = after_investigation(match_route, proposed, confidence, minimum)
# code makes the final routing decision
```

The investigation result is stored in `investigations.finding`. The route is updated on the pack only if its fingerprint hasn't changed (the pack didn't get a new document while the agent was running).

### Step 5: Resolution + Human Approval

```python
# app/workers/jobs.py: resolve_pack(res_id)
# → app/agents/resolver.py: start() or resume()
# → HumanInTheLoopMiddleware intercepts → LangGraph checkpoint saved
# → session ends

# Person approves on screen:
# POST /resolutions/{id}/answer
# → app/services/resolutions.py: answer(s, res_id, user, answers)
# → app/services/decisions.py: decide() [role limits, row lock]
# → SQS send → new Runtime session resumes from checkpoint
```

### Step 6: ERP Export

```python
# POST /exports (finance manager only)
# → app/services/export.py: export(s, user)
# UNIQUE (supplier_gstin, invoice_key) prevents double-export
```

---

## 8. The Agent Layer — How AI Fits In

### The middleware stack

Every model call passes through these layers (defined in `app/agents/middleware.py`):

```
ModelCallLimitMiddleware      ← outermost: a confused agent stops here
ToolCallLimitMiddleware       ← (investigating agents only)
ToolSpanMiddleware            ← one trace span per tool call
ToolResultGuardMiddleware     ← removes injection lines from tool results
ModelFallbackMiddleware       ← permanent failure → fallback model
ModelRetryMiddleware          ← transient: retry with 1s/2s/4s backoff
RateLimitMiddleware           ← one token from DynamoDB per attempt
CostLedgerMiddleware          ← writes one llm_calls row per attempt
  └─► OpenRouter (Gemini)
```

The design ensures: every attempt, including retries and fallback calls, waits for a rate-limit token and is recorded in the cost ledger.

### The reading agents (`app/agents/agents.py`)

`ask(form, instruction, content, tier)` is the core function. It:
1. Checks the LLM cache: same question already answered? Return the cached answer (zero cost).
2. Builds a LangChain agent with the middleware stack.
3. Invokes it; collects `usage_metadata` from each message.
4. Saves the answer to the LLM cache.

`classify(pages)` and `extract(doc_type, pages)` wrap `ask()` for the two reading tasks.

### The investigating agents (`app/agents/investigators.py`)

```python
investigate(pack_id)
  supervisor.invoke(...)
    ├── calls pack_overview tool
    ├── calls ask_reconciler (sub-agent as tool)
    │   └── reconciler.invoke(...) → ReconcilerReport
    └── calls ask_exception_agent (sub-agent as tool)
        └── exception.invoke(...) → Finding
  returns: Verdict
```

Sub-agents are defined as `StructuredTool.from_function(ask_reconciler)` — the supervisor sees them as opaque tools. This keeps the supervisor's context window short.

After the investigation, `_check()` validates all paper IDs the agents cited. Any that don't belong to this pack are removed and noted.

### The resolver agent (`app/agents/resolver.py`)

The resolver has two **gated write tools**:

- `propose_fix(action, note)` — when approved, calls `decisions.decide()` (the same function a person-click calls).
- `draft_supplier_email(subject, body)` — when approved, inserts into `email_outbox` with an idempotency key.

Both tools are intercepted by `HumanInTheLoopMiddleware` before they execute. The agent state is saved to PostgreSQL. The session ends. When a person approves, `Command(resume=answer)` continues the agent from that exact point.

### The model key flow

In production (AgentCore Runtime): the Runtime server calls `identity.model_key()`, which exchanges the Runtime's `WorkloadAccessToken` for the OpenRouter key from AgentCore Identity's vault. The key never appears in any environment variable.

In development (local or tests): the key comes from `OPENROUTER_API_KEY` env var, or uses the fake model.

---

## 9. The Database — What Every Table Is For

### Reading this section

The database is the system's source of truth. SQS only carries short-lived messages. Every job is designed so that if you run it twice, the second run is a no-op.

### Key tables by concern

**What arrived**
- `files` — one row per unique file (SHA-256 fingerprint; `UNIQUE`). Never deleted.
- `documents` — one row per paper inside a file. Linked to a pack once grouped.
- `extractions` — full history of every reading of every paper (first read, re-read, future prompt versions).

**Shipment state**
- `packs` — one row per active shipment. `route` is the final outcome; `match_route` is what the match engine said; `fingerprint` is a hash of its current documents + amounts.
- `investigations` — one per pack per fingerprint. `UNIQUE (pack_id, fingerprint)` means you can't start two investigations of the same pack state.
- `resolutions` — the resolver's work. `thread_id` is the LangGraph checkpoint key.

**Human workflow**
- `decisions` — append-only; each approval or rejection. `amount` is what was approved at that moment.
- `email_outbox` — approved supplier emails. `idempotency_key` prevents duplicates.
- `exports` / `export_records` — the ERP export. `UNIQUE (supplier_gstin, invoice_key)`.

**Cost and cache**
- `llm_cache` — keyed by SHA-256 of (model, instruction, form, content). The same question is answered once, ever.
- `llm_calls` — every real API call: model, tokens, cost, waited_ms. Never has foreign keys (outlives packs/files).

**Operations**
- `batches` / `batch_items` — tracks each upload and each file's status and lease.
- `audit_events` — append-only by database trigger. `actor`, `action`, `outcome` (`done` or `refused`), `reason`. Every refusal is recorded.

### Understanding `batch_items.status`

```
queued → reading (claimed, lease active)
       → read (file successfully read, new content)
       → known (SHA-256 already in files table, skipped)
       → failed (all retries exhausted)
```

The `claimed_at` column is the lease. `claim_item()` does an `UPDATE … WHERE status='queued' OR (status='reading' AND claimed_at < now() - lease)`. Two Lambdas calling this at the same moment: only one gets `RETURNING id`.

### The `fingerprint` column on `packs`

```python
fingerprint = sha256(sorted_doc_ids + issue_codes + route + billed + payable)
```

It captures "the pack as it is now". An investigation is against a specific fingerprint. If a new paper arrives while an investigation is running, the fingerprint changes, the old investigation becomes `stale`, and a new one is queued automatically.

---

## 10. Configuration — How Settings Work

All settings are in `app/config.py` as a Pydantic `BaseSettings` class. They come from environment variables. Some key behaviours:

```python
# If DB_HOST is set, DATABASE_URL is built from parts (safe with @ or : in passwords):
db_host: str = ""   # triggers URL construction from db_host, db_port, db_user, db_password

# Secrets from SSM (Lambda cold-start reads them once):
db_password_parameter: str = ""   # SSM parameter name; empty = use db_password directly
openrouter_api_key_parameter: str = ""

# LLM_PROVIDER=fake → use the scripted fake model (tests, no key needed)
llm_provider: str = "openrouter"

# AUTO_INVESTIGATE=False → packs stay at 'investigate' until someone clicks Investigate
auto_investigate: bool = True
```

Startup validation is strict. Wrong values fail immediately with the variable name, not buried in a Lambda error three hours later. Several timing constraints are checked here (see `model_post_init`).

**Avoid putting secrets in environment variables.** The database password and model key go into SSM Parameter Store; components read them from SSM at cold start.

---

## 11. Making a Change

### Adding a new document type

1. Add a Pydantic form class to `app/schemas.py` and add it to `FORMS`.
2. Add extraction prompts or update `EXTRACT` in `app/agents/agents.py` if the doc type needs special extraction guidance.
3. Add validation rules in `app/rules/validation.py`.
4. Add normalisation rules in `app/rules/normalize.py` if any fields need canonical spellings.
5. Add match-engine checks in `app/rules/match_engine.py` if the new doc type contributes to pay/reject decisions.
6. Add a scripted response in `app/fake_llm.py` for the test suite.
7. Write a test in `tests/test_pipeline.py` with a sample file.

### Adding a new match-engine issue code

1. Add the code constant and its description comment in `app/rules/match_engine.py`.
2. Decide: `BLOCK` or `INFO` severity? `INFO_CODES`? `HUMAN_CODES`? `WAIT_CODES`?
3. Add the check logic inside `match()`.
4. Add a test case in `tests/test_rules.py`.

### Adding a new agent tool

1. Define the function in `app/agents/tools.py` within the `tools_for(pack_id)` builder. Keep it read-only.
2. If it needs to be a gated write, add it to `GATED` in `app/agents/resolver.py` and implement the check in `app/workers/lambdas.py: tool_handler()`.
3. Add it to the appropriate agent's tool list in `app/agents/investigators.py` or `app/agents/resolver.py`.
4. Register it in `infra/main/tools.json` and `infra/main/gateway.tf` for the AgentCore Gateway.
5. Test it in `tests/test_agents.py`.

### Adding a new API endpoint

1. Add the endpoint in `app/api/main.py`.
2. Add a Pydantic response model (keep money as `Decimal`, never float).
3. Add a test in `tests/test_api.py`.
4. If it's a new write operation with role restrictions, add it to `app/services/audit.py` and call `audit.record()`.

### Schema changes (database)

1. Write an Alembic migration: `alembic revision --autogenerate -m "describe the change"`.
2. Number it sequentially: `0012_...`.
3. Test that `init_db()` runs it cleanly on a fresh database.
4. Never alter or delete existing migration files.
5. For irreversible changes (append-only triggers, enum constraints), add a comment explaining why the down migration is not provided.

---

## 12. Deploying to AWS

### Prerequisites

- Bootstrap stack applied once (`infra/bootstrap/`).
- `.env` has `AWS_PROFILE`, `ALERT_EMAIL`, and `LLM_PROVIDER=openrouter`.
- Docker Desktop running.

### Deploying

```powershell
.\run.ps1 aws-login       # SSO sign-in (or: aws-vault exec <profile> --)
.\run.ps1 deploy          # builds ARM64 image, puts key in SSM, terraform apply
```

The deploy script does:
1. Reads `OPENROUTER_API_KEY` from `.env`, puts it in SSM.
2. Runs `terraform apply` on `infra/main/`.
3. Terraform builds the Docker image if any application file changed (the image tag is a hash of those files).
4. Pushes to ECR, updates ECS and Lambda with the new image.

The database migration runs automatically when ECS starts (the API's lifespan calls `init_db()`).

### Infrastructure layout

```
infra/bootstrap/   (run once, local state)
  ├── S3 state bucket
  ├── ECR repository
  ├── AWS Budget alarm
  └── SNS topic (email alerts)

infra/main/        (per session, state in bootstrap bucket)
  ├── alb.tf         Load balancer
  ├── ecs.tf         ECS cluster + service
  ├── lambda.tf      Reader, agent, sweeper, monitor Lambdas
  ├── agentcore.tf   AgentCore Runtime
  ├── gateway.tf     AgentCore Gateway
  ├── identity.tf    AgentCore Identity (model key)
  ├── queues.tf      SQS queues + DLQs + DynamoDB rate limiter
  ├── data.tf        RDS PostgreSQL
  ├── network.tf     VPC + subnets
  ├── nat.tf         NAT instance or gateway
  ├── secrets.tf     SSM parameters
  ├── iam.tf         Roles + policies
  ├── logs.tf        CloudWatch log groups
  ├── alarms.tf      4 CloudWatch alarms → SNS
  └── dashboard.tf   CloudWatch dashboard
```

### Destroying the stack

```powershell
.\run.ps1 aws-destroy    # terraform destroy on infra/main
```

**Warning:** this deletes the database and all uploaded files. It can take 20–60 minutes due to VPC network interface release. If the session expires mid-destroy, see `README.md → Deploying by hand` for recovery steps.

The bootstrap stack (ECR, state bucket, budget) is left intact.

---

## 13. Operating in Production

### The operations endpoint

```
GET /ops
```

Returns per pool (reader / agent):
- `waiting`: messages in SQS right now
- `finished_5min`: items completed in the last 5 minutes
- `oldest_waiting_s`: age of the oldest queued item in seconds
- `verdict`: `idle` / `busy` / `stuck`

Also shows how many packs are waiting for a person.

A `stuck` verdict means work has been waiting for more than 10 minutes with nothing finishing. The CloudWatch alarm will also fire an email for this.

### Monitoring

The CloudWatch dashboard (URL in `terraform output dashboard`) shows:
- Queue depths by pool and priority
- Task duration by type and outcome
- LLM cost per model and agent
- Low-confidence paper rate
- Error rate

### Common operational tasks

**Check if a file was processed**

```sql
SELECT i.name, i.status, i.error, i.attempts
FROM batch_items i
JOIN batches b ON b.id = i.batch_id
WHERE b.id = :batch_id
ORDER BY i.id;
```

**Find stuck investigations**

```sql
SELECT id, pack_id, status, attempts, claimed_at,
       now() - claimed_at AS held_for
FROM investigations
WHERE status = 'running'
  AND claimed_at < now() - interval '15 minutes';
```

**Re-queue a failed investigation**

```sql
UPDATE investigations
SET status = 'queued', error = '', attempts = 0,
    claimed_at = NULL, finished_at = NULL
WHERE id = :inv_id;
-- Then: POST /packs/{pack_id}/investigate via API
```

**Check model cost today**

```sql
SELECT agent, model,
       COUNT(*) AS calls,
       SUM(CASE WHEN NOT ok THEN 1 ELSE 0 END) AS failed,
       ROUND(SUM(cost)::numeric, 4) AS cost_usd,
       ROUND(SUM(waited_ms) / 1000.0, 1) AS waited_s
FROM llm_calls
WHERE at > now() - interval '24 hours'
GROUP BY agent, model
ORDER BY cost_usd DESC;
```

**Find what a person approved / rejected**

```sql
SELECT a.at, a.actor, a.action, a.outcome, a.reason, a.details
FROM audit_events a
WHERE a.actor = 'ravi.kumar'
ORDER BY a.id DESC
LIMIT 50;
```

---

## 14. Common Debugging Scenarios

### "A file is stuck in `reading` status"

The Lambda that claimed it died and the lease expired, but the message was also lost (not redelivered). The sweeper will re-send it in up to `SWEEP_AFTER_S` seconds. If you need it now:

```sql
UPDATE batch_items SET status = 'queued', claimed_at = NULL
WHERE id = :item_id AND status = 'reading';
-- The sweeper (or the next Lambda poll) will pick it up
```

### "An investigation is running but nothing is happening"

The AgentCore Runtime session might have timed out or the microVM exited. The lease will expire and the sweeper will re-send it. Check:

1. `GET /ops` — is the agent pool stuck?
2. CloudWatch logs: `/aws/bedrock-agentcore/runtimes/crossexam_agents`
3. `investigations.error` — did it record an error?

### "A pack's route didn't change after investigation"

Possible causes:
1. The pack's fingerprint changed between the investigation being queued and completing (new document arrived). The investigation becomes `stale`. Check `investigations.status`.
2. The proposed route was not stricter than the existing route. `after_investigation()` takes the stricter of the two.
3. The exception agent's confidence was below `FINDING_CONFIDENCE_MIN` on a `wait` proposal → auto-escalated to `human_review`.

### "The model is returning wrong values"

1. Check `documents.extractions` — was there a re-read? Which reading was kept?
2. Check `llm_cache` — is an old cached answer being returned? (`key` column is a SHA-256 of model + instruction + content; a prompt change invalidates it automatically.)
3. Check `documents.confidence` — was it below threshold?
4. Check `documents.problems` — which checks failed on the final reading?

### "The rate limiter is slowing everything down"

This is expected at month-end. The DynamoDB token bucket enforces `LLM_REQUESTS_PER_MINUTE` across all concurrent Lambdas and Runtime sessions. If you consistently hit it:
1. Raise `LLM_REQUESTS_PER_MINUTE` and check the provider's actual limit.
2. Check if one type of file is triggering many re-reads (high `llm_calls.waited_ms` for `extractor (re-read)`).

### "A test is failing with a model error"

The fake model in `app/fake_llm.py` returns scripted responses. If you added a new document type or changed a prompt form, the fake model's responses may no longer validate against the new Pydantic schema. Update `fake_llm.py`.

### "Export is refusing an invoice"

The `UNIQUE (supplier_gstin, invoice_key)` constraint on `export_records` means the same invoice can only be exported once. If a finance manager needs to re-export:
- Check whether the invoice was already exported: `SELECT * FROM export_records WHERE invoice_key = :key`.
- If it was an error (wrong amount approved), the original decision would need to be voided — this is a business process decision, not a code fix.

---

## 15. What You Should Not Change Without Discussion

These parts of the system have architectural implications. Changes here are fine, but should involve the whole team first.

| Component | Why to discuss first |
|---|---|
| `app/rules/match_engine.py` | Any change affects how much is paid. Full regression test with all 10 demo shipments. |
| `app/rules/routes.py: after_investigation()` | Changing strictness rules can let agents approve money. |
| `app/services/decisions.py: decide()` | The role-limit and row-lock logic is the financial control. |
| `app/services/export.py` | The uniqueness guarantee prevents double-payment. |
| `app/db/models.py: AuditEvent` | The trigger makes it append-only. Understand why before touching. |
| `app/agents/resolver.py: gated_tools()` | These tools execute with money implications. The gating must remain. |
| `app/db/migrations/` | Never edit a migration that has been applied to production. Add a new one. |
| `infra/bootstrap/` | This stack outlives sessions. Destroying it destroys the ECR repo and state bucket. |
| `app/ingestion/pii.py` | PII masking has compliance implications. |
| `app/ingestion/readers.py: split_suspicious()` | The prompt injection defence. Relaxing it is a security decision. |

---

## Quick Reference

### Commands

```powershell
.\run.ps1 setup          # first-time .env setup
.\run.ps1 test           # full test suite in Docker
.\run.ps1 test -k name   # one test by name
.\run.ps1 aws-login      # SSO sign-in
.\run.ps1 deploy         # build + push + terraform apply
.\run.ps1 aws-destroy    # terraform destroy (session end)
.\run.ps1 tf plan        # terraform plan
.\run.ps1 aws <args>     # any AWS CLI command
```

### Key API endpoints

| Endpoint | Purpose |
|---|---|
| `POST /batches` | Upload files (202, then async) |
| `GET /batches/{id}` | File-by-file reading progress |
| `GET /packs` | All shipments (filter: `?route=investigate`) |
| `GET /packs/{id}` | Full shipment detail: issues, money, documents, decisions |
| `POST /packs/{id}/decision` | Approve or reject (`X-User: name` header) |
| `POST /packs/{id}/investigate` | Trigger investigation now |
| `POST /resolutions/{id}/answer` | Approve/edit/reject agent's proposal |
| `POST /exports` | ERP export (finance manager) |
| `GET /ops` | Is it stuck or busy? |
| `GET /audit` | Full audit log (`?outcome=refused` for rejections) |
| `GET /stats` | Counts, money totals, model cost summary |

### Issue codes cheat sheet

| Code | Meaning | Route |
|---|---|---|
| `NO_INVOICE` | Invoice not yet received | wait |
| `NO_GRN` | Warehouse hasn't recorded receipt | wait |
| `POSSIBLE_DUPLICATE` | Invoice looks like one already paid | investigate |
| `SHORT_SHIPMENT` | Warehouse received fewer than invoiced | investigate |
| `PRICE_MISMATCH` | Invoice price above PO + tolerance | investigate |
| `TAX_RATE_MISMATCH` | Wrong GST rate on invoice | investigate |
| `MISSING_COA` | Required quality certificate absent | investigate |
| `COA_FAILED` | Certificate says FAIL | investigate |
| `SUSPICIOUS_CONTENT` | Prompt injection line found in paper | human_review |
| `CHECK_FAILED` | Paper failed checks after re-read | human_review |
| `LOW_CONFIDENCE` | Model was <80% sure of a reading | human_review |
| `VEHICLE_MISMATCH` | Different lorry numbers across papers | info only |
