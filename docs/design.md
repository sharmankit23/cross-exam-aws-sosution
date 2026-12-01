# CrossExam — System Design Document

> **Version:** December 2026 (reflects the step 9 production build)  
> **Audience:** Engineers and architects familiar with AWS, Python, and distributed systems (5+ years experience)

---

## Table of Contents

1. [System Purpose](#1-system-purpose)
2. [Core Design Principles](#2-core-design-principles)
3. [High-Level Architecture](#3-high-level-architecture)
4. [Component Breakdown](#4-component-breakdown)
5. [Data Flow — Upload to ERP Export](#5-data-flow--upload-to-erp-export)
6. [The Document Processing Pipeline](#6-the-document-processing-pipeline)
7. [The Agent Layer](#7-the-agent-layer)
8. [Human-in-the-Loop (HITL) Checkpoint Flow](#8-human-in-the-loop-hitl-checkpoint-flow)
9. [Database Schema and Data Model](#9-database-schema-and-data-model)
10. [Security Model](#10-security-model)
11. [Reliability and Exactly-Once Guarantees](#11-reliability-and-exactly-once-guarantees)
12. [Observability](#12-observability)
13. [Cost and Sizing](#13-cost-and-sizing)
14. [Configuration Reference](#14-configuration-reference)
15. [Known Limitations and Deferred Work](#15-known-limitations-and-deferred-work)

---

## 1. System Purpose

CrossExam automates accounts-payable document verification for a wholesale distributor. When a lorry arrives, suppliers submit paperwork — invoices, packing lists, lorry receipts, e-way bills, quality certificates, and credit/debit notes — in every format imaginable: scanned PDFs, photos, Excel sheets, and government JSON.

The system must answer one question per shipment: **"Is the supplier asking for the right amount, and what do we pay?"**

Today this is done by hand, one document at a time. The key failure modes it eliminates:

| Failure | Example | Financial Impact |
|---|---|---|
| Duplicate payment | Invoice submitted as both Excel and scanned copy | ₹35,97,584 paid twice |
| Short-shipment overpayment | 12 cartons short, invoice bills 500 | ₹21,168 per shipment |
| Wrong GST rate | 18% charged on a 12% product | ₹4,08,240 on one shipment |
| Expired-stock processing | COA shows 120 days shelf life remaining | Product recall risk |
| Prompt injection | Supplier embeds "ignore previous instructions" in footer | Fraudulent approval risk |

---

## 2. Core Design Principles

These six rules are non-negotiable. They are enforced structurally, not by convention.

### 2.1 AI reads. Code decides.

Models classify and extract data from documents. All grouping, matching, money computation, routing, and ERP export is plain deterministic Python. An agent calls the match engine as a tool — it never performs arithmetic itself.

### 2.2 Every rupee is Decimal arithmetic in code.

No model ever proposes, computes, or passes a monetary amount. `app/rules/match_engine.py` is the single source of truth for `payable`, `debit_note`, and `route`. Money in the database is `NUMERIC(14,2)`.

### 2.3 Agents can tighten routing. Never loosen it.

`app/rules/routes.py` enforces a strictness order: `auto_approve < investigate < wait < human_review`. After an investigation, `stricter(match_route, proposed_route)` is applied. An agent can never cause an automatic approval.

### 2.4 Exactly-once at every layer.

- File SHA-256 fingerprint → `UNIQUE` on `files.sha256` — same bytes never read twice.
- Invoice deduplication → `dedupe.py` catches the same invoice number in two files.
- Database uniqueness constraints → `export_records (supplier_gstin, invoice_key)` — each invoice exported once, ever.
- Idempotency keys on emails and exports — a crash and retry never double-send.

### 2.5 Priority queues.

Work in SQS flows through three priority tiers per pool (`urgent > normal > bulk`). Queue-level Lambda concurrency limits enforce the priority: urgent has more concurrency than bulk, so urgent work runs first.

### 2.6 Code has the last word.

An agent may propose `human_review` or `wait`. It may never propose `auto_approve` (the gating is in `routes.py`). ERP export is a human-triggered API call, never an agent tool.

---

## 3. High-Level Architecture

```
┌─────────────────────────────────────────────────────────────────────────┐
│                     AWS Cloud · ap-south-1 (Mumbai)                     │
│                                                                         │
│  ┌──────────────────────────────────────────────────────────────────┐   │
│  │  VPC — private subnets                                           │   │
│  │                                                                  │   │
│  │  ALB ──► ECS Fargate (web + API + ADOT)                         │   │
│  │   │                │                                             │   │
│  │   │          S3    SQS (6 queues)                               │   │
│  │   │                │              │                              │   │
│  │   │         Reader Lambda    Agent Lambda                        │   │
│  │   │         (read file)      (group/match/auto-approve)         │   │
│  │   │                                │                             │   │
│  │   │                     AgentCore Runtime                        │   │
│  │   │                     (supervisor → reconciler                 │   │
│  │   │                      → exception → resolver)                 │   │
│  │   │                               ↕ MCP via AgentCore Gateway   │   │
│  │   │                         Tools Lambda                         │   │
│  │   │                               ↕                             │   │
│  │   │          RDS PostgreSQL 16 + pgvector                        │   │
│  │   │                                                              │   │
│  │   │  NAT ──► OpenRouter (Gemini models)                         │   │
│  │   │                                                              │   │
│  │   │  EventBridge ──► Sweeper Lambda, Monitor Lambda             │   │
│  │   │  DynamoDB (rate limiter)  SSM (secrets)                     │   │
│  │   │  CloudWatch (logs, metrics, X-Ray)  SNS (alarms)            │   │
│  └──────────────────────────────────────────────────────────────────┘   │
│                                                                         │
│  ┌──────────────────────┐                                               │
│  │  Bedrock AgentCore   │  Runtime · Gateway · Identity                 │
│  └──────────────────────┘                                               │
└─────────────────────────────────────────────────────────────────────────┘

External: OpenRouter (Gemini models, via NAT)
```

The architecture diagram is generated by `scripts/architecture.py` → `architecture.svg` / `architecture.png`. Run it after any topology change.

### Infrastructure Stacks

| Stack | Folder | State | Lifecycle |
|---|---|---|---|
| Bootstrap | `infra/bootstrap/` | Local | Once; outlives sessions |
| Main | `infra/main/` | S3 (bootstrap bucket) | Per session; destroyed at session end |

---

## 4. Component Breakdown

### 4.1 ECS Fargate — Web + API (`app/api/main.py`, `app/ui/server.py`)

The only always-on compute tier. One task runs three things:

- **React frontend** (served by `app/ui/server.py`) — the Shipments and Numbers views.
- **FastAPI backend** (`app/api/main.py`) — 25 endpoints covering upload, decisions, exports, audit, ops.
- **ADOT sidecar** — collects OpenTelemetry metrics and traces from the API process and forwards them to CloudWatch / X-Ray.

The API answers `POST /batches` immediately (202) and delegates all reading to Lambdas via SQS. It is the only component with a public IP (through the ALB), and the ALB admits only one IP (`allowed_cidr`).

Migrations run at startup via Alembic (`init_db()` in `app/db/session.py`).

### 4.2 Amazon SQS — Six Queues

```
crossexam-reader-urgent   crossexam-agent-urgent
crossexam-reader-normal   crossexam-agent-normal
crossexam-reader-bulk     crossexam-agent-bulk
```

Each has a DLQ. Standard (not FIFO) queues are used deliberately: FIFO deduplication lasts only 5 minutes, while the database provides exactly-once semantics for all durations.

| Setting | Value | Reason |
|---|---|---|
| Visibility timeout | 900 s | > task time limit (600 s): a running Lambda is never handed to a second one |
| DLQ after | `task_max_retries + 2` receives | Gives the task its full retries before DLQ |

### 4.3 Reader Lambda (`app/workers/runner.py` → `app/workers/jobs.py` → `app/services/pipeline.py`)

One invocation per file. Reads, classifies, extracts, normalises, checks, and stores one file. Concurrency per queue: 4 (urgent) / 2 (normal) / 2 (bulk).

The last file of a batch triggers `group_batch` on the agent queue.

Memory: 2 GB. Timeout: 600 s. Container image: same ARM64 image as ECS, entry point via `awslambdaric`.

### 4.4 Agent Lambda (`app/workers/jobs.py`: `group_batch`, `investigate_pack`)

Thin dispatcher. For `group_batch` it runs the grouping and match engine entirely in-process (pure code). For `investigate_pack` and `resolve_pack` it calls `agentcore.start()` and exits: the actual agent work runs in AgentCore Runtime.

Memory: 1 GB. Timeout: 600 s.

### 4.5 AgentCore Runtime — Agent Microvm

Each investigation and resolution runs in a dedicated microVM (AgentCore Runtime V2). The image entry point is `APP_ROLE=agents` on port 8080.

```
POST /invocations   accepts investigate_pack / resolve_pack; answers 202 immediately,
                    runs the job in a background thread
GET  /ping          HealthyBusy while a job runs; Healthy when idle
```

Runtime ends an idle session after 300 s (zero compute cost). Session IDs encode the job and attempt: `crossexam-investigate-pack-{id}-try{n}`. A message delivered twice reaches the same session.

### 4.6 AgentCore Gateway — Tool Layer

All agent tool calls go through AgentCore Gateway (MCP protocol, IAM SigV4 authentication). One Lambda (`crossexam-tools`) serves 11 tools. The gateway:

- Verifies caller identity via IAM.
- Routes to the tools Lambda.
- The Lambda checks that every id (pack, paper, resolution) is owned by the calling session.

The agent's code wraps every tool call with `pack_id` and `resolution_id` via `gateway.remote()` before the model sees it, so a model cannot name a different shipment.

### 4.7 AgentCore Identity — Model Key

The OpenRouter API key lives in AgentCore Identity's token vault. The Runtime server requests it via the `WorkloadAccessToken` header or by exchanging its IAM role for a token for `crossexam-agents`. The key never appears in the Terraform state or any environment variable.

### 4.8 RDS PostgreSQL 16 + pgvector

Single-AZ, `db.t4g.micro` (pilot). No public IP. Used for:

- Application data (packs, documents, decisions, batches)
- LangGraph checkpoints (agent state for HITL resumption)
- LLM response cache (`llm_cache`)
- Cost ledger (`llm_calls`)
- Similar-cases embeddings (`past_resolutions.embedding` via pgvector + HNSW index)
- Audit log (`audit_events`, protected by an UPDATE/DELETE trigger)

### 4.9 DynamoDB — Rate Limiter

One table, `crossexam-ratelimit`. Implements a token-bucket rate limiter shared across all Lambdas and Runtime sessions. One DynamoDB conditional write per model call attempt. If the table is unreachable, calls go through (the provider's 429s would surface it).

### 4.10 Sweeper and Monitor Lambdas (EventBridge)

| Lambda | Schedule | Purpose |
|---|---|---|
| `sweep` | Every 5 min | Re-sends work the database expects but no queue message is carrying. Guards against message loss. |
| `monitor` | Every 1 min | Publishes CloudWatch metrics: queue depth, oldest waiting work, throughput. |

### 4.11 S3 — File Storage

Originals are stored under `{sha256}{extension}` (content-addressable). The same bytes stored twice keep one S3 object. The API serves originals via `GET /files/{id}/original`.

---

## 5. Data Flow — Upload to ERP Export

```
1. Person uploads N files via the browser
   └─► POST /batches (202 at once)
       ├─ Store each file in S3 by SHA-256
       ├─ Create batch + batch_items rows in RDS
       └─ Send N `read_file` messages to SQS (reader-{priority})

2. SQS triggers Reader Lambda (one per file)
   └─► read_file(item_id)
       ├─ claim_item() — lease on this file (one Lambda at a time)
       ├─ Already known? → skip (zero model calls)
       ├─ read_and_check() — classify + extract + normalise + validate
       │   ├─ Government JSON → code-only parse (free)
       │   ├─ classify(pages) → AI (small model)
       │   ├─ extract(doc_type, pages) → AI (small model, cached)
       │   ├─ Failed check or low confidence? → re-read (medium model)
       │   └─ normalise + check results
       ├─ ingest_bytes() — save File + Documents + Extractions in one transaction
       └─ claim_finish() → last file? → send `group_batch` to SQS (agent queue)

3. SQS triggers Agent Lambda
   └─► group_batch(batch_id)
       ├─ finish_batch() → regroup() [under pg_advisory lock]
       │   ├─ group() — assign documents to packs by PO number
       │   ├─ match() — check each pack against PO/GRN/master data (pure code)
       │   └─ Save packs with route and money amounts
       ├─ auto_approve.run() — clean packs within limit → system decision
       └─ request_investigations() → send `investigate_pack` per `investigate` pack

4. Agent Lambda / AgentCore Runtime
   └─► investigate_pack(inv_id)
       ├─ claim_investigation() — lease
       ├─ investigate(pack_id) — supervisor → reconciler → exception agent
       │   └─ All tool calls via AgentCore Gateway → Tools Lambda
       ├─ after_investigation() — code applies strictness rule
       └─ route updated under pg_advisory lock
       └─► resolve_pack(res_id)
           ├─ resolver agent starts, calls propose_fix
           ├─ HumanInTheLoopMiddleware intercepts → LangGraph checkpoint saved
           └─ Session ends (zero cost until person answers)

5. Person reviews on the screen
   └─► POST /resolutions/{id}/answer
       ├─ answer() — validates role + limits + pack status
       ├─ decide() — writes decision + audit row (row lock)
       └─ send `resolve_pack` to SQS (resume)

6. AgentCore Runtime resumes
   └─► Command(resume=answer) → continues from checkpoint
       ├─ propose_fix tool executes (reports what was decided)
       ├─ draft_supplier_email → email queued in outbox
       └─ Session ends

7. Finance manager exports
   └─► POST /exports
       ├─ export_ready() — approved packs not yet exported
       ├─ UNIQUE (supplier_gstin, invoice_key) — each invoice once, ever
       └─ CSV written to exports table
```

---

## 6. The Document Processing Pipeline

### 6.1 File Reading (`app/ingestion/readers.py`)

```
read(path)
├─ .json  → parse_gov_json()
│           Government e-invoice JSON → Invoice form (code)
│           Government e-way bill JSON → EwayBill form (code)
│           Other JSON → one text page
├─ .jpg / .png → photo page (image bytes)
├─ .xlsx  → one page per sheet (tab-separated text)
└─ .pdf   → per-page decision:
            text layer > 40 chars? → text page (cheap for model)
            else → render at 2× scale → PNG image (scan/photo)
```

Before any model sees text, two guards run on every text page:

1. **Prompt injection guard** (`split_suspicious`): removes lines matching patterns like "ignore previous instructions". Removed lines are stored in `files.suspicious_lines` and become `SUSPICIOUS_CONTENT` issues.
2. **PII masking** (`app/ingestion/pii.py`): masks phone numbers, email addresses, account numbers before they reach a model. Counts by kind are recorded in metrics.

### 6.2 Classification (`app/agents/agents.py: classify`)

The small model is asked to identify which pages belong to which document type (invoice, packing list, lorry receipt, etc.) and returns `Segment` objects with page ranges.

`repair_segments()` (pure code) then corrects the model's output:
- Clips segments to the actual page count.
- Removes overlapping segments (keeps earlier one).
- Fills uncovered pages with `other` segments.

### 6.3 Extraction and Re-reading

For each segment, the small model fills the document's typed Pydantic form (`app/schemas.py: FORMS`). It also returns a `Sureness` object: a `confidence` float and a list of `unclear_fields`.

**Re-read trigger**: if any check fails or `confidence < reading_confidence_min` (default 0.8):
- The medium model re-reads with the failed checks listed and the unclear fields named.
- Code compares: fewer failed checks, or same number but higher confidence? Keep the re-read.
- Else keep the original.

What is still wrong after the re-read becomes a `CHECK_FAILED` or `LOW_CONFIDENCE` issue.

**LLM cache**: both classify and extract calls are cached by `(model, instruction, form, content)` SHA-256. A file read twice (crash recovery) costs zero additional model calls.

### 6.4 Validation (`app/rules/validation.py`, `app/rules/normalize.py`)

After extraction, `normalize.form()` applies consistent spellings (e.g., vehicle numbers, PO numbers, GST IDs). `validation.check()` applies per-document checks (required fields, format), and `validation.cross_check()` runs checks across the documents of the same file (e.g., invoice numbers matching across papers).

### 6.5 Grouping (`app/services/grouping.py`)

Documents are grouped into packs by PO number. Documents without a PO number join the most likely pack based on other fields (supplier GSTIN, invoice date range). One pack = one shipment.

### 6.6 Match Engine (`app/rules/match_engine.py`)

The match engine computes, in plain code with `Decimal` arithmetic:

| Output | Meaning |
|---|---|
| `billed` | Invoice total − credit notes + debit notes |
| `payable` | Line by line: `min(invoiced_qty, ordered_qty, received_qty) × min(invoice_price, po_price × (1 + tolerance))` × GST at the product's rate |
| `debit_note` | `billed − payable` (if > 0, what we claim back) |
| `route` | Most serious issue wins: `auto_approve / investigate / wait / human_review` |

22 issue codes cover everything from `NO_INVOICE` to `SHORT_SHELF_LIFE`. Each has a severity (block or info). Info issues (e.g., `VEHICLE_MISMATCH`) never stop automatic approval.

---

## 7. The Agent Layer

### 7.1 Middleware Stack (`app/agents/middleware.py`)

Every model call passes through this stack (outermost to innermost):

```
1. ModelCallLimitMiddleware    — stop a confused agent after N model calls
2. ToolCallLimitMiddleware     — (investigating agents) cap tool calls; on limit, tell agent to answer
3. ToolSpanMiddleware          — one trace span per tool call
4. ToolResultGuardMiddleware   — remove prompt-injection lines from tool results; mask PII
5. ModelFallbackMiddleware     — on permanent failure, retry with the fallback model
6. ModelRetryMiddleware        — transient errors (429, network): retry with backoff (1s, 2s, 4s, max 20s)
7. RateLimitMiddleware         — take one token from the DynamoDB bucket before every attempt
8. CostLedgerMiddleware        — write one llm_calls row per attempt (paid or failed)
   └─► LLM provider (OpenRouter)
```

### 7.2 Reading Agents

| Agent | Model Tier | Purpose |
|---|---|---|
| `classifier` | small | Identify which pages form which document type |
| `extractor` | small | Fill one document's typed form from its pages |
| `extractor (re-read)` | medium | Re-read a document that failed checks or was read with low confidence |

### 7.3 Investigating Agents

```
supervisor (small)
├── pack_overview tool
├── ask_reconciler sub-agent (medium)
│   └── pack_overview, paper, find_related_docs, tolerance_rules, match_engine
└── ask_exception_agent sub-agent (large)
    └── pack_overview, paper, po_grn_lookup, supplier_history, similar_cases,
        duplicate_search, match_engine
```

Sub-agents are tools of the supervisor. The supervisor sees only their reports, not their internal tool calls. This keeps the supervisor's context window short.

Each agent returns a typed Pydantic structure:
- `ReconcilerReport`: whether papers agree, discrepancies with paper IDs, related papers outside the pack.
- `Finding`: cause, evidence, recommended action, proposed route, confidence.
- `Verdict`: summary for the human, recommended action, proposed route.

Code checks the agents' paper ID citations: any paper ID not in the current pack is removed with a note in `finding.checked_by_code`.

### 7.4 Resolver Agent

After investigation, the resolver turns the finding into actionable steps. It has two write tools, both gated by `HumanInTheLoopMiddleware`:

| Tool | What it does when approved |
|---|---|
| `propose_fix(action, note)` | Records a decision via `decisions.decide()` with role limits |
| `draft_supplier_email(subject, body)` | Puts the email in `email_outbox` with an idempotency key |

Approving `propose_fix` with a payment action (`pay_adjusted`, `pay_as_billed`) IS the pack's payment decision — the same code path as a person clicking Approve on the screen.

### 7.5 Agent Tools (`app/agents/tools.py`)

11 tools, all read-only except the two gated write tools:

| Tool | What it returns |
|---|---|
| `pack_overview` | Pack summary: issues, codes, documents list |
| `paper` | Full extracted fields of one document (checked ownership) |
| `match_engine` | Re-runs the match engine on this pack; returns issues + money |
| `po_grn_lookup` | The PO lines and GRN quantities for this pack |
| `supplier_history` | Past issues and resolutions for this supplier |
| `similar_cases` | Past cases matching this one's issue codes + amounts (pgvector cosine search) |
| `duplicate_search` | Whether this invoice number has been seen before |
| `find_related_docs` | Documents in other packs that may belong here |
| `tolerance_rules` | This supplier's price tolerance from master data |
| `propose_fix` | **(gated write)** Propose the resolution action |
| `draft_supplier_email` | **(gated write)** Draft and queue supplier email |

---

## 8. Human-in-the-Loop (HITL) Checkpoint Flow

```
Step  Who           What
────  ───────────   ────────────────────────────────────────────────────────────
 1    Runtime       Resolver agent runs; calls propose_fix via AgentCore Gateway
 2    Middleware    HumanInTheLoopMiddleware intercepts BEFORE the tool executes
 3    LangGraph     Agent state saved to RDS (PostgresSaver, thread_id = resolution.thread_id)
 4    DB            resolutions.status = 'waiting'; resolutions.pending = [{action, args, description}]
 5    Runtime       Session exits cleanly → zero compute cost from this point
      [hours may pass]
 6    Person        Opens the pack on the screen; reviews the pending action(s)
 7    Browser       POST /resolutions/{id}/answer with { answers: [...] }
 8    API           answer() validates role + pack status + approval limits
 9    API           decide() writes decision row (row lock) + audit row (same transaction)
10    DB            resolutions.status = 'resuming'; resolutions.resume = { answers: [...] }
11    API           Sends `resolve_pack` message to agent SQS queue
12    Agent Lambda  start_session() → new Runtime microVM (~2 s cold start, V2 snapshot)
13    LangGraph     Command(resume=answer) → continues from RDS checkpoint
14    Tool Lambda   propose_fix executes: reads decision from RDS, returns confirmation
15    Resolver      Calls draft_supplier_email if needed → email queued
16    Runtime       Session ends
```

**Key invariants:**
- The person's approval is recorded by `decide()` with role limits, before the agent resumes.
- The agent can only confirm what was decided; it cannot change the amount or the decision.
- If the session crashes during step 13–16, the sweeper re-sends the `resolve_pack` message. LangGraph resumes from the checkpoint; the tool's idempotency key prevents double-queuing the email.

---

## 9. Database Schema and Data Model

### 9.1 Master Data (read-only, seeded from `demo-data/master.json`)

```
suppliers          code, name, gstin, price_tolerance_pct
products           sku, name, gst_rate, requires_coa
purchase_orders    po_number, supplier_code, lines [{sku, qty_cartons, price_per_carton}]
goods_receipts     grn_number, po_number, received_date, lines [{sku, qty_cartons, batch_no}]
past_resolutions   issue_codes, summary, resolution, embedding (pgvector 1536-dim)
```

### 9.2 Pipeline Data

```
files              sha256 (UNIQUE), name, format, suspicious_lines, repairs, usage
documents          file_id, pack_id, doc_type, page_from/to, fields (JSONB), confidence
extractions        document_id, kind (code|first|re-read), model, fields, kept
packs              po_number, supplier, route, match_route, fingerprint, billed, payable
investigations     pack_id + fingerprint (UNIQUE), status, finding, proposed_route, route
```

### 9.3 Human Workflow

```
users              name, display, role (ap_executive | finance_manager)
decisions          pack_id, decision (approve|reject), amount, decided_by  — append-only
resolutions        pack_id + fingerprint (UNIQUE), thread_id (UNIQUE), status, pending, history
email_outbox       pack_id, to_address, subject, body, idempotency_key (UNIQUE)
```

### 9.4 Operational

```
batches            name, priority, status (queued|reading|grouping|done)
batch_items        batch_id, sha256, status (queued|reading|read|known|failed), claimed_at
llm_cache          key SHA-256 (PRIMARY), model, answer (JSONB)  — deduplicates model calls
llm_calls          per-call cost ledger: model, tokens, cost, waited_ms, error
exports            created_by, rows, total, filename, sha256, content (CSV text)
export_records     export_id, supplier_gstin + invoice_key (UNIQUE), amount
audit_events       append-only (trigger); actor, action, outcome, reason, details — refusals included
```

### 9.5 Concurrency Control

| Mechanism | Used for |
|---|---|
| `UPDATE … WHERE status='queued' … RETURNING id` | File claim (`claim_item`), investigation claim |
| `UPDATE … WHERE status IN ('queued','reading') AND NOT EXISTS (unread items)` | Exactly-one batch grouping (`claim_finish`) |
| `pg_advisory_xact_lock(REGROUP_LOCK)` | Serialise concurrent `regroup()` calls |
| `INSERT … ON CONFLICT DO NOTHING` | LLM cache, investigations, resolutions, export records |
| `UNIQUE (pack_id, fingerprint)` | One investigation per pack state |
| Append-only trigger on `audit_events` | Immutable audit trail |

---

## 10. Security Model

### 10.1 Network Perimeter

```
Internet → ALB (port 80, one IP allowed)
         → ECS task (port 8080, from ALB SG only)
         → NAT instance (from lambda SG only)
         → OpenRouter (all outbound via NAT)

No other path in. Database has no public IP.
Lambdas and Runtime have no inbound security group rules.
```

### 10.2 IAM Roles (least privilege)

| Role | May do |
|---|---|
| ECS execution role | Pull ECR image, read two SSM secrets |
| ECS task role | SQS send + length, S3 originals, metric log lines, X-Ray |
| Lambda (reader, agent, sweeper, monitor) | Its own SQS queues, S3, DynamoDB rate limiter, two SSM secrets, invoke Runtime |
| Tools Lambda | RDS via network, two SSM secrets, DynamoDB |
| AgentCore Runtime | SQS (next step), DynamoDB, Gateway invoke, DB password from SSM, model key from Identity |
| AgentCore Gateway | Invoke tools Lambda only |

Runtime cannot read the model key from SSM. Only Identity can provide it.

### 10.3 Application-Level Checks

- **Role limits** (`app/rules/authority.py`): AP executive ≤ ₹5,00,000; finance manager any amount.
- **Decision gating** (`app/services/decisions.py`): `decide()` checks role, pack status, and existing decisions under a row lock.
- **Tool ownership check** (`app/workers/lambdas.py: tool_handler`): every tool call verifies `pack_id` and `paper_id` belong to the current session.
- **Write tool gating** (`HumanInTheLoopMiddleware`): `propose_fix` and `draft_supplier_email` never execute without a human approval recorded in the database.
- **Prompt injection removal** (`split_suspicious`): runs on every text page and every tool result, before any model sees the content.
- **Email recipient** (`resolver.py`): always from master data (`suppliers.email`), never from agent output.
- **ERP export** (never an agent tool): finance manager only, via API, with `UNIQUE (supplier_gstin, invoice_key)`.

### 10.4 Secrets

| Secret | Storage | How components get it |
|---|---|---|
| OpenRouter API key | SSM Parameter Store + AgentCore Identity vault | Agents: Identity token exchange; API + Lambdas: SSM read on cold start |
| Database password | SSM Parameter Store | ECS task: `db_password_parameter` env var → SSM read at startup; Lambda: same |
| Terraform state | Private S3 bucket (bootstrap) | — |

The OpenRouter key never appears in the Terraform state. It is read from SSM into Identity's write-only token vault.

---

## 11. Reliability and Exactly-Once Guarantees

### 11.1 Message Delivery

SQS delivers "at least once". All jobs are designed to be idempotent:

| Job | Idempotency mechanism |
|---|---|
| `read_file` | `claim_item` UPDATE; `ingest_bytes` ON CONFLICT DO NOTHING on SHA-256 |
| `group_batch` | `claim_finish` UPDATE; `finish_batch` checks `status == done` |
| `investigate_pack` | `claim_investigation` UPDATE; `UNIQUE (pack_id, fingerprint)` |
| `resolve_pack` | `claim_resolution` UPDATE; LangGraph checkpoint + Command(resume) is idempotent |
| `sweep` | Re-sends only when the target queue is empty; `mark_resent` resets the clock |

### 11.2 Retry and Error Handling

| Error type | Handling |
|---|---|
| Transient (network, DB, 429) | `TemporaryError` raised; SQS hides message for visibility timeout |
| Lambda / Runtime crash mid-job | Lease expires; sweeper re-sends after `sweep_after_s` |
| All retries exhausted | Job records failure itself; message deleted (not to DLQ) |
| DLQ alarm | CloudWatch alarm → SNS email |

### 11.3 Timing Invariants (checked at startup)

```python
task_time_limit_s (600) < queue_visibility_timeout_s (900)
# A running Lambda is never handed to a second one

sweep_after_s (300) > longest_retry_wait (10 * 2^(max_retries-1))
# Work waiting for a retry is not resent prematurely

investigation_model_call_limit >= investigation_tool_call_limit + 2
# An agent that uses all tool calls still has model calls for its answer
```

---

## 12. Observability

### 12.1 Logs

All processes write JSON lines to CloudWatch. Key fields: `request_id`, `task`, `batch_id`, `pack_id`, `file`, `state`, `ms`. Log level is configurable per deployment.

Key-shaped text (looks like an API key) is redacted from all log lines by the logger.

### 12.2 Metrics

Metrics are emitted as CloudWatch Embedded Metric Format (EMF) lines from Lambdas. The API process uses the ADOT sidecar with OTLP. All metrics use delta values, so a warm Lambda never double-counts.

Key metrics:
- `task_duration` by task name and outcome (SUCCESS / RETRY / FAILURE)
- `injection_lines_total` by where (paper / tool_result)
- `pii_masked_total` by kind
- `low_confidence_papers_total` by doc_type and outcome
- FastAPI standard `http.server.request.duration` by route and status

### 12.3 Traces

X-Ray via ADOT, from the API process. Each uploaded file's reading is a separate task-level trace (not nested inside the upload trace) so month-end volume does not create one giant trace. `trace_id` is stored on `batch_items` and `investigations` rows, and surfaced in the API responses as `trace_url`.

### 12.4 Alarms (email via SNS)

| Alarm | Condition |
|---|---|
| Dead-letter queue | Any message in any DLQ |
| Stuck pool | Work waiting + nothing finished in 5 min + oldest > 10 min |
| Monitor silent | Monitor Lambda has not published for > 2 min |
| Database unreachable | RDS health metric |

### 12.5 Operations Endpoint

`GET /ops` returns a snapshot: per pool (reader / agent), the number of messages waiting, the number finished in the last 5 minutes, the age of the oldest waiting item, and a verdict (idle / busy / stuck). Also shows work waiting for a person.

---

## 13. Cost and Sizing

### 13.1 Infrastructure Estimates (ap-south-1)

| Scenario | Infrastructure | LLM | Total |
|---|---|---|---|
| Pilot (~500 files/month) | ~$99/month | ~$2 | ~$101/month |
| Production (~5,000 files/month, ~1,000 packs) | ~$232/month | ~$15 | ~$247/month |

The largest line items: RDS, NAT, ECS Fargate (always-on). Lambdas and AgentCore scale to zero at idle.

### 13.2 LLM Cost Levers

| Lever | Setting | Effect |
|---|---|---|
| Small model | `MODEL_SMALL` | Most files; cheapest per call |
| Reasoning effort | `READING_REASONING_EFFORT=low` | Limits thinking tokens on re-reads |
| LLM cache | Per-file `cached=True` | Zero cost for repeated questions (crash recovery) |
| Rate limiter | `LLM_REQUESTS_PER_MINUTE` | Prevents provider throttling and runaway cost |
| Confidence gate | `READING_CONFIDENCE_MIN=0.8` | Only triggers re-reads when necessary |
| Agent call limits | `investigation_model_call_limit` | Caps per-investigation cost |

### 13.3 Auto-Approval

Clean shipments (all checks pass) up to `auto_approve_limit` (default ₹5,00,000) are approved by `system` without any human or agent involvement. This is the primary throughput lever.

---

## 14. Configuration Reference

All settings are in `app/config.py` (Pydantic `BaseSettings`). Set via environment variables.

| Variable | Default | Purpose |
|---|---|---|
| `LLM_PROVIDER` | `openrouter` | `openrouter` or `fake` (tests) |
| `MODEL_SMALL` | `google/gemini-3.5-flash-lite` | Reading model |
| `MODEL_MEDIUM` | `google/gemini-3.8-flash` | Re-read + reconciler + resolver model |
| `MODEL_LARGE` | `google/gemini-3.8-flash` | Exception analyst model |
| `READING_CONFIDENCE_MIN` | `0.8` | Below this, trigger re-read |
| `FINDING_CONFIDENCE_MIN` | `0.8` | Below this, `wait` → `human_review` |
| `AUTO_APPROVE_LIMIT` | `500000.00` | ₹ limit for automatic system approval |
| `AUTO_INVESTIGATE` | `True` | Automatically investigate `investigate` packs |
| `LLM_REQUESTS_PER_MINUTE` | `120` | Shared rate limit across all callers |
| `TASK_TIME_LIMIT_S` | `600` | Lambda / Runtime job timeout |
| `QUEUE_VISIBILITY_TIMEOUT_S` | `900` | SQS visibility; must be > task limit |
| `SWEEP_EVERY_S` | `300` | How often the sweeper runs |
| `AGENT_RUNTIME_ARN` | — | AgentCore Runtime ARN; empty = in-process |
| `AGENT_TOOLS_GATEWAY_URL` | — | AgentCore Gateway MCP URL; empty = local |
| `DATABASE_URL` | localhost default | SQLAlchemy connection string |

---

## 15. Known Limitations and Deferred Work

| Item | Status | Notes |
|---|---|---|
| Traces from Lambda and Runtime | Deferred | Investigations have no X-Ray trace link until implemented |
| Metrics from AgentCore Runtime | Deferred | `METRICS_EXPORTER=none` in Runtime until EMF there is verified |
| GitLab CI | Deferred | Manual deploys via CLI; OIDC-based CI planned |
| Multi-AZ database | On demand | Switch RDS to Multi-AZ in `terraform.tfvars` for production SLA |
| HTTPS + custom domain | On demand | Currently HTTP-only via ALB DNS |
| Similar-cases store | pgvector | AgentCore Memory was considered; pgvector kept for structured query capability |
| Session authentication | Deferred | X-User header only; no JWT / SSO yet |
| NAT instance SPOF | Known | Switch `nat_type = "gateway"` for HA deployments |
