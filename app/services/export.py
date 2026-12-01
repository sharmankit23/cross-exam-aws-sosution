"""The ERP export. Plain code only: it is never an agent tool, and no agent can start it.

  export(s, by)      every approved shipment not exported yet -> one CSV row per invoice -> one
                     `exports` row (the file) and one `export_records` row per invoice
  ready(s)           what the next export would contain (for the screen and /stats)

Each invoice goes out exactly once, ever, and three things make sure of it:
  1. Only approvals not yet in export_records are picked (the normal case).
  2. One export at a time: a database lock (pg_advisory_xact_lock), so two people pressing the button
     together are served one after the other; the second finds nothing left.
  3. The database itself: UNIQUE (supplier_gstin, invoice_key) and UNIQUE decision_id on
     export_records. Even if 1 and 2 had a bug, or the same invoice were approved again in another
     shipment, a second row for it cannot be written: that approval is reported as "held", not sent.

The amount is what the person approved (decisions.amount): the money decision, unchanged.
"""

from __future__ import annotations

import csv
import hashlib
import io
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.db.models import Decision, Export, ExportRecord, Pack, Supplier, User
from app.rules import normalize
from app.rules.authority import may_export
from app.services import audit

EXPORT_LOCK = 4_042_006  # the name of the "one export at a time" lock
COLUMNS = ["supplier_code", "supplier_gstin", "supplier_name", "invoice_number", "invoice_date", "po_number",
           "amount_payable", "debit_note", "currency", "approved_by", "approved_at", "decision_id", "pack_id"]


class ExportError(Exception):
    def __init__(self, message: str, forbidden: bool = False):
        super().__init__(message)
        self.forbidden = forbidden


@dataclass
class Line:
    decision: Decision
    pack: Pack
    gstin: str
    invoice_number: str
    invoice_date: str
    key: str
    held: str = ""  # why it is not sent (empty: it is sent)


def _invoice(pack: Pack) -> tuple[str, str, str]:
    """(supplier GSTIN, invoice number as printed, invoice date) of the pack's invoice. Two copies of
    the same invoice in one pack (PO-40004) are one invoice: the first one read is used."""
    for d in sorted(pack.documents, key=lambda d: d.id):
        if d.doc_type == "invoice" and d.fields.get("invoice_number"):
            f = d.fields
            return normalize.code(f.get("supplier_gstin", "")), f["invoice_number"], f.get("invoice_date", "")
    return "", "", ""


def ready(s: Session) -> list[Line]:
    """Approvals not exported yet, each with its invoice; `held` says why one cannot go."""
    done = select(ExportRecord.decision_id)
    exported = {(g, k) for g, k in s.execute(select(ExportRecord.supplier_gstin, ExportRecord.invoice_key))}
    lines, seen = [], set()
    for dec in s.scalars(select(Decision).where(Decision.decision == "approve", Decision.id.not_in(done))
                         .order_by(Decision.id)):
        gstin, number, date = _invoice(dec.pack)
        line = Line(dec, dec.pack, gstin, number, date, normalize.invoice_key(number) if number else "")
        if not number or not gstin:
            line.held = "no invoice number or supplier GSTIN in this shipment's papers"
        elif (gstin, line.key) in exported:
            line.held = "this invoice was already exported (another approval of the same invoice)"
        elif (gstin, line.key) in seen:
            line.held = "this invoice is approved twice in this export: only the first goes"
        elif dec.amount <= 0:
            line.held = "nothing to pay"
        seen.add((gstin, line.key))
        lines.append(line)
    return lines


def export(s: Session, by: str) -> tuple[Export | None, list[Line]]:
    """Export every approval that is ready. Returns (the export, or None if nothing was ready; every
    line considered, with `held` set on those not sent)."""
    user = s.get(User, (by or "").strip())
    allowed, why = may_export(user.role if user else None)
    if not allowed:
        audit.refused(actor=by, action="export.create", object_type="export", reason=why)
        raise ExportError(why, forbidden=True)

    s.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": EXPORT_LOCK})  # one export at a time
    lines = ready(s)
    going = [ln for ln in lines if not ln.held]
    if not going:
        s.rollback()  # ends the transaction, releases the lock
        return None, lines

    suppliers = {sup.gstin: sup for sup in s.scalars(select(Supplier))}
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(COLUMNS)
    exp = Export(created_by=user.name, filename="", sha256="", content="")
    s.add(exp)
    s.flush()
    total = Decimal("0.00")
    for ln in going:
        sup = suppliers.get(ln.gstin)
        w.writerow([sup.code if sup else "", ln.gstin, sup.name if sup else ln.pack.supplier, ln.invoice_number,
                    ln.invoice_date, ln.pack.po_number or "", f"{ln.decision.amount:.2f}", f"{ln.pack.debit_note:.2f}",
                    "INR", ln.decision.decided_by, ln.decision.decided_at.isoformat(timespec="seconds"),
                    ln.decision.id, ln.pack.id])
        s.add(ExportRecord(export=exp, decision_id=ln.decision.id, pack_id=ln.pack.id, supplier_gstin=ln.gstin,
                           invoice_key=ln.key, invoice_number=ln.invoice_number, amount=ln.decision.amount,
                           debit_note=ln.pack.debit_note))
        total += ln.decision.amount
    content = buf.getvalue()
    exp.rows, exp.total, exp.content = len(going), total, content
    exp.filename = f"crossexam-erp-{exp.id:05d}.csv"
    exp.sha256 = hashlib.sha256(content.encode()).hexdigest()
    audit.record(s, actor=user.name, action="export.create", object_type="export", object_id=exp.id,
                 details={"rows": exp.rows, "total": total, "sha256": exp.sha256, "filename": exp.filename,
                          "decision_ids": [ln.decision.id for ln in going]})
    s.commit()  # the file and its records, together; the lock ends here
    return exp, lines
