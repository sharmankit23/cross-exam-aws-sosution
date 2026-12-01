"""The CrossExam API.

  GET  /health                     the service is up and reaches the database
  POST /batches                    upload papers as one batch (name, priority): 202 at once, Lambdas read
  GET  /batches                    the batches, newest first, with progress counts
  GET  /batches/{id}               one batch: every file and what happened to it
  GET  /files/{id}/original        the original file, as received
  GET  /packs                      the shipments (filter: ?route=… &status=…)
  GET  /packs/{id}                 one shipment: issues, money, papers, decisions
  POST /packs/{id}/decision        a person approves or rejects it (header X-User)
  GET  /documents/{id}             one paper: the form as read and as checked
  POST /packs/{id}/investigate     the agents investigate this pack now
  POST /packs/{id}/resolve         the resolver agent proposes a fix and an email
  POST /resolutions/{id}/answer    a person approves / edits / rejects what the agent proposed
  GET  /users                      who may decide, and up to how much
  GET  /outbox                     supplier emails a person approved
  GET  /exports/ready              approvals not exported yet
  POST /exports                    export them to the ERP file, each invoice once (finance manager)
  GET  /exports, /exports/{id}/file  past exports and their CSV
  GET  /stats                      counts, money, reading cost, the cost ledger
  GET  /audit                      who did or tried to do what, refusals included
  GET  /ops                        is it stuck or busy? per pool: waiting, flow, oldest
  GET  /livez, /readyz             health: the process answers / it reaches PostgreSQL and the queue

Every request is logged as one JSON line with its request_id (also sent back as the
X-Request-ID header), and every line written while serving it carries that id.

Money is sent as a string ("1233582.00"), never a JSON number: a JSON number is a float in
most clients, and a float is not exact. Interactive docs: /docs

POST /batches answers at once: the reading and the grouping happen in Lambdas, fed by SQS.
"""

from __future__ import annotations

import mimetypes
import time
import uuid
from urllib.parse import quote

from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from typing import Literal

from fastapi import Depends, FastAPI, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from app.config import settings, xray_trace_id
from app.db.models import (AuditEvent, Batch, Decision, Document, EmailOutbox, Export, File, Investigation, LLMCall,
                           Pack, User)
from app.db.seed import seed
from app.db.session import init_db, session
from app.ingestion.storage import storage
from app.observability import logging as obs
from app.observability import metrics, tracing
from app.observability.system import snapshot
from app.services.decisions import DecisionError, decide
from app.services.pipeline import PRIORITIES, create_batch, low_confidence
from app.rules.authority import LIMITS
from app.services.export import ExportError, export as run_export, ready as export_ready
from app.services.resolutions import answer, request_resolution
from app.workers import queue
from app.workers.jobs import enqueue_batch, enqueue_investigations

MAX_UPLOAD_BYTES = settings.max_upload_mb * 1024 * 1024  # a supplier paper, not a video
obs.configure()  # JSON lines; uvicorn's own lines too
metrics.setup()  # push this process's numbers to the collector
tracing.setup()  # FastAPI then traces each request itself; a task it sends links back to it
log = obs.get_logger("app.api")
QUIET_PATHS = {"/health", "/livez", "/readyz"}  # polled every few seconds by Docker / the load balancer: debug


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()  # create what is missing; safe on every start
    with session() as s:
        seed(s)
    yield


# FastAPI's own OpenTelemetry support records each request as the standard metric
# http.server.request.duration, by route TEMPLATE (/packs/{pack_id}, never /packs/4) and status code.
# Health checks are polled every few seconds by Docker and the load balancer: left out.
app = FastAPI(title="CrossExam API", version="9", lifespan=lifespan,
              telemetry={"exclude": lambda scope: scope.get("path") in QUIET_PATHS})


@app.middleware("http")
async def request_context(request: Request, call_next):
    """A request_id for every request (the caller's X-Request-ID, or a new one), bound for every
    line written while serving it, sent back in X-Request-ID, and one line when it ends."""
    obs.clear()
    rid = (request.headers.get("x-request-id") or uuid.uuid4().hex[:16])[:40]
    obs.bind(request_id=rid, user=request.headers.get("x-user") or None, method=request.method,
             path=request.url.path)
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        log.exception("request failed", ms=round((time.perf_counter() - started) * 1000))
        raise
    # Health checks are quiet while they pass; a failing one is a warning like any other failure.
    level = (log.warning if response.status_code >= 500 else
             log.debug if request.url.path in QUIET_PATHS and response.status_code < 400 else log.info)
    level("request", status=response.status_code, ms=round((time.perf_counter() - started) * 1000))
    response.headers["X-Request-ID"] = rid
    return response


def db() -> Iterator[Session]:
    with session() as s:
        yield s


# ---------- response shapes ----------

class DocumentOut(BaseModel):
    id: int
    file_id: int
    file: str
    doc_type: str
    pages: list[int]
    read_by: str
    needs_review: bool
    problems: list[str]
    fields: dict
    confidence: float | None = None  # how sure the reading's model was (None: read by code)
    unclear_fields: list[str] = []
    low_confidence: bool = False  # below READING_CONFIDENCE_MIN: the pack goes to a person


class ExtractionOut(BaseModel):
    kind: str  # code | first | re-read
    model: str
    prompt_version: str
    fields: dict
    problems: list[str]
    confidence: float | None = None
    unclear_fields: list[str] = []
    kept: bool
    created_at: datetime


class DocumentDetail(DocumentOut):
    first_reading: dict
    escalated: dict | None
    extractions: list[ExtractionOut] = []  # every reading of this paper, oldest first


class DecisionOut(BaseModel):
    id: int
    decision: str
    amount: Decimal
    route_at_decision: str
    codes_at_decision: list[str]
    decided_by: str
    note: str
    decided_at: datetime


class PackSummary(BaseModel):
    id: int
    po_number: str | None
    supplier: str
    route: str  # the route that counts: the match engine's, made stricter by an investigation
    match_route: str
    status: str
    codes: list[str]
    papers: int
    billed: Decimal
    payable: Decimal
    debit_note: Decimal


class InvestigationOut(BaseModel):
    id: int
    status: str  # queued | running | done | failed | stale
    current: bool  # about the pack as it is now (same fingerprint)?
    attempts: int
    match_route: str
    proposed_route: str  # what the agents proposed
    route: str  # what code allowed
    route_reason: str
    finding: dict
    error: str
    cost_usd: Decimal  # from the cost ledger: every call made for this pack
    queued_at: datetime
    finished_at: datetime | None
    trace_url: str | None = None  # the agents' run, step by step (X-Ray)


class ResolutionOut(BaseModel):
    id: int
    status: str  # queued | running | waiting | resuming | done | failed | superseded
    current: bool
    pending: list[dict]  # [{name, args, description}]: waiting for a person, answered all together
    history: list[dict]  # [{action, proposed, args, decision, message, by, at}]
    summary: str
    error: str
    attempts: int
    trace_urls: list[str] = []  # one per run (the first proposal, each resume after a person answered)


class EmailOut(BaseModel):
    id: int
    to_address: str
    subject: str
    body: str
    approved_by: str
    created_at: datetime


class UserOut(BaseModel):
    name: str
    display: str
    role: str
    approve_limit: Decimal | None  # None: any amount


class AuditOut(BaseModel):
    id: int
    at: datetime
    actor: str
    actor_role: str
    action: str
    outcome: str  # done | refused
    reason: str
    object_type: str
    object_id: int | None
    pack_id: int | None
    details: dict
    request_id: str


class AnswerIn(BaseModel):
    answers: list[dict]  # one per waiting action: {"type": "approve"} | {"type": "edit", "args": {...}} | {"type": "reject", "message": "..."}


class PackDetail(PackSummary):
    invoice_total: Decimal
    notes: Decimal
    issues: list[dict]
    documents: list[DocumentOut]
    decisions: list[DecisionOut]
    investigation: InvestigationOut | None = None  # the latest one
    resolution: ResolutionOut | None = None  # the agent's proposals, waiting for a person
    emails: list[EmailOut] = []  # supplier emails a person approved (the outbox)
    audit: list[AuditOut] = []  # everything done or refused on this shipment, oldest first


class BatchItemOut(BaseModel):
    id: int
    name: str
    status: str
    file_id: int | None
    papers: int
    model_calls: int
    cost_usd: float
    cache_hits: int  # model answers taken from llm_cache instead of a new call
    attempts: int  # how many times a reader started on this file (2+ after a crash or retry)
    error: str
    trace_url: str | None = None  # its latest read, step by step (X-Ray)


class BatchOut(BaseModel):
    id: int
    name: str
    priority: str
    created_by: str
    status: str
    created_at: datetime
    finished_at: datetime | None
    regroup_ms: int | None
    counts: dict[str, int]  # items per status: queued, reading, read, known, failed
    model_calls: int
    cost_usd: float


class BatchDetail(BatchOut):
    items: list[BatchItemOut]


class DecisionIn(BaseModel):
    decision: Literal["approve", "reject"]
    note: str = ""


def _batch(b: Batch) -> dict:
    counts = {k: 0 for k in ("queued", "reading", "read", "known", "failed")}
    for i in b.items:
        counts[i.status] = counts.get(i.status, 0) + 1
    return dict(id=b.id, name=b.name, priority=b.priority, created_by=b.created_by, status=b.status,
                created_at=b.created_at, finished_at=b.finished_at, regroup_ms=b.regroup_ms, counts=counts,
                model_calls=sum(i.usage.get("calls", 0) for i in b.items),
                cost_usd=round(sum(i.usage.get("cost", 0.0) for i in b.items), 6))


def _item(i) -> BatchItemOut:
    return BatchItemOut(id=i.id, name=i.name, status=i.status, file_id=i.file_id, papers=i.papers,
                        model_calls=i.usage.get("calls", 0), cost_usd=round(i.usage.get("cost", 0.0), 6),
                        cache_hits=i.usage.get("cache_hits", 0), attempts=i.attempts, error=i.error,
                        trace_url=_trace_url(i.trace_id))


def _trace_url(trace_id: str) -> str | None:
    """From a row to its trace (settings.trace_url; none for rows without a trace)."""
    if not (trace_id and settings.trace_url):
        return None
    return settings.trace_url.format(trace_id=trace_id, xray_trace_id=xray_trace_id(trace_id))  # X-Ray's form too


def _read_uploads(files: list[UploadFile]) -> list[tuple[str, bytes]]:
    uploads = []
    for f in files:
        data = f.file.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, f"{f.filename}: larger than {settings.max_upload_mb} MB")
        uploads.append((f.filename or "upload", data))
    return uploads


def _doc(d: Document) -> DocumentOut:
    return DocumentOut(id=d.id, file_id=d.file_id, file=d.file.name, doc_type=d.doc_type, pages=[d.page_from, d.page_to],
                       read_by=d.read_by, needs_review=d.needs_review, problems=d.problems, fields=d.fields,
                       confidence=d.confidence, unclear_fields=d.unclear_fields,
                       low_confidence=low_confidence(d.confidence))


def _summary(p: Pack) -> dict:
    return dict(id=p.id, po_number=p.po_number, supplier=p.supplier, route=p.route, match_route=p.match_route,
                status=p.status, codes=p.codes,
                papers=len(p.documents), billed=p.billed, payable=p.payable, debit_note=p.debit_note)


def _refused(e: DecisionError) -> HTTPException:
    return HTTPException(403 if e.forbidden else 409 if e.conflict else 422, str(e))


def _pack_or_404(s: Session, pack_id: int) -> Pack:
    pack = s.get(Pack, pack_id)
    if pack is None:
        raise HTTPException(404, f"no pack {pack_id}")
    return pack


# ---------- endpoints ----------

@app.get("/health")
def health(s: Session = Depends(db)) -> dict:
    s.execute(text("select 1"))
    return {"status": "ok", "database": "ok"}


@app.get("/livez")
def livez() -> dict:
    """The process answers. Nothing else is checked, on purpose: if the database is down,
    restarting the API does not bring it back, so a liveness check must not fail for that."""
    return {"status": "ok"}


@app.get("/readyz")
def readyz(response: Response) -> dict:
    """Can this API do its work: reach PostgreSQL and the queue (SQS
    AWS)? 503 if not. A load balancer sends requests only to ready copies."""
    checks = {}
    try:
        with session() as s:
            s.execute(text("select 1"))
        checks["database"] = "ok"
    except Exception as e:  # noqa: BLE001
        checks["database"] = f"{type(e).__name__}"
    try:
        queue.backend().ping()
        checks["queue"] = "ok"
    except Exception as e:  # noqa: BLE001
        checks["queue"] = f"{type(e).__name__}"
    ready = all(v == "ok" for v in checks.values())
    response.status_code = 200 if ready else 503
    return {"status": "ready" if ready else "not ready", **checks}


@app.get("/ops")
def ops(s: Session = Depends(db)) -> dict:
    """Is it stuck or busy? Per pool: work waiting, finished in the last 5 minutes, the
    oldest waiting, and a verdict. Work waiting for a person is reported apart."""
    try:
        return snapshot(s, queue.backend())
    except queue.QueueUnavailable:
        return {**snapshot(s, None), "queue": "unreachable: queue lengths unknown"}


@app.post("/batches", response_model=BatchDetail, status_code=202)
def new_batch(files: list[UploadFile], name: str = Form(""), priority: str = Form("normal"),
              x_user: str = Header(""), s: Session = Depends(db)) -> BatchDetail:
    """Upload papers as one batch. Answers at once (202 Accepted): the files are stored and queued,
    and the reader Lambdas read them; the packs are rebuilt once the last file is read.
    Follow progress with GET /batches/{id}."""
    if priority not in PRIORITIES:
        raise HTTPException(422, f"priority must be one of {', '.join(PRIORITIES)}")
    batch = create_batch(s, name, priority, x_user, _read_uploads(files))
    enqueue_batch(batch)
    return BatchDetail(**_batch(batch), items=[_item(i) for i in batch.items])


@app.get("/batches", response_model=list[BatchOut])
def batches(s: Session = Depends(db)) -> list[dict]:
    return [_batch(b) for b in s.scalars(select(Batch).order_by(Batch.id.desc()).limit(100))]


@app.get("/batches/{batch_id}", response_model=BatchDetail)
def batch(batch_id: int, s: Session = Depends(db)) -> BatchDetail:
    b = s.get(Batch, batch_id)
    if b is None:
        raise HTTPException(404, f"no batch {batch_id}")
    return BatchDetail(**_batch(b), items=[_item(i) for i in b.items])


@app.get("/files/{file_id}/original")
def original(file_id: int, s: Session = Depends(db)) -> Response:
    f = s.get(File, file_id)
    data = storage.get(f.sha256, f.name) if f else None  # bytes, from the folder or from S3
    if data is None:
        raise HTTPException(404, "no such file, or its original was not kept (re-upload it)")
    # "inline": the browser shows a PDF or photo in the screen instead of downloading it. The name is
    # sent percent-encoded (RFC 5987), so a supplier's file name in any script survives the header.
    media_type = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
    return Response(data, media_type=media_type,
                    headers={"Content-Disposition": f"inline; filename*=utf-8''{quote(f.name)}"})


@app.get("/packs", response_model=list[PackSummary])
def packs(route: str | None = Query(None), status: str | None = Query(None), s: Session = Depends(db)) -> list[dict]:
    q = select(Pack).order_by(Pack.po_number, Pack.id)
    if route:
        q = q.where(Pack.route == route)
    if status:
        q = q.where(Pack.status == status)
    return [_summary(p) for p in s.scalars(q)]


@app.get("/packs/{pack_id}", response_model=PackDetail)
def pack(pack_id: int, s: Session = Depends(db)) -> PackDetail:
    p = _pack_or_404(s, pack_id)
    return PackDetail(**_summary(p), invoice_total=p.invoice_total, notes=p.notes, issues=p.issues,
                      documents=[_doc(d) for d in sorted(p.documents, key=lambda d: d.id)],
                      decisions=[DecisionOut.model_validate(d, from_attributes=True) for d in p.decisions],
                      investigation=_investigation(s, p), resolution=_resolution(p),
                      emails=[EmailOut.model_validate(e, from_attributes=True) for e in
                              s.scalars(select(EmailOutbox).where(EmailOutbox.pack_id == p.id).order_by(EmailOutbox.id))],
                      audit=[AuditOut.model_validate(a, from_attributes=True) for a in
                             s.scalars(select(AuditEvent).where(AuditEvent.pack_id == p.id).order_by(AuditEvent.id))])


@app.get("/audit", response_model=list[AuditOut])
def audit_log(outcome: str | None = Query(None, description="done | refused"),
              action: str | None = Query(None, description="e.g. pack.approve, export.create"),
              actor: str | None = Query(None), pack_id: int | None = Query(None),
              limit: int = Query(100, ge=1, le=1000), s: Session = Depends(db)) -> list[AuditOut]:
    """The audit log, newest first. E.g. /audit?outcome=refused: every attempt that was stopped."""
    q = select(AuditEvent).order_by(AuditEvent.id.desc()).limit(limit)
    for column, value in ((AuditEvent.outcome, outcome), (AuditEvent.action, action), (AuditEvent.actor, actor),
                          (AuditEvent.pack_id, pack_id)):
        if value is not None:
            q = q.where(column == value)
    return [AuditOut.model_validate(a, from_attributes=True) for a in s.scalars(q)]


def _resolution(p: Pack) -> ResolutionOut | None:
    r = p.resolutions[-1] if p.resolutions else None
    if r is None:
        return None
    return ResolutionOut(id=r.id, status=r.status, current=r.fingerprint == p.fingerprint, pending=r.pending,
                         history=r.history, summary=r.summary, error=r.error, attempts=r.attempts,
                         trace_urls=[u for u in map(_trace_url, r.trace_ids) if u])


@app.post("/packs/{pack_id}/resolve", response_model=ResolutionOut, status_code=202)
def resolve(pack_id: int, s: Session = Depends(db)) -> ResolutionOut:
    """Ask the resolver agent for a proposal (after the pack's investigation is done)."""
    p = _pack_or_404(s, pack_id)
    res_id = request_resolution(s, p)
    if res_id is None and not p.resolutions:
        raise HTTPException(409, f"pack {pack_id} needs a finished investigation of what it is now, and to be open")
    if res_id:
        queue.send("resolve_pack", res_id, "normal")
    s.refresh(p)
    return _resolution(p)


@app.post("/resolutions/{res_id}/answer", response_model=ResolutionOut)
def answer_resolution(res_id: int, body: AnswerIn, x_user: str = Header(""), s: Session = Depends(db)) -> ResolutionOut:
    """A person approves / edits / rejects every action the agent is waiting on. Approving a
    proposed payment IS the pack's decision (role limits: 403). Then the agent is resumed."""
    try:
        res = answer(s, res_id, x_user, body.answers)
    except DecisionError as e:
        raise _refused(e) from e
    queue.send("resolve_pack", res.id, res.priority)
    return _resolution(s.get(Pack, res.pack_id))


class ExportLineOut(BaseModel):
    decision_id: int
    pack_id: int
    po_number: str | None
    supplier: str
    invoice_number: str
    amount: Decimal
    approved_by: str
    held: str  # empty: it goes in the next export; otherwise why not


class ExportOut(BaseModel):
    id: int
    created_by: str
    created_at: datetime
    rows: int
    total: Decimal
    filename: str
    sha256: str


class ExportResult(BaseModel):
    export: ExportOut | None  # None: nothing was ready
    lines: list[ExportLineOut]


def _line(ln) -> ExportLineOut:
    return ExportLineOut(decision_id=ln.decision.id, pack_id=ln.pack.id, po_number=ln.pack.po_number,
                         supplier=ln.pack.supplier, invoice_number=ln.invoice_number, amount=ln.decision.amount,
                         approved_by=ln.decision.decided_by, held=ln.held)


@app.get("/exports/ready", response_model=list[ExportLineOut])
def exports_ready(s: Session = Depends(db)) -> list[ExportLineOut]:
    """Approvals not exported yet, and why any of them would be held back."""
    return [_line(ln) for ln in export_ready(s)]


@app.post("/exports", response_model=ExportResult, status_code=201)
def export_now(response: Response, x_user: str = Header(""), s: Session = Depends(db)) -> ExportResult:
    """Send every ready approval to the ERP file, each invoice exactly once (finance manager only: 403).
    Plain code: there is no agent tool for this."""
    try:
        exp, lines = run_export(s, x_user)
    except ExportError as e:
        raise HTTPException(403 if e.forbidden else 409, str(e)) from e
    if exp is None:
        response.status_code = 200  # nothing was ready: no export was created
    return ExportResult(export=ExportOut.model_validate(exp, from_attributes=True) if exp else None,
                        lines=[_line(ln) for ln in lines])


@app.get("/exports", response_model=list[ExportOut])
def exports(s: Session = Depends(db)) -> list[ExportOut]:
    return [ExportOut.model_validate(e, from_attributes=True)
            for e in s.scalars(select(Export).order_by(Export.id.desc()).limit(100))]


@app.get("/exports/{export_id}/file")
def export_file(export_id: int, s: Session = Depends(db)) -> Response:
    """The CSV exactly as it was produced (its SHA-256 is in GET /exports)."""
    exp = s.get(Export, export_id)
    if exp is None:
        raise HTTPException(404, f"no export {export_id}")
    return Response(exp.content, media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{exp.filename}"'})


@app.get("/users", response_model=list[UserOut])
def users(s: Session = Depends(db)) -> list[UserOut]:
    """Who may decide, and up to how much."""
    # not `system`: nobody decides as the automatic approval
    return [UserOut(name=u.name, display=u.display, role=u.role, approve_limit=LIMITS.get(u.role))
            for u in s.scalars(select(User).where(User.role != "system").order_by(User.name))]


@app.get("/outbox", response_model=list[EmailOut])
def outbox(s: Session = Depends(db)) -> list[EmailOut]:
    """Every supplier email a person approved, newest first."""
    return [EmailOut.model_validate(e, from_attributes=True)
            for e in s.scalars(select(EmailOutbox).order_by(EmailOutbox.id.desc()).limit(200))]


def _investigation(s: Session, p: Pack) -> InvestigationOut | None:
    inv = p.investigations[-1] if p.investigations else None
    if inv is None:
        return None
    cost = s.scalar(select(func.coalesce(func.sum(LLMCall.cost), 0)).where(LLMCall.pack_id == p.id))
    return InvestigationOut(id=inv.id, status=inv.status, current=inv.fingerprint == p.fingerprint, attempts=inv.attempts,
                            match_route=inv.match_route, proposed_route=inv.proposed_route, route=inv.route,
                            route_reason=inv.route_reason, finding=inv.finding, error=inv.error,
                            cost_usd=Decimal(cost).quantize(Decimal("0.0001")), queued_at=inv.queued_at,
                            finished_at=inv.finished_at, trace_url=_trace_url(inv.trace_id))


@app.post("/packs/{pack_id}/investigate", response_model=InvestigationOut, status_code=202)
def investigate(pack_id: int, s: Session = Depends(db)) -> InvestigationOut:
    """Ask the agents to investigate this pack now (when AUTO_INVESTIGATE is off, or to see it
    happen). Only a pack the match engine sent to `investigate`; one investigation per pack as it is now.
    A FAILED one may be asked again (its cause, e.g. a tool outage, may be fixed): the same row goes back to
    queued, in one conditional update, so two clicks still send it once. A done one stays done."""
    from sqlalchemy.dialects.postgresql import insert

    p = _pack_or_404(s, pack_id)
    if p.status != "open" or p.match_route != "investigate":
        raise HTTPException(409, f"pack {pack_id} is {p.status}, route {p.match_route}: only open `investigate` packs")
    new = s.execute(insert(Investigation).values(pack_id=p.id, fingerprint=p.fingerprint, match_route=p.match_route)
                    .on_conflict_do_nothing(index_elements=["pack_id", "fingerprint"]).returning(Investigation.id)).first()
    if not new:
        new = s.execute(update(Investigation)
                        .where(Investigation.pack_id == p.id, Investigation.fingerprint == p.fingerprint,
                               Investigation.status == "failed")
                        .values(status="queued", error="", attempts=0, claimed_at=None, finished_at=None,
                                queued_at=func.now(), finding={}, proposed_route="", route="", route_reason="")
                        .returning(Investigation.id)).first()
    s.commit()
    if new:
        enqueue_investigations([new[0]], "normal")
    s.refresh(p)
    return _investigation(s, p)


@app.post("/packs/{pack_id}/decision", response_model=DecisionOut, status_code=201)
def decision(pack_id: int, body: DecisionIn, x_user: str = Header(""), s: Session = Depends(db)) -> DecisionOut:
    """Approve or reject a pack. Refused (409) if its state forbids it, (403) if this person's role may not
, (422) if a note or the user is missing."""
    p = _pack_or_404(s, pack_id)
    try:
        row = decide(s, p, body.decision, x_user, body.note)
    except DecisionError as e:
        raise _refused(e) from e
    return DecisionOut.model_validate(row, from_attributes=True)


@app.get("/documents/{doc_id}", response_model=DocumentDetail)
def document(doc_id: int, s: Session = Depends(db)) -> DocumentDetail:
    d = s.get(Document, doc_id)
    if d is None:
        raise HTTPException(404, f"no document {doc_id}")
    return DocumentDetail(**_doc(d).model_dump(), first_reading=d.first_reading, escalated=d.escalated,
                          extractions=[ExtractionOut.model_validate(e, from_attributes=True) for e in d.extractions])


@app.get("/numbers")
def numbers_view(hours: int = Query(720, ge=1, le=8760), s: Session = Depends(db)) -> dict:
    """The screen's Numbers view: what happened in the last `hours` (spend, decisions, papers read) and where
    things stand now (shipments, people waiting). app/services/numbers.py."""
    from app.services.numbers import numbers

    return numbers(s, hours)


@app.get("/stats")
def stats(s: Session = Depends(db)) -> dict:
    routes = dict(s.execute(select(Pack.route, func.count()).group_by(Pack.route)).all())
    statuses = dict(s.execute(select(Pack.status, func.count()).group_by(Pack.status)).all())
    money = s.execute(select(func.coalesce(func.sum(Pack.billed), 0), func.coalesce(func.sum(Pack.payable), 0),
                             func.coalesce(func.sum(Pack.debit_note), 0))).one()
    approved = s.scalar(select(func.coalesce(func.sum(Decision.amount), 0)).where(Decision.decision == "approve"))
    # Start from Decimal 0: with no files yet, sum() would return the int 0 (no .quantize)
    cost = sum((Decimal(str(u.get("cost", 0))) for u in s.scalars(select(File.usage))), Decimal("0"))
    return {
        "files": s.scalar(select(func.count()).select_from(File)),
        "papers": s.scalar(select(func.count()).select_from(Document)),
        "packs": sum(routes.values()),
        "by_route": routes,
        "by_status": statuses,
        "billed": str(money[0]), "payable": str(money[1]), "debit_notes": str(money[2]),
        "approved_for_payment": str(approved),
        "reading_cost_usd": str(cost.quantize(Decimal("0.0001"))),
        "ledger": _ledger(s),
        "ready_to_export": sum(1 for ln in export_ready(s) if not ln.held),
    }


def _ledger(s: Session) -> dict:
    """What the cost ledger (llm_calls) says: every real model call, by agent and model."""
    def rows(col):
        q = (select(col, func.count(), func.count().filter(LLMCall.ok.is_(False)), func.coalesce(func.sum(LLMCall.cost), 0),
                    func.coalesce(func.sum(LLMCall.waited_ms), 0)).group_by(col).order_by(col))
        return {k: {"calls": n, "failed": bad, "cost_usd": str(Decimal(c).quantize(Decimal("0.0001"))),
                    "waited_s": round(w / 1000, 1)} for k, n, bad, c, w in s.execute(q)}
    total = s.execute(select(func.count(), func.coalesce(func.sum(LLMCall.cost), 0))).one()
    return {"calls": total[0], "cost_usd": str(Decimal(total[1]).quantize(Decimal("0.0001"))),
            "by_agent": rows(LLMCall.agent), "by_model": rows(LLMCall.model)}
