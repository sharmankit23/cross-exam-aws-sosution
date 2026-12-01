# CrossExam

**Every paper is a witness. The agents cross-examine them.**

CrossExam reads supplier paperwork (invoices, packing lists, lorry receipts, e-way bills, quality certificates, credit and debit notes) in any format: scans, PDFs, photos, spreadsheets, government JSON. It groups the papers that belong to one shipment, checks that they agree with each other, with the purchase order and with what the warehouse received, and hands people only the cases that need them, with the evidence and a proposed fix.

It runs on **AWS** (`ap-south-1`), mostly serverless: the work runs only when there is work.

> Kaveri Distributors, its suppliers and every number in the demo data are fictional.

## The one design rule

AI reads documents and investigates problems. Totals, tolerances, matching and every money decision are plain code that agents call as a tool, so they are exact, free and explainable. Code always has the last word: an agent can make a route stricter, never looser. A model's own confidence is used the same way: a paper the reader was unsure of goes to a person instead of being approved automatically, and an unsure finding cannot put a pack aside to wait; a high confidence never lets anything through. ERP export is never an agent tool.

## How it flows

```
upload (API) ─▶ S3 + one SQS message per file
  reader Lambda ─▶ dedupe ─▶ read (text / vision per page / Excel / GST JSON)
               ─▶ classifier agent (splits bundles) ─▶ extractor agents (+ how sure they are) ─▶ rule checks
               ─▶ a failed check or an unsure reading: one re-read (medium model), then a person
               ─▶ the last file of a batch sends group_batch
  agent queue  ─▶ group into shipment packs ─▶ match engine (plain code)
               ─▶ clean? ── yes ─▶ approved automatically (code, within the limit)
                         └─ no ─▶ AgentCore Runtime: supervisor ─▶ reconciler ─▶ exception agent
                                  ─▶ resolver proposes a fix + supplier email ─▶ held for a person
                                  ─▶ approve / edit / reject ─▶ the agent resumes from its checkpoint
  ERP export (code only, finance manager, each invoice exactly once)
```

## The shape on AWS

![CrossExam on AWS: the screen and API on ECS Fargate, readers and grouping in Lambda behind SQS, the agents in Bedrock AgentCore Runtime with their tools behind AgentCore Gateway, PostgreSQL in RDS, models through OpenRouter](docs/architecture.svg)

1. A person opens the screen (one IP allowed through the load balancer) and uploads a batch of papers.
2. The API keeps each original in S3 and sends one message per file to SQS.
3. A reader Lambda takes one file: lines addressed to an AI are removed and personal details masked, then the classifier and extractor read it (the small model; a re-read on the medium model when a check fails or the reader is unsure).
4. Every model call leaves through the NAT for OpenRouter, within one rate limit shared through DynamoDB, and is written to the cost ledger.
5. The last file of a batch sends `group_batch`: the agent Lambda groups the papers into shipments and the match engine (plain code) checks them; a clean shipment within the limit is approved automatically.
6. A shipment with a problem goes to the agents in AgentCore Runtime (their model key comes from AgentCore Identity).
7. The agents use their tools through AgentCore Gateway and one tools Lambda, which checks every call (the shipment, the paper, the exact e-mail a person approved) against the database.
8. A person decides on the screen; the resolver resumes from its checkpoint; the finance manager exports to the ERP (code only, each invoice once).
9. EventBridge runs the sweeper (work lost on the way is sent again) and the monitor (the system's numbers as metrics) every minute; CloudWatch has the logs, metrics, traces, the dashboard and the alarms, which e-mail through SNS.

The diagrams live in `docs/`. `scripts/architecture.py` generates `docs/architecture.svg` (the overview); `scripts/architecture_detailed.py` generates `docs/architecture_detailed.svg` (component-level detail). Regenerate after any topology change.

| Part | Runs on | Notes |
|---|---|---|
| Web screen + API | ECS Fargate, one task (`web` + `api` + ADOT sidecar), behind an ALB open to one IP | Migrates the database at start |
| Queue | SQS, six standard queues (`reader`/`agent` × `urgent`/`normal`/`bulk`) with dead-letter queues | `app/workers/queue.py` |
| Readers, grouping, sweeper | Lambda (container image), fed by SQS and EventBridge | `app/workers/runner.py` runs one message |
| Agents | Bedrock AgentCore Runtime; tools behind AgentCore Gateway (one Lambda); the model key from AgentCore Identity | `pack_id` is fixed by code, never by the model |
| Model calls | OpenRouter (Gemini models), one shared budget a minute in DynamoDB | `app/agents/ratelimit.py` |
| Database | RDS PostgreSQL 16 + pgvector (similar past cases, checkpoints, the cost ledger) | No public IP |
| Files | S3 | By SHA-256 |
| Secrets | SSM Parameter Store | Never in the image or the Terraform state (the model key) |
| Seeing inside | CloudWatch Logs (JSON lines), CloudWatch metrics and X-Ray through ADOT, alarms by email, one dashboard (`terraform output dashboard`) | `/ops` answers "stuck or busy?"; model numbers from the cost ledger |

Full design documentation and onboarding guides are in [`docs/`](docs/).

## The code

| Folder | What is in it |
|---|---|
| `app/ingestion/` | Opening papers (PDF text layer, page renders, Excel, GST JSON), suspicious-line removal, storage (S3) |
| `app/agents/` | The reading agents, the investigating agents, the resolver, their tools, the middleware (limits, fallback, retries, rate limit, cost ledger), checkpoints |
| `app/rules/` | Plain code: normalising, checks, duplicates, the match engine, routes, approval limits |
| `app/services/` | The pipeline, grouping, decisions, automatic approval, resolutions, export, the audit log, similar cases |
| `app/workers/` | What each piece of work does (`jobs.py`), where it is sent (`queue.py`, SQS), how one message runs (`runner.py`) |
| `app/api/`, `app/ui/`, `web/` | The API (FastAPI), the screen's server and the screen (React + TypeScript): **Shipments** (upload, decide, export) and **Numbers** (who decided, what the models cost, reading quality, the machines) |
| `app/observability/` | JSON logs, metrics, traces, the "stuck or busy?" snapshot and its monitor |
| `app/db/` | Tables, migrations (Alembic), master data |
| `infra/` | Terraform, two stacks applied separately: `bootstrap/` once (state bucket, ECR, budget, alerts topic; local state) and `main/` per session (everything else; state in the bootstrap bucket) |
| `tests/` | The whole system with a scripted fake model and fake S3 / SQS / DynamoDB |
| `demo-data/` | 51 fictional supplier files for ten shipments, their ground truth, and the master data |

## Commands

Windows: `.\run.ps1 <command>`. macOS / Linux: `./run.sh <command>`. Terraform and the AWS CLI run in Docker, so nothing else is installed.

| Command | What it does |
|---|---|
| `setup` | Creates `.env` from `.env.example` (AWS profile, alert email, model choice) |
| `test [pytest args]` | The test suite in Docker: fake model, fake S3 / SQS / DynamoDB, no key, no AWS account |
| `aws-login` | Signs in with the SSO profile in `.env` (or run any command under `aws-vault exec <profile> --`) |
| `aws-bootstrap` | Once: the state bucket, the image repository, the budget alert, the alerts topic |
| `deploy` | Builds and pushes the image, puts the model key in SSM (real model only), `terraform apply` |
| `aws-destroy` | Removes everything the main stack made, database and originals included |
| `tf <args>`, `aws <args>` | Terraform on the main stack, or the AWS CLI, as is |

The stack is meant to be applied at the start of a session and destroyed at its end.

## Deploying by hand

The two stacks are separate Terraform folders with separate state; each is run on its own (Terraform ≥ 1.11). `terraform.exe` is a real program, so it runs directly under aws-vault: `aws-vault exec <profile> -- terraform ...` (a `.ps1` script needs `-- powershell -File .\run.ps1 ...` instead).

**1. Bootstrap, once** (`infra/bootstrap`, local state):

```powershell
cd infra\bootstrap
copy terraform.tfvars.example terraform.tfvars     # set alert_email
aws-vault exec <profile> -- terraform init
aws-vault exec <profile> -- terraform apply
aws-vault exec <profile> -- terraform output state_bucket   # for step 3
```

**2. The image** needs nothing by hand: `terraform apply` in `infra/main` builds it and pushes it to the bootstrap's ECR repository when its files changed (`image.tf`; Docker Desktop must be running, and on Windows Git Bash is used).

For the real model (`llm_provider = "openrouter"`), put the key in SSM once; it never goes into Terraform's state:

```powershell
aws-vault exec <profile> -- aws ssm put-parameter --region ap-south-1 --name /crossexam/openrouter-api-key --type SecureString --overwrite --value <key>
```

The apply also copies it from there into AgentCore Identity for the agents (`identity.tf`), still without storing it in the state. If you change the key while a stack is up, raise `openrouter_key_version` in `terraform.tfvars` before the next apply; a new stack always takes the current key.

**3. The main stack, per session** (`infra/main`, state in the bootstrap bucket):

```powershell
cd infra\main
copy backend.hcl.example backend.hcl               # put in the bucket name from step 1
copy terraform.tfvars.example terraform.tfvars     # set allowed_cidr (and llm_provider)
aws-vault exec <profile> -- terraform init -backend-config=backend.hcl
aws-vault exec <profile> -- terraform plan
aws-vault exec <profile> -- terraform apply
aws-vault exec <profile> -- terraform output url
# at the end of the session:
aws-vault exec <profile> -- terraform destroy
```

`backend.hcl` and every `terraform.tfvars` are git-ignored. Destroying the main stack leaves the bootstrap stack (and its state bucket, image repository and budget) in place.

**A destroy can take more than an hour.** AWS frees the network interfaces of VPC Lambdas slowly (often 20-40 minutes after the functions are gone), and AgentCore Runtime's may stay for hours; the private subnets and security groups wait for them. If the session expires on the way:

1. `terraform force-unlock <lock id>` (any command shows the id), in a new session;
2. `terraform state push errored.tfstate`, if Terraform wrote one (it could not save its progress), before anything else;
3. `terraform destroy` again. Still waiting at the subnets? AWS is still releasing interfaces: run it again later. They cost nothing meanwhile.

**Your IP changed?** The load balancer admits one address (`allowed_cidr`). Apply with the new one: `-var "allowed_cidr=<ip>/32"`, or set it in `terraform.tfvars`.

## Stack

Python 3.12, LangChain v1 (`create_agent` + middleware), LangGraph's PostgreSQL checkpointer, FastAPI, SQLAlchemy + Alembic, PostgreSQL 16 + pgvector, boto3, OpenTelemetry, React + TypeScript (Vite), Docker, Terraform.
