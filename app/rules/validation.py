"""Checks: does a filled form make sense on its own, and do papers in one file agree?

A failed check does not decide anything about money. It says "this form was probably read
wrong", which earns the paper one more read by a stronger model, and, if it still
fails, a person.

Run on forms AFTER normalize.form(), so a check never fails on a spelling.
"""

from __future__ import annotations

import re
from collections import Counter

from app.rules.normalize import DATE_FIELDS, GSTIN_FIELDS

MONEY = 1.0  # rupees: rounding on a printed invoice is at most a rupee
GSTIN = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][A-Z0-9]Z[A-Z0-9]$")
VEHICLE = re.compile(r"^[A-Z]{2}\d{1,2}( [A-Z]{1,3})? \d{1,4}$")
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
GST_RATES = {0, 0.25, 3, 5, 12, 18, 28, 40}

REQUIRED = {
    # No vehicle here: many invoices (the bundle scans among them) do not print one.
    "invoice": ["supplier_gstin", "invoice_number", "invoice_date", "po_number", "total"],
    "packing_list": ["supplier_gstin", "packing_list_number", "invoice_number", "total_cartons"],
    "lorry_receipt": ["lr_number", "lr_date", "vehicle_number", "consignor_gstin", "invoice_number", "packages"],
    "eway_bill": ["eway_bill_number", "supplier_gstin", "invoice_number", "vehicle_number", "total_value"],
    "quality_certificate": ["supplier_gstin", "certificate_number", "sku", "batch_number", "expiry_date", "result"],
    "credit_note": ["supplier_gstin", "note_number", "original_invoice_number", "amount"],
    "debit_note": ["supplier_gstin", "note_number", "original_invoice_number", "amount"],
}

_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def gstin_ok(g: str) -> bool:
    """Format and the official check character (the 15th): a one-character misread fails."""
    if not GSTIN.match(g):
        return False
    total = 0
    for i, c in enumerate(g[:14]):
        v = _CHARS.index(c) * (2 if i % 2 else 1)
        total += v // 36 + v % 36
    return _CHARS[(36 - total % 36) % 36] == g[14]


def _near(a, b, tol=MONEY) -> bool:
    return abs(float(a or 0) - float(b or 0)) <= tol


def check(doc_type: str, f: dict) -> list[str]:
    """Problems with one form, each a short sentence. [] means it passes."""
    problems = [f"{name} is missing" for name in REQUIRED.get(doc_type, []) if not f.get(name)]

    for name in GSTIN_FIELDS:
        if f.get(name) and not gstin_ok(f[name]):
            problems.append(f"{name} {f[name]!r} is not a valid GSTIN")
    for name in DATE_FIELDS:
        if f.get(name) and not ISO_DATE.match(f[name]):
            problems.append(f"{name} {f[name]!r} is not a date")
    if f.get("vehicle_number") and not VEHICLE.match(f["vehicle_number"]):
        problems.append(f"vehicle_number {f['vehicle_number']!r} is not a vehicle number")

    if doc_type == "invoice":
        lines = f.get("lines") or []
        if not lines:
            problems.append("invoice has no lines")
        for i, line in enumerate(lines, 1):
            if not _near(float(line["qty_cartons"]) * float(line["price_per_carton"]), line["amount"]):
                problems.append(f"line {i}: {line['qty_cartons']} x {line['price_per_carton']} is not {line['amount']}")
        if lines and not _near(sum(float(x["amount"]) for x in lines), f["subtotal"]):
            problems.append(f"lines add up to {sum(float(x['amount']) for x in lines):.2f}, not the subtotal {f['subtotal']}")
        if f.get("gst_rate") not in GST_RATES:
            problems.append(f"GST rate {f.get('gst_rate')} is not a GST rate")
        elif not _near(float(f["subtotal"]) * float(f["gst_rate"]) / 100, f["tax_amount"]):
            problems.append(f"{f['gst_rate']}% of {f['subtotal']} is not the tax {f['tax_amount']}")
        if not _near(float(f["subtotal"]) + float(f["tax_amount"]), f["total"]):
            problems.append(f"subtotal + tax is not the total {f['total']}")

    if doc_type == "packing_list":
        lines = f.get("lines") or []
        if lines and not _near(sum(float(x["qty_cartons"]) for x in lines), f["total_cartons"], 0):
            problems.append(f"lines add up to {sum(float(x['qty_cartons']) for x in lines):g} cartons, not {f['total_cartons']}")
        if lines and f.get("total_weight_kg") and not _near(sum(float(x["gross_weight_kg"]) for x in lines), f["total_weight_kg"], 0.5):
            problems.append(f"line weights add up to {sum(float(x['gross_weight_kg']) for x in lines):g} kg, not {f['total_weight_kg']}")

    if doc_type == "eway_bill":
        if f.get("eway_bill_number") and not re.fullmatch(r"\d{12}", f["eway_bill_number"]):
            problems.append(f"e-way bill number {f['eway_bill_number']!r} is not 12 digits")

    if doc_type in ("credit_note", "debit_note") and float(f.get("amount") or 0) < 0:
        problems.append(f"amount {f['amount']} is negative: the note type already says which way it goes")

    if doc_type == "quality_certificate":
        if f.get("result") and f["result"] not in {"PASS", "FAIL"}:
            problems.append(f"result {f['result']!r} is neither PASS nor FAIL")
        made, expires = f.get("manufacture_date", ""), f.get("expiry_date", "")
        if ISO_DATE.match(made or "") and ISO_DATE.match(expires or "") and made >= expires:
            problems.append(f"expires ({expires}) before it was made ({made})")

    return problems


def cross_check(docs: list[dict]) -> dict[int, list[str]]:
    """Papers in ONE file (a bundle) that name the same invoice must name it the same way.

    The value most papers agree on wins; a paper that disagrees gets a problem. With no
    majority (two papers, two numbers), both get one. Returns {doc index: [problems]}.
    """
    numbers = {i: d["fields"].get("invoice_number") for i, d in enumerate(docs) if d["fields"].get("invoice_number")}
    if len(set(numbers.values())) < 2:
        return {}
    (top, top_n), *rest = Counter(numbers.values()).most_common()
    majority = top if top_n > 1 and (not rest or rest[0][1] < top_n) else None
    out: dict[int, list[str]] = {}
    for i, n in numbers.items():
        if majority is None:
            out[i] = [f"invoice_number {n!r}: the papers in this file disagree ({', '.join(sorted(set(numbers.values())))})"]
        elif n != majority:
            out[i] = [f"invoice_number {n!r}: the other papers in this file say {majority!r}"]
    return out
