"""The tables. Each one answers a question a pile of files could not answer
for anyone but the person at the laptop.

  Master data (what Kaveri already knows; loaded from demo-data/master.json by seed.py)
    suppliers, products, purchase_orders, goods_receipts, past_resolutions

  What the pipeline found
    files       one row per file received; the SHA-256 fingerprint is UNIQUE, so the same
                bytes can never be stored (or read, or paid for) twice, even by two Lambdas
    documents   one row per paper inside a file: its type, pages, form, checks
    packs       one row per shipment: the match engine's issues, route and money
    decisions   one row per decision a person made on a pack; never updated or deleted
    batches     one row per upload, with its priority; batch_items: one row per file in it
    llm_cache   every model answer, by what was asked: a repeated question is free
    extractions every reading of a paper: model, prompt version, what it read, kept or not
    llm_calls   the cost ledger: one row per real API call, paid or failed
    investigations  the agents' look at a pack: finding, proposed and allowed route
    users           who may decide, with a role; resolutions: the resolver agent's work on a pack,
                    waiting for a person; email_outbox: supplier emails a person approved
    exports, export_records  what went to the ERP; each invoice once, ever
    audit_events    who did or tried to do what, append-only; refusals too

Since step 5c the tables are changed only by migrations (app/db/migrations, Alembic).

Money is NUMERIC(14,2): exact rupees and paise, never a float. Forms and issue lists are
JSONB: their shape belongs to the code (app/schemas.py, match_engine.py), not to the database.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from pgvector.sqlalchemy import Vector
from sqlalchemy import (JSON, Boolean, Date, DateTime, Float, ForeignKey, Index, Integer, Numeric, String, Text,
                        UniqueConstraint, func)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

MONEY = Numeric(14, 2)
JSONB_ = JSON().with_variant(JSONB(), "postgresql")


class Base(DeclarativeBase):
    pass


# ---------- master data ----------

class Supplier(Base):
    __tablename__ = "suppliers"
    code: Mapped[str] = mapped_column(String(20), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    gstin: Mapped[str] = mapped_column(String(15), unique=True)
    state_code: Mapped[str] = mapped_column(String(2))
    email: Mapped[str] = mapped_column(String(200))
    address: Mapped[str] = mapped_column(Text)
    uses_einvoice: Mapped[bool] = mapped_column(Boolean)
    price_tolerance_pct: Mapped[Decimal] = mapped_column(Numeric(5, 2))


class Product(Base):
    __tablename__ = "products"
    sku: Mapped[str] = mapped_column(String(20), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    hsn: Mapped[str] = mapped_column(String(8))
    gst_rate: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    units_per_carton: Mapped[int] = mapped_column(Integer)
    carton_weight_kg: Mapped[Decimal] = mapped_column(Numeric(8, 2))
    base_price: Mapped[Decimal] = mapped_column(MONEY)
    requires_coa: Mapped[bool] = mapped_column(Boolean)


class PurchaseOrder(Base):
    __tablename__ = "purchase_orders"
    po_number: Mapped[str] = mapped_column(String(30), primary_key=True)
    supplier_code: Mapped[str] = mapped_column(ForeignKey("suppliers.code"))
    order_date: Mapped[date] = mapped_column(Date)
    lines: Mapped[list] = mapped_column(JSONB_)  # [{sku, qty_cartons, price_per_carton}]


class GoodsReceipt(Base):
    __tablename__ = "goods_receipts"
    grn_number: Mapped[str] = mapped_column(String(30), primary_key=True)
    po_number: Mapped[str] = mapped_column(ForeignKey("purchase_orders.po_number"), index=True)
    received_date: Mapped[date] = mapped_column(Date)
    vehicle_no: Mapped[str] = mapped_column(String(20))
    lines: Mapped[list] = mapped_column(JSONB_)  # [{sku, qty_cartons, batch_no}]


class PastResolution(Base):
    """How earlier problems were settled. `embedding` (pgvector) finds the cases most like a new one."""
    __tablename__ = "past_resolutions"
    __table_args__ = (Index("ix_past_resolutions_embedding", "embedding", postgresql_using="hnsw",
                            postgresql_ops={"embedding": "vector_cosine_ops"}),)  # made in migration 0005
    id: Mapped[int] = mapped_column(primary_key=True)
    supplier_gstin: Mapped[str] = mapped_column(String(15), index=True)
    issue_codes: Mapped[list] = mapped_column(JSONB_)
    summary: Mapped[str] = mapped_column(Text)
    resolution: Mapped[str] = mapped_column(Text)
    debit_note_amount: Mapped[Decimal] = mapped_column(MONEY)
    days_ago: Mapped[int] = mapped_column(Integer)
    # The summary as a vector (settings.embedding_model); filled the first time it is needed
    embedding: Mapped[list[float] | None] = mapped_column(Vector(1536), nullable=True)


# ---------- what the pipeline found ----------

class File(Base):
    __tablename__ = "files"
    id: Mapped[int] = mapped_column(primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), unique=True)  # the fingerprint: same bytes, one row
    name: Mapped[str] = mapped_column(String(300))
    format: Mapped[str] = mapped_column(String(30))
    suspicious_lines: Mapped[list] = mapped_column(JSONB_, default=list)  # removed by the guard
    repairs: Mapped[list] = mapped_column(JSONB_, default=list)  # segment repairs by code
    usage: Mapped[dict] = mapped_column(JSONB_, default=dict)  # model calls, tokens, cost for this file
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    documents: Mapped[list[Document]] = relationship(back_populates="file", cascade="all, delete-orphan")


class Pack(Base):
    __tablename__ = "packs"
    id: Mapped[int] = mapped_column(primary_key=True)
    po_number: Mapped[str | None] = mapped_column(String(30), index=True)
    supplier: Mapped[str] = mapped_column(String(200), default="")
    route: Mapped[str] = mapped_column(String(20))  # auto_approve | investigate | human_review | wait: the one that counts
    # The match engine's own route, and a fingerprint of what the pack is now (papers, codes,
    # money). `route` = match_route, made stricter by a finished investigation of this same fingerprint.
    match_route: Mapped[str] = mapped_column(String(20), default="")
    fingerprint: Mapped[str] = mapped_column(String(64), default="", index=True)
    codes: Mapped[list] = mapped_column(JSONB_, default=list)
    issues: Mapped[list] = mapped_column(JSONB_, default=list)  # [{code, severity, detail}]
    invoice_total: Mapped[Decimal] = mapped_column(MONEY, default=0)
    notes: Mapped[Decimal] = mapped_column(MONEY, default=0)  # supplier debit notes - credit notes
    billed: Mapped[Decimal] = mapped_column(MONEY, default=0)
    payable: Mapped[Decimal] = mapped_column(MONEY, default=0)
    debit_note: Mapped[Decimal] = mapped_column(MONEY, default=0)
    status: Mapped[str] = mapped_column(String(20), default="open")  # open until a person decides
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    documents: Mapped[list[Document]] = relationship(back_populates="pack")
    decisions: Mapped[list[Decision]] = relationship(back_populates="pack", order_by="Decision.id")
    investigations: Mapped[list[Investigation]] = relationship(back_populates="pack", order_by="Investigation.id",
                                                               cascade="all, delete-orphan")
    resolutions: Mapped[list[Resolution]] = relationship(order_by="Resolution.id", cascade="all, delete-orphan")


class Investigation(Base):
    """The agents' look at one pack: supervisor, reconciler, exception agent.

    One row per pack AS IT WAS (pack_id + fingerprint): if a paper arrives or the money changes, the
    fingerprint changes and the pack is investigated again; the old row stays as history.
    Claimed with a lease like a batch file: queued -> running -> done | failed.
    """
    __tablename__ = "investigations"
    __table_args__ = (UniqueConstraint("pack_id", "fingerprint"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    pack_id: Mapped[int] = mapped_column(ForeignKey("packs.id", ondelete="CASCADE"), index=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    priority: Mapped[str] = mapped_column(String(10), default="normal")  # which agent queue
    status: Mapped[str] = mapped_column(String(20), default="queued")  # queued | running | done | failed
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    match_route: Mapped[str] = mapped_column(String(20))  # what the match engine said
    proposed_route: Mapped[str] = mapped_column(String(20), default="")  # what the agents said
    route: Mapped[str] = mapped_column(String(20), default="")  # what code allowed (rules/routes.py)
    route_reason: Mapped[str] = mapped_column(Text, default="")
    # {"verdict": supervisor, "reconciler": report | None, "exception": finding | None, "notes": [...]}
    finding: Mapped[dict] = mapped_column(JSONB_, default=dict)
    error: Mapped[str] = mapped_column(Text, default="")
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    trace_id: Mapped[str] = mapped_column(String(32), default="", server_default="")  # the trace of its latest run
    pack: Mapped[Pack] = relationship(back_populates="investigations")


class Batch(Base):
    """One upload: the files someone sent together, with a priority.

    Its papers are grouped into packs ONCE, when every file of the batch has been read
    (not once per file), and its priority decides which queue its work goes to.
    """
    __tablename__ = "batches"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    priority: Mapped[str] = mapped_column(String(10), default="normal")  # urgent | normal | bulk
    created_by: Mapped[str] = mapped_column(String(100), default="")
    status: Mapped[str] = mapped_column(String(20), default="queued")  # queued | reading | grouping | done
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    regroup_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)  # how long the one rebuild took
    items: Mapped[list[BatchItem]] = relationship(back_populates="batch", order_by="BatchItem.id")


class BatchItem(Base):
    """One file of a batch. The bytes are already in storage (by fingerprint) when the row is
    made, so whoever reads it next (any Lambda) needs only this row."""
    __tablename__ = "batch_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("batches.id"), index=True)
    name: Mapped[str] = mapped_column(String(300))
    sha256: Mapped[str] = mapped_column(String(64))
    file_id: Mapped[int | None] = mapped_column(ForeignKey("files.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="queued")  # queued | reading | read | known | failed
    # The lease. A reader that starts on this file sets claimed_at; while the lease runs
    # (settings.task_time_limit_s) nobody else takes it. If that reader dies, the task comes back
    # from the queue later, the lease has run out, and the new reader takes over.
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # how many times a reader started
    # Since when the file waits for a reader (set when the batch is made, when a retry gives
    # the file back, and when the sweeper sends it again). The sweeper re-sends files waiting too long.
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    error: Mapped[str] = mapped_column(Text, default="")
    papers: Mapped[int] = mapped_column(Integer, default=0)
    usage: Mapped[dict] = mapped_column(JSONB_, default=dict)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    trace_id: Mapped[str] = mapped_column(String(32), default="", server_default="")  # the trace of its latest read
    batch: Mapped[Batch] = relationship(back_populates="items")


class LLMCache(Base):
    """Every model answer, by what was asked: never pay twice for the same question.

    key = SHA-256 of (model, instruction, form, content). A file read again after a crash asks
    the same questions, gets the answers from here, and costs nothing for the calls that had
    already finished before the crash.
    """
    __tablename__ = "llm_cache"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    model: Mapped[str] = mapped_column(String(100))
    answer: Mapped[dict] = mapped_column(JSONB_)  # the filled form
    usage: Mapped[dict] = mapped_column(JSONB_, default=dict)  # what the original call cost
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Decision(Base):
    """A person's decision on a pack. Rows are only ever added: the audit trail.

    `amount` is what was approved for payment at that moment (0 for a rejection), so a later
    change to the pack can never change what someone signed off.
    """
    __tablename__ = "decisions"
    id: Mapped[int] = mapped_column(primary_key=True)
    pack_id: Mapped[int] = mapped_column(ForeignKey("packs.id"), index=True)
    decision: Mapped[str] = mapped_column(String(20))  # approve | reject
    amount: Mapped[Decimal] = mapped_column(MONEY)
    route_at_decision: Mapped[str] = mapped_column(String(20))
    codes_at_decision: Mapped[list] = mapped_column(JSONB_, default=list)
    decided_by: Mapped[str] = mapped_column(String(100))
    note: Mapped[str] = mapped_column(Text, default="")
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    pack: Mapped[Pack] = relationship(back_populates="decisions")


class Document(Base):
    __tablename__ = "documents"
    id: Mapped[int] = mapped_column(primary_key=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("files.id", ondelete="CASCADE"), index=True)
    pack_id: Mapped[int | None] = mapped_column(ForeignKey("packs.id", ondelete="SET NULL"), index=True)
    doc_type: Mapped[str] = mapped_column(String(30))
    page_from: Mapped[int] = mapped_column(Integer)
    page_to: Mapped[int] = mapped_column(Integer)
    fields: Mapped[dict] = mapped_column(JSONB_)  # the form, normalised and checked
    first_reading: Mapped[dict] = mapped_column(JSONB_)  # what the first model (or code) read, as printed
    read_by: Mapped[str] = mapped_column(String(30))  # code | model | model (re-read)
    problems: Mapped[list] = mapped_column(JSONB_, default=list)
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False)
    # None is stored as SQL NULL (not JSON 'null'), so "WHERE escalated IS NOT NULL" finds the re-reads
    escalated: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql"), nullable=True)
    # How sure the kept reading's model was (None: read by code), and the fields it could not read clearly.
    # Below READING_CONFIDENCE_MIN the pack goes to a person (match engine: LOW_CONFIDENCE).
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    unclear_fields: Mapped[list] = mapped_column(JSONB_, default=list, server_default="[]")
    file: Mapped[File] = relationship(back_populates="documents")
    pack: Mapped[Pack | None] = relationship(back_populates="documents")
    # Every reading of this paper, oldest first (first reading, re-read; later prompt versions).
    extractions: Mapped[list[Extraction]] = relationship(back_populates="document", cascade="all, delete-orphan",
                                                         order_by="Extraction.id")


class Extraction(Base):
    """One reading of one paper: who read it (a model, or code), with which version of the
    instruction, what it read, what the checks said, and whether code kept it.

    `documents.fields` stays the one answer the rest of the system uses; this table is its history.
    When a prompt or a model changes, new readings get a new row with the new version, and the old
    ones stay, so two versions can be compared on the same papers.
    """
    __tablename__ = "extractions"
    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(20))  # code | first | re-read
    model: Mapped[str] = mapped_column(String(100))  # the model that answered ("code" for government JSON)
    prompt_version: Mapped[str] = mapped_column(String(12), default="")  # agents.prompt_version
    fields: Mapped[dict] = mapped_column(JSONB_)  # as read, before normalising
    problems: Mapped[list] = mapped_column(JSONB_, default=list)  # what the checks found in this reading
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)  # what the model said (None: code)
    unclear_fields: Mapped[list] = mapped_column(JSONB_, default=list, server_default="[]")
    kept: Mapped[bool] = mapped_column(Boolean)  # is this the reading documents.fields came from?
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    document: Mapped[Document] = relationship(back_populates="extractions")


class LLMCall(Base):
    """The cost ledger: one row per real API call to a model, paid or failed.

    Written by CostLedgerMiddleware around the call itself, so retries, fallbacks and calls whose
    file was never saved (a crash) are all here. Answers from llm_cache cost nothing and make no row.
    No foreign keys: a row must outlive whatever it was for (a pack rebuilt, a batch cleaned up).
    """
    __tablename__ = "llm_calls"
    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    agent: Mapped[str] = mapped_column(String(40), index=True)  # classifier | extractor | ...
    model: Mapped[str] = mapped_column(String(100))
    ok: Mapped[bool] = mapped_column(Boolean)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    cost: Mapped[Decimal] = mapped_column(Numeric(12, 6), default=0)  # US$, as reported by OpenRouter
    ms: Mapped[int] = mapped_column(Integer, default=0)  # how long the call took
    waited_ms: Mapped[int] = mapped_column(Integer, default=0)  # how long it waited for the rate limiter
    error: Mapped[str] = mapped_column(Text, default="")
    batch_item_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    file_sha256: Mapped[str] = mapped_column(String(64), default="", index=True)
    pack_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)  # investigations


class User(Base):
    """Who may decide. The API looks the role up here; it never trusts a role sent by the
    browser. Limits per role are plain code: app/rules/authority.py. (There is no real sign-in yet.)"""
    __tablename__ = "users"
    name: Mapped[str] = mapped_column(String(100), primary_key=True)  # what the screen sends as X-User
    display: Mapped[str] = mapped_column(String(100))
    role: Mapped[str] = mapped_column(String(30))  # ap_executive | finance_manager


class Resolution(Base):
    """The resolver agent's work on one pack: it proposes a fix and drafts a supplier email,
    and each of those WAITS for a person. The agent's own state lives in LangGraph's checkpoint tables
    under `thread_id`; this row is what the screen and the Lambdas need.

      queued -> running -> waiting (for a person) -> resuming -> running -> ... -> done
      also: failed, superseded (a person decided the pack directly)
    """
    __tablename__ = "resolutions"
    __table_args__ = (UniqueConstraint("pack_id", "fingerprint"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    pack_id: Mapped[int] = mapped_column(ForeignKey("packs.id", ondelete="CASCADE"), index=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    thread_id: Mapped[str] = mapped_column(String(100), unique=True)  # the checkpoint's key
    priority: Mapped[str] = mapped_column(String(10), default="normal")
    status: Mapped[str] = mapped_column(String(20), default="queued")
    pending: Mapped[list] = mapped_column(JSONB_, default=list)  # the actions waiting: [{name, args, description}]
    resume: Mapped[dict | None] = mapped_column(JSONB_, nullable=True)  # the person's answer, until the agent took it
    history: Mapped[list] = mapped_column(JSONB_, default=list)  # every action and what a person decided
    summary: Mapped[str] = mapped_column(Text, default="")  # the agent's last words
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    error: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    trace_ids: Mapped[list] = mapped_column(JSONB_, default=list, server_default="[]")  # one trace per run (start, each resume)


class EmailOutbox(Base):
    """Supplier emails a person approved. Nothing is sent from here in the demo: the outbox
    is the hand-over point to a mail system. The idempotency key (pack, case, text) means the same
    email is put here once, even if the agent's approved step runs twice after a crash."""
    __tablename__ = "email_outbox"
    id: Mapped[int] = mapped_column(primary_key=True)
    pack_id: Mapped[int] = mapped_column(Integer, index=True)  # no foreign key: an email outlives a rebuilt pack
    resolution_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    to_address: Mapped[str] = mapped_column(String(200))  # from master data, never from the agent
    subject: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text)
    approved_by: Mapped[str] = mapped_column(String(100))
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Export(Base):
    """One export to the ERP: who ran it, when, and the file it produced. Kept as text here
    (a CSV is small); the files could move to S3 later."""
    __tablename__ = "exports"
    id: Mapped[int] = mapped_column(primary_key=True)
    created_by: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    rows: Mapped[int] = mapped_column(Integer, default=0)
    total: Mapped[Decimal] = mapped_column(MONEY, default=0)
    filename: Mapped[str] = mapped_column(String(100))
    sha256: Mapped[str] = mapped_column(String(64))  # of the file, so a copy in the ERP can be checked
    content: Mapped[str] = mapped_column(Text)
    records: Mapped[list[ExportRecord]] = relationship(back_populates="export", order_by="ExportRecord.id")


class ExportRecord(Base):
    """One invoice sent to the ERP. UNIQUE (supplier_gstin, invoice_key): an invoice can be
    exported once, ever: a second export, two exports at once, or the same invoice approved again in
    another shipment all meet this constraint. UNIQUE decision_id: one row per approval."""
    __tablename__ = "export_records"
    __table_args__ = (UniqueConstraint("supplier_gstin", "invoice_key"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    export_id: Mapped[int] = mapped_column(ForeignKey("exports.id"), index=True)
    decision_id: Mapped[int] = mapped_column(ForeignKey("decisions.id"), unique=True)
    pack_id: Mapped[int] = mapped_column(Integer, index=True)
    supplier_gstin: Mapped[str] = mapped_column(String(15))
    invoice_key: Mapped[str] = mapped_column(String(60))  # normalize.invoice_key: one spelling per invoice
    invoice_number: Mapped[str] = mapped_column(String(60))  # as printed
    amount: Mapped[Decimal] = mapped_column(MONEY)  # what the person approved (decisions.amount)
    debit_note: Mapped[Decimal] = mapped_column(MONEY, default=0)
    export: Mapped[Export] = relationship(back_populates="records")


class AuditEvent(Base):
    """The audit log. One row for everything a person (or `system`) did or TRIED to do that
    matters to money or to a supplier: uploads, decisions, answers to an agent, exports, emails, the
    route code chose after an investigation. Refused attempts are rows too (outcome `refused`, with
    the reason), so "who tried to approve ₹17 lakh and was stopped?" has an answer.

    Append-only: a trigger (migration 0008) refuses UPDATE and DELETE on this table, so not even a bug
    in our own code can rewrite history. `request_id` links a row to the log lines of the same request.
    """
    __tablename__ = "audit_events"
    __table_args__ = (Index("ix_audit_events_object", "object_type", "object_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    actor: Mapped[str] = mapped_column(String(100))  # a user name, or "system"
    actor_role: Mapped[str] = mapped_column(String(40), default="")  # the role at that moment ("" if unknown)
    action: Mapped[str] = mapped_column(String(60), index=True)  # e.g. pack.approve, export.create
    outcome: Mapped[str] = mapped_column(String(10), index=True)  # done | refused
    reason: Mapped[str] = mapped_column(Text, default="")  # why refused, or the person's note
    object_type: Mapped[str] = mapped_column(String(30))  # pack | resolution | export | batch | email
    object_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pack_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)  # to list a shipment's history
    details: Mapped[dict] = mapped_column(JSONB_, default=dict)  # amounts, codes, routes: what it was about
    request_id: Mapped[str] = mapped_column(String(40), default="")  # the API request (or task) it came from
