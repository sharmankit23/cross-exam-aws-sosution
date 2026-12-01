"""Never pay the same invoice twice: the second layer.

Layer 1 is the file fingerprint: the same BYTES are never read twice. It cannot see
that a scan of an invoice and the Excel original are the same invoice.

Layer 2 (here) works on what the papers SAY, after normalising:
  * same supplier GSTIN + same invoice number        -> the same invoice, sent twice
    (compared with normalize.invoice_key: 'INV-00123' and '123' are the same number)
  * same supplier GSTIN + same date + same total     -> probably the same invoice, renumbered

It looks inside the papers given AND in `history`: invoices seen in earlier batches (from
the database). A copy that arrives a month later is still a copy.

It never decides to drop one: it raises POSSIBLE_DUPLICATE, and a person (later, an agent with
the evidence) decides which copy, if any, is paid.
"""

from __future__ import annotations

from collections.abc import Iterable
from itertools import combinations

from app.rules.normalize import invoice_key


def _same(fa: dict, fb: dict) -> str | None:
    """Why two invoices look like one, or None."""
    if not fa.get("supplier_gstin") or fa["supplier_gstin"] != fb.get("supplier_gstin"):
        return None
    if fa.get("invoice_number") and invoice_key(fa["invoice_number"]) == invoice_key(fb.get("invoice_number", "")):
        if fa["invoice_number"] == fb["invoice_number"]:
            return f"same supplier, same invoice number {fa['invoice_number']}"
        return f"same supplier, same invoice number written two ways ({fa['invoice_number']} / {fb['invoice_number']})"
    if (fa.get("invoice_date") and fa["invoice_date"] == fb.get("invoice_date")
            and abs(float(fa.get("total") or 0) - float(fb.get("total") or 0)) < 1):
        return f"same supplier, same date {fa['invoice_date']} and total {fa['total']}, different numbers"
    return None


def find_duplicates(docs: list[dict], history: Iterable[dict] = ()) -> list[dict]:
    """Pairs of invoices that look like the same invoice: [{'a', 'b', 'why'}].

    `history` holds invoices from earlier batches, shaped like docs ({'file', 'doc_type', 'fields'});
    in a pair with one of them, 'b' is the earlier invoice.
    """
    invoices = [d for d in docs if d["doc_type"] == "invoice"]
    found = []
    for a, b in combinations(invoices, 2):
        if why := _same(a["fields"], b["fields"]):
            found.append({"a": a, "b": b, "why": why})
    for a in invoices:
        for b in history:
            if b is not a and (why := _same(a["fields"], b["fields"])):
                found.append({"a": a, "b": b, "why": why + " (seen in an earlier batch)"})
    return found
