"""The pipeline: read, split, check, group and match, with everything kept in the database.

  ingest(path)   fingerprint -> already in the database? skip (no model call)
                 else read -> classify + repair + extract -> normalise + check +
                 one re-read -> save the file and its papers in ONE transaction
  regroup()      group every paper not yet decided -> match each pack -> save packs

  A batch (one upload):
  create_batch()  store the bytes, one queued item per file           (fast: reads nothing)
  read_item(id)   read one file of it                                  (a reader Lambda)
  finish_batch()  once all are read: regroup ONCE for the whole batch  (an agent Lambda)

The API and the Lambdas (app/workers/jobs.py) call it; nothing here knows which.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.agents.agents import add_usage, classify, extract, extract_version, no_usage, repair_segments
from app.agents.ledger import tracking
from app.config import settings
from app.db.models import Batch, BatchItem, Document, Extraction, File, Investigation, Pack
from app.db.seed import master
from app.ingestion.readers import read
from app.ingestion.storage import key, storage
from app.llm import TRANSIENT_LLM_ERRORS, model_name
from app.rules import normalize, validation
from app.rules.match_engine import match
from app.rules.routes import after_investigation, stricter
from app.observability import tracing
from app.observability.logging import bind, get_logger
from app.schemas import FORMS
from app.services import audit
from app.services.grouping import group

log = get_logger(__name__)
REGROUP_LOCK = 4_042_001  # any fixed number: the name of the "one rebuild at a time" lock


# ---------- reading one file (no database here: pure work) ----------

def _problems(docs: list[dict]) -> list[list[str]]:
    cross = validation.cross_check(docs)
    return [validation.check(d["doc_type"], d["fields"]) + cross.get(i, []) for i, d in enumerate(docs)]


def low_confidence(confidence: float | None) -> bool:
    """Below the reading gate? A paper read by code (government JSON) has no confidence and never is."""
    return confidence is not None and confidence < settings.reading_confidence_min


def _look_again(problems: list[str], sure: dict | None) -> list[str]:
    """What the re-read is told to look at: the failed checks, and what the first reader was unsure of."""
    out = list(problems)
    if sure and low_confidence(sure["confidence"]):
        out.append("you were not sure of this reading" + (
            f"; in particular: {', '.join(sure['unclear_fields'])}" if sure["unclear_fields"] else ""))
    return out


def read_and_check(path: Path) -> tuple[dict, dict]:
    """Every paper in one file, read, normalised and checked: ({format, suspicious_lines, repairs, docs}, usage).

    A paper gets ONE re-read by the medium model when a check failed or the reader was unsure of it
    (confidence below READING_CONFIDENCE_MIN). Code keeps the reading with fewer failed checks; on a tie, the
    surer one. What is still wrong after that goes to a person (CHECK_FAILED, LOW_CONFIDENCE)."""
    usage = no_usage()
    r = read(path)
    docs: list[dict] = []
    repairs: list[str] = []
    if r.forms:  # government JSON: code, no model
        docs = [{"doc_type": t, "pages": [1, 1], "first": f.model_dump(), "read_by": "code", "sure": None,
                 "readings": [{"kind": "code", "model": "code", "prompt_version": "", "fields": f.model_dump()}]}
                for t, f in r.forms]
    else:
        segments, u = classify(r.pages, cached=True)
        add_usage(usage, u)
        segments, repairs = repair_segments(segments, len(r.pages))
        for s in segments:
            first, readings, sure = {}, [], None
            if s.doc_type in FORMS:
                form, sureness, u = extract(s.doc_type, r.pages[s.first_page - 1 : s.last_page], cached=True)
                add_usage(usage, u)
                first, sure = form.model_dump(), sureness.model_dump()
                readings = [{"kind": "first", "model": u["model"], "fields": first, **sure,
                             "prompt_version": extract_version(s.doc_type)}]
            docs.append({"doc_type": s.doc_type, "pages": [s.first_page, s.last_page], "first": first,
                         "read_by": "model", "sure": sure, "readings": readings})

    for d in docs:  # one spelling per value, then the checks
        d["fields"] = normalize.form(d["first"])
    for d, p in zip(docs, _problems(docs)):
        d["problems"], d["escalated"] = p, None
        for reading in d["readings"]:  # the history of each paper's readings
            reading.update(problems=p, kept=True)
    for i, d in enumerate(docs):  # one re-read by a stronger model: a check failed, or the reader was unsure
        look = _look_again(d["problems"], d["sure"])
        if not look or d["read_by"] != "model" or d["doc_type"] not in FORMS:
            continue
        form, sureness, u = extract(d["doc_type"], r.pages[d["pages"][0] - 1 : d["pages"][1]], tier="medium",
                                    problems=look, cached=True)
        add_usage(usage, u)
        candidate, sure = normalize.form(form.model_dump()), sureness.model_dump()
        after = _problems([*docs[:i], {**d, "fields": candidate}, *docs[i + 1 :]])[i]
        better = ((len(after), low_confidence(sure["confidence"]), -sure["confidence"])
                  < (len(d["problems"]), low_confidence(d["sure"]["confidence"]), -d["sure"]["confidence"]))
        d["escalated"] = {"model": model_name("medium"), "before": d["problems"], "after": after,
                          "confidence": {"before": d["sure"]["confidence"], "after": sure["confidence"]},
                          "kept": "re-read" if better else "first reading"}
        d["readings"].append({"kind": "re-read", "model": u["model"], "fields": form.model_dump(), "problems": after,
                              **sure, "prompt_version": extract_version(d["doc_type"], reread=True), "kept": better})
        if better:  # code decides which reading to keep
            d["readings"][0]["kept"] = False
            d.update(fields=candidate, read_by="model (re-read)", sure=sure)
    for d, p in zip(docs, _problems(docs)):
        d["problems"], d["needs_review"] = p, bool(p)
        d["confidence"] = d["sure"]["confidence"] if d["sure"] else None
        d["unclear_fields"] = d["sure"]["unclear_fields"] if d["sure"] else []

    return {"format": r.format, "suspicious_lines": r.suspicious_lines, "pii_masked": r.pii_masked,
            "repairs": repairs, "docs": docs}, usage


# ---------- the database ----------

def ingest(s: Session, path: Path) -> tuple[File, dict, bool]:
    """A file on disk: see ingest_bytes."""
    return ingest_bytes(s, path.name, path.read_bytes())


def ingest_bytes(s: Session, name: str, data: bytes) -> tuple[File, dict, bool]:
    """(the file's row, what reading it cost, True if it was already in the database).

    The original is kept in storage under its fingerprint (also for files already known, so
    older rows get their original back the next time the file is seen).
    """
    sha = hashlib.sha256(data).hexdigest()
    storage.put(sha, name, data)
    known = s.scalar(select(File).where(File.sha256 == sha))
    if known:
        return known, no_usage(), True
    # The readers (PDF, Excel, images) open a file on disk, and with S3 the original is not on this
    # machine's disk. So the bytes go to a temporary file with the stored name (<sha256><suffix>, as before
    # S3), read, and removed. The same for both stores: one code path.
    with tracking(file_sha256=sha), tempfile.TemporaryDirectory(prefix="crossexam-read-") as tmp:
        stored = Path(tmp) / Path(key(sha, name)).name
        stored.write_bytes(data)
        result, usage = read_and_check(stored)
    if result["suspicious_lines"]:  # counted and logged, not only removed
        from app.observability.metrics import injection_lines

        injection_lines.add(len(result["suspicious_lines"]), {"where": "paper"})
        log.warning("lines addressed to an AI removed from a paper", file=name, lines=len(result["suspicious_lines"]))
    if result["pii_masked"]:  # how many, of which kind: never the values
        from app.observability.metrics import pii_masked

        for kind, n in result["pii_masked"].items():
            pii_masked.add(n, {"kind": kind, "where": "paper"})
        log.info("personal details masked before reading", file=name, masked=result["pii_masked"])
    for d in result["docs"]:  # the confidence gate: how often a reader was unsure, and what came of it
        first = d["readings"][0].get("confidence") if d["readings"] else None
        if low_confidence(first):
            from app.observability.metrics import low_confidence_papers

            outcome = "to_person" if low_confidence(d["confidence"]) else "cleared_by_reread"
            low_confidence_papers.add(1, {"doc_type": d["doc_type"], "outcome": outcome})
            log.info("paper read with low confidence", file=name, doc_type=d["doc_type"], outcome=outcome,
                     confidence=d["confidence"], unclear_fields=d["unclear_fields"])
    f = File(sha256=sha, name=name, format=result["format"], suspicious_lines=result["suspicious_lines"],
             repairs=result["repairs"], usage=usage)
    f.documents = [
        Document(doc_type=d["doc_type"], page_from=d["pages"][0], page_to=d["pages"][1], fields=d["fields"],
                 first_reading=d["first"], read_by=d["read_by"], problems=d["problems"],
                 needs_review=d["needs_review"], escalated=d["escalated"],
                 confidence=d["confidence"], unclear_fields=d["unclear_fields"],
                 extractions=[Extraction(**r) for r in d["readings"]])
        for d in result["docs"]
    ]
    s.add(f)
    try:
        s.commit()  # the file and all its papers, or nothing: a crash never leaves half a file
    except IntegrityError:
        # Someone else stored the same bytes while we were reading them (two uploads at once).
        # The UNIQUE fingerprint made the database refuse the second copy: keep theirs.
        s.rollback()
        return s.scalar(select(File).where(File.sha256 == sha)), usage, True
    return f, usage, False


# ---------- batches: one upload, read file by file, grouped once ----------

PRIORITIES = ("urgent", "normal", "bulk")


def create_batch(s: Session, name: str, priority: str, by: str, uploads: list[tuple[str, bytes]]) -> Batch:
    """Store every file's bytes and make one queued item per file. Reads nothing: fast.

    After this returns, each item can be read by anyone who has only its id (a Lambda).
    """
    if priority not in PRIORITIES:
        raise ValueError(f"priority must be one of {', '.join(PRIORITIES)}, not {priority!r}")
    batch = Batch(name=name or f"{len(uploads)} file(s)", priority=priority, created_by=by)
    for filename, data in uploads:
        sha = hashlib.sha256(data).hexdigest()
        storage.put(sha, filename, data)
        batch.items.append(BatchItem(name=filename, sha256=sha))
    s.add(batch)
    s.flush()  # the batch's id, for the audit row
    audit.record(s, actor=by, action="batch.upload", object_type="batch", object_id=batch.id,
                 details={"files": len(uploads), "priority": priority, "name": batch.name})
    s.commit()
    bind(batch_id=batch.id)
    return batch


class TemporaryError(Exception):
    """Reading a file failed for a reason that may go away (network, rate limit, a database blip).
    The file is back to `queued`; the task retries it later."""


# Errors worth trying again. Anything else (a format we cannot read, a missing file, a bug) will fail
# the same way every time, so it fails at once instead of wasting retries and model calls.
TEMPORARY_ERRORS: tuple[type[BaseException], ...] = (*TRANSIENT_LLM_ERRORS, OperationalError)


def claim_item(s: Session, item_id: int) -> bool:
    """Take a file to read. True if this caller may read it now.

    Yes when it is queued, or when it is 'reading' but the reader's lease ran out (that reader
    died; its task came back from the queue). No when a live reader holds it, or it is finished.
    One UPDATE decides, so two Lambdas can never both get yes.
    """
    row = s.execute(text("""
        UPDATE batch_items SET status = 'reading', claimed_at = now(), attempts = attempts + 1
         WHERE id = :id
           AND (status = 'queued'
                OR (status = 'reading' AND claimed_at < now() - make_interval(secs => :lease)))
        RETURNING batch_id"""), {"id": item_id, "lease": settings.task_time_limit_s}).first()
    if row:
        s.execute(text("UPDATE batches SET status = 'reading' WHERE id = :b AND status = 'queued'"), {"b": row[0]})
    s.commit()
    return row is not None


def read_item(s: Session, item_id: int, last_try: bool = True) -> BatchItem:
    """Read one file of a batch (or find it already known). Safe to run twice on the same item.

    last_try=False (a task with retries left): a temporary error puts the file back to `queued` and
    raises TemporaryError, so the task can try again. Otherwise any error marks the file failed.
    """
    item = s.get(BatchItem, item_id)
    bind(batch_id=item.batch_id, file=item.name)  # on every line about this file
    tracing.annotate(batch_id=item.batch_id, file=item.name)  # and on this task's trace
    if item.status in ("read", "known", "failed"):
        return item  # finished before (a retry, or a second delivery of the same task)
    if not claim_item(s, item_id):
        s.refresh(item)
        return item  # a live reader holds it; that reader will finish it
    s.refresh(item)
    started = time.perf_counter()
    try:
        data = storage.get(item.sha256, item.name)  # bytes, from the folder or from S3
        if data is None:
            raise FileNotFoundError(f"{item.name}: its bytes are not in storage")
        with tracking(batch_item_id=item.id):  # the ledger knows which batch file paid
            f, usage, known = ingest_bytes(s, item.name, data)
        item.file_id, item.papers, item.usage = f.id, len(f.documents), usage
        item.status = "known" if known else "read"
    except TEMPORARY_ERRORS as e:
        s.rollback()
        item = s.get(BatchItem, item_id)
        item.error = f"{type(e).__name__}: {e}"[:500]
        if not last_try:
            item.status, item.claimed_at, item.queued_at = "queued", None, func.now()  # give it back; the task retries later
            item.trace_id = tracing.current_ids().get("trace_id", "")  # the failed attempt's trace
            s.commit()
            raise TemporaryError(item.error) from e
        item.status = "failed"
    except Exception as e:  # noqa: BLE001 - one bad file must not stop its batch
        s.rollback()
        item = s.get(BatchItem, item_id)
        item.status, item.error = "failed", f"{type(e).__name__}: {e}"[:500]
    item.finished_at = func.now()
    item.trace_id = tracing.current_ids().get("trace_id", "")  # from the row to its trace
    s.commit()
    tracing.annotate(status=item.status, papers=item.papers)
    (log.warning if item.status == "failed" else log.info)(
        "file read", status=item.status, papers=item.papers, error=item.error or None,
        calls=(item.usage or {}).get("calls", 0), cache_hits=(item.usage or {}).get("cache_hits", 0),
        ms=round((time.perf_counter() - started) * 1000))
    return item


def claim_finish(s: Session, batch_id: int) -> bool:
    """After a file is read: is this the moment the whole batch is read? True for exactly one caller.

    Several Lambdas finish files of the same batch at the same time. Each one asks this question;
    the database answers yes to only one of them (the UPDATE locks the batch row, and the second
    UPDATE finds the status already changed), so the batch is grouped once, not once per Lambda.
    """
    row = s.execute(text("""
        UPDATE batches SET status = 'grouping'
         WHERE id = :id AND status IN ('queued', 'reading')
           AND NOT EXISTS (SELECT 1 FROM batch_items WHERE batch_id = :id AND status IN ('queued', 'reading'))
        RETURNING id"""), {"id": batch_id}).first()
    s.commit()
    return row is not None


def finish_batch(s: Session, batch_id: int) -> Batch:
    """Once every file of the batch is read (or failed): rebuild the packs ONCE, and close the batch."""
    batch = s.get(Batch, batch_id)
    bind(batch_id=batch_id)
    if batch.status == "done":
        return batch
    pending = [i.name for i in batch.items if i.status in ("queued", "reading")]
    if pending:
        raise RuntimeError(f"batch {batch_id} still has unread files: {', '.join(pending)}")
    batch.status = "grouping"
    s.commit()
    started = time.perf_counter()
    regroup(s)
    batch.regroup_ms = round((time.perf_counter() - started) * 1000)
    batch.status, batch.finished_at = "done", func.now()
    s.commit()
    log.info("batch grouped", files=len(batch.items), regroup_ms=batch.regroup_ms,
             failed=sum(1 for i in batch.items if i.status == "failed"))
    return batch


@dataclass
class Stale:
    """What the sweeper found: work the database still expects, that no task may be carrying."""
    files: list[tuple[int, str]] = field(default_factory=list)     # (item id, priority): to read again
    ready: list[tuple[int, str]] = field(default_factory=list)     # (batch id, priority): all read, never grouped
    grouping: list[tuple[int, str]] = field(default_factory=list)  # (batch id, priority): grouping, never finished


def find_stale(s: Session) -> Stale:
    """The database is the truth about what is left to do; the queue only carries the messages that do it.
    This lists the work whose task may have been lost. Sending a task twice is harmless
    (read_item and finish_batch are safe to repeat), so when in doubt the sweeper sends it again.

      files     queued for longer than SWEEP_AFTER_S (never sent, or its message was lost), or
                'reading' with a lease long expired and no redelivery (its Lambda died AND the message was lost
                the task: redelivery would have come after QUEUE_VISIBILITY_TIMEOUT_S)
      ready     every file finished, but nobody claimed the grouping (that Lambda died in between)
      grouping  claimed, but not done long after its last file finished (the group task was lost)
    """
    after, redelivery = settings.sweep_after_s, settings.queue_visibility_timeout_s + settings.sweep_after_s
    files = s.execute(text("""
        SELECT i.id, b.priority FROM batch_items i JOIN batches b ON b.id = i.batch_id
         WHERE (i.status = 'queued' AND i.queued_at < now() - make_interval(secs => :after))
            OR (i.status = 'reading' AND i.claimed_at < now() - make_interval(secs => :redelivery))
         ORDER BY i.id"""), {"after": after, "redelivery": redelivery}).all()
    ready = s.execute(text("""
        SELECT b.id, b.priority FROM batches b
         WHERE b.status IN ('queued', 'reading') AND EXISTS (SELECT 1 FROM batch_items WHERE batch_id = b.id)
           AND NOT EXISTS (SELECT 1 FROM batch_items WHERE batch_id = b.id AND status IN ('queued', 'reading'))
         ORDER BY b.id""")).all()
    grouping = s.execute(text("""
        SELECT b.id, b.priority FROM batches b
         WHERE b.status = 'grouping'
           AND (SELECT max(finished_at) FROM batch_items WHERE batch_id = b.id) < now() - make_interval(secs => :redelivery)
         ORDER BY b.id"""), {"redelivery": redelivery}).all()
    return Stale([tuple(r) for r in files], [tuple(r) for r in ready], [tuple(r) for r in grouping])


def mark_resent(s: Session, item_ids: list[int]) -> None:
    """The sweeper sent these files again: their wait starts over, so the next sweep leaves them alone."""
    if item_ids:
        s.execute(text("UPDATE batch_items SET queued_at = now() WHERE id = ANY(:ids) AND status = 'queued'"),
                  {"ids": item_ids})
    s.commit()


def _as_doc(d: Document) -> dict:
    """A document row in the shape grouping and the match engine take."""
    return {"id": d.id, "file": d.file.name, "doc_type": d.doc_type, "pages": [d.page_from, d.page_to],
            "fields": d.fields, "problems": d.problems, "needs_review": d.needs_review,
            "confidence": d.confidence, "unclear_fields": d.unclear_fields, "low_confidence": low_confidence(d.confidence)}


def fingerprint(g: dict, r: dict) -> str:
    """What a pack is right now: its papers, its codes, its money. Same fingerprint = same case,
    so an investigation of it still applies; a new paper or a changed amount = a new case."""
    case = {"docs": sorted(d["id"] for d in g["docs"]), "codes": r["codes"], "route": r["route"],
            "billed": str(r["billed"]), "payable": str(r["payable"])}
    return hashlib.sha256(json.dumps(case, sort_keys=True).encode()).hexdigest()


def _route_with_investigation(s: Session, pack: Pack) -> str:
    if pack.id is None:
        return pack.match_route
    done = s.scalar(select(Investigation).where(Investigation.pack_id == pack.id, Investigation.status == "done",
                                                Investigation.fingerprint == pack.fingerprint))
    return stricter(pack.match_route, done.route) if done else pack.match_route


def regroup(s: Session) -> list[Pack]:
    """Rebuild every OPEN pack from the papers not yet decided, and match each one.

    Papers of one shipment can arrive in different batches, so packs are rebuilt from all
    undecided papers each time. A pack whose papers did not change keeps its id (someone may
    be looking at it). A pack a person has decided is never touched, and its
    invoices become the history the duplicate check looks at.
    """
    # One rebuild at a time, across every process: two batches finishing at the same moment would
    # otherwise both delete and re-make the same open packs. The lock ends with the transaction.
    s.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": REGROUP_LOCK})
    old = {frozenset(d.id for d in p.documents): p for p in s.scalars(select(Pack).where(Pack.status == "open"))}
    decided = s.scalars(select(Document).join(Pack).where(Pack.status != "open", Document.doc_type == "invoice"))
    history = [_as_doc(d) for d in decided]
    undecided = list(s.scalars(
        select(Document).outerjoin(Pack).where((Document.pack_id.is_(None)) | (Pack.status == "open")).order_by(Document.id)))
    by_id = {d.id: d for d in undecided}
    suspicious = {d.file.name for d in undecided if d.file.suspicious_lines}
    m = master(s)

    packs = []
    for g in group([_as_doc(d) for d in undecided]):
        r = match(g, m, suspicious, history)
        pack = old.pop(frozenset(d["id"] for d in g["docs"]), None) or Pack()
        pack.po_number = r["po_number"] or (g["po_numbers"][0] if g["po_numbers"] else None)
        pack.supplier, pack.codes, pack.issues = r["supplier"], r["codes"], r["issues"]
        # The match engine's route, made stricter by a finished investigation of this same pack
        pack.match_route, pack.fingerprint = r["route"], fingerprint(g, r)
        pack.route = _route_with_investigation(s, pack)
        pack.invoice_total, pack.notes, pack.billed = r["invoice_total"], r["notes"], r["billed"]
        pack.payable, pack.debit_note = r["payable"], r["debit_note"]
        pack.documents = [by_id[d["id"]] for d in g["docs"]]
        s.add(pack)
        packs.append(pack)
    for gone in old.values():  # open packs whose papers now belong elsewhere
        s.delete(gone)
    s.commit()
    return packs


# ---------- investigations: the agents look at a pack, code decides what it may change ----------

def match_pack(s: Session, pack: Pack) -> dict:
    """The match engine on one pack as it is now: the same plain code the rebuild runs. Agents call
    it as a tool (match_engine); they never compute money themselves."""
    decided = s.scalars(select(Document).join(Pack).where(Pack.status != "open", Document.doc_type == "invoice"))
    docs = [_as_doc(d) for d in pack.documents]
    po_numbers = sorted({normalize.po(d["fields"].get("po_number", "")) for d in docs if d["fields"].get("po_number")})
    groups = group(docs)
    g = groups[0] if len(groups) == 1 else {"docs": docs, "po_numbers": po_numbers}
    suspicious = {d.file.name for d in pack.documents if d.file.suspicious_lines}
    return match(g, master(s), suspicious, [_as_doc(d) for d in decided])


def request_investigations(s: Session, priority: str = "normal") -> list[int]:
    """Every open pack the match engine sent to `investigate` that has no investigation of what it is
    NOW gets one (queued). Returns the new investigation ids; a pack already investigated (or being
    investigated) as it is now gets nothing: the UNIQUE (pack, fingerprint) decides."""
    from sqlalchemy.dialects.postgresql import insert

    packs = s.scalars(select(Pack).where(Pack.status == "open", Pack.match_route == "investigate",
                                         Pack.fingerprint != "")).all()
    new = []
    for p in packs:
        row = s.execute(insert(Investigation).values(pack_id=p.id, fingerprint=p.fingerprint, priority=priority,
                                                     match_route=p.match_route)
                        .on_conflict_do_nothing(index_elements=["pack_id", "fingerprint"])
                        .returning(Investigation.id)).first()
        if row:
            new.append(row[0])
    s.commit()
    return new


def claim_investigation(s: Session, inv_id: int) -> bool:
    """The lease, for investigations: queued, or running with an expired lease (its Lambda died)."""
    row = s.execute(text("""
        UPDATE investigations SET status = 'running', claimed_at = now(), attempts = attempts + 1
         WHERE id = :id
           AND (status = 'queued'
                OR (status = 'running' AND claimed_at < now() - make_interval(secs => :lease)))
        RETURNING id"""), {"id": inv_id, "lease": settings.task_time_limit_s}).first()
    s.commit()
    return row is not None


def run_investigation(s: Session, inv_id: int, last_try: bool = True) -> Investigation:
    """Investigate one pack (app/agents/investigators.py), then let code decide the route
    (app/rules/routes.py). Safe to run twice, like read_item.

    The finding is kept even if the pack changed meanwhile; the route is applied to the pack only
    if it is still the same case (same fingerprint), under the rebuild lock.
    """
    from app.agents import investigators  # the agents load only where they are used

    inv = s.get(Investigation, inv_id)
    if inv is None or inv.status in ("done", "failed", "stale"):
        return inv
    pack = s.get(Pack, inv.pack_id)
    bind(pack_id=inv.pack_id, investigation_id=inv.id)
    tracing.annotate(pack_id=inv.pack_id, po_number=pack.po_number if pack else None)
    if pack is None or pack.status != "open" or pack.fingerprint != inv.fingerprint:
        inv.status, inv.error, inv.finished_at = "stale", "the pack changed before it was investigated", func.now()
        s.commit()
        return inv
    if not claim_investigation(s, inv_id):
        s.refresh(inv)
        return inv  # a live Lambda holds it
    try:
        with tracking(pack_id=pack.id):
            result = investigators.investigate(pack.id)
    except TEMPORARY_ERRORS as e:
        s.rollback()
        inv = s.get(Investigation, inv_id)
        inv.error = f"{type(e).__name__}: {e}"[:500]
        inv.trace_id = tracing.current_ids().get("trace_id", "")
        if not last_try:
            inv.status, inv.claimed_at, inv.queued_at = "queued", None, func.now()
            s.commit()
            raise TemporaryError(inv.error) from e
        inv.status, inv.finished_at = "failed", func.now()
        s.commit()
        return inv
    except Exception as e:  # noqa: BLE001 - a failed investigation leaves the pack to a person
        s.rollback()
        inv = s.get(Investigation, inv_id)
        inv.status, inv.error, inv.finished_at = "failed", f"{type(e).__name__}: {e}"[:500], func.now()
        inv.trace_id = tracing.current_ids().get("trace_id", "")  # a failure's trace is the one to open
        s.commit()
        return inv

    finding_confidence = (result["finding"].get("exception") or {}).get("confidence")
    route, why = after_investigation(inv.match_route, result["proposed_route"], finding_confidence,
                                     settings.finding_confidence_min)
    inv.finding, inv.proposed_route, inv.route, inv.route_reason = result["finding"], result["proposed_route"], route, why
    inv.status, inv.error, inv.finished_at = "done", "", func.now()
    inv.trace_id = tracing.current_ids().get("trace_id", "")  # from the finding to its trace
    s.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": REGROUP_LOCK})  # not in the middle of a rebuild
    pack = s.get(Pack, inv.pack_id, populate_existing=True)
    if pack is not None and pack.status == "open" and pack.fingerprint == inv.fingerprint:
        pack.route = stricter(pack.match_route, route)
        # Code, not a person, set this route; the audit log says which rule and why
        audit.record(s, actor=audit.SYSTEM, action="pack.route", object_type="pack", object_id=pack.id,
                     pack_id=pack.id, reason=why, details={"match_route": pack.match_route, "proposed": result["proposed_route"],
                                                           "route": pack.route, "investigation_id": inv.id})
    s.commit()
    log.info("investigation done", proposed=inv.proposed_route, route=inv.route,
             agents=[k for k, v in (inv.finding.get("agents") or {}).items() if v])
    return inv


def find_stale_investigations(s: Session) -> list[tuple[int, str]]:
    """For the sweeper: investigations queued too long, or running long past their lease."""
    after, redelivery = settings.sweep_after_s, settings.queue_visibility_timeout_s + settings.sweep_after_s
    return [tuple(r) for r in s.execute(text("""
        SELECT id, priority FROM investigations
         WHERE (status = 'queued' AND queued_at < now() - make_interval(secs => :after))
            OR (status = 'running' AND claimed_at < now() - make_interval(secs => :redelivery))
         ORDER BY id"""), {"after": after, "redelivery": redelivery}).all()]


def mark_investigations_resent(s: Session, ids: list[int]) -> None:
    if ids:
        s.execute(text("UPDATE investigations SET queued_at = now() WHERE id = ANY(:ids) AND status = 'queued'"),
                  {"ids": ids})
    s.commit()
