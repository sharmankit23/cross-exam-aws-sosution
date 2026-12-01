"""One spelling per value.

The model copies what is printed: '06/09/2026', 'KL19KI5987', 'SKU-2301 '. Code turns
every spelling of the same value into ONE spelling, the same way every time:

  dates      -> yyyy-mm-dd        (Indian papers write the day first: 06/09/2026 is 6 September)
  vehicles   -> 'KL19 KI 5987'    (state + district, series, number)
  GSTINs     -> upper case, no spaces
  PO numbers -> 'PO-40002'        (our own format: 'PO 40002', 'po40002', 'PO/40002' are the same order)
  doc codes  -> upper case, no spaces (invoice, LR, e-way bill, batch, SKU numbers)
  HSN        -> digits only

A value code cannot understand is left exactly as it was; the checks (validation.py) then
say so. Normalising never guesses.
"""

from __future__ import annotations

import re
from datetime import datetime

DATE_FIELDS = {"invoice_date", "generated_date", "valid_until", "lr_date", "manufacture_date", "expiry_date", "note_date"}
CODE_FIELDS = {"invoice_number", "eway_bill_number", "packing_list_number", "lr_number",
               "certificate_number", "sku", "batch_number", "note_number", "original_invoice_number"}
GSTIN_FIELDS = {"supplier_gstin", "buyer_gstin", "recipient_gstin", "consignor_gstin", "consignee_gstin"}
NAME_FIELDS = {"supplier_name", "transporter_name", "lab_name"}

# Day first, always: these are Indian papers. Order matters only for readability.
DATE_FORMATS = ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y", "%d-%b-%Y", "%d %b %Y", "%d %B %Y", "%d-%B-%Y")

VEHICLE = re.compile(r"^([A-Z]{2})(\d{1,2})([A-Z]{0,3})(\d{1,4})$")


def date(value: str) -> str:
    text = str(value).strip()
    text = text.split(" ")[0] if re.match(r"^\d", text) and ":" in text else text  # drop a time after the date
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return str(value)


def vehicle(value: str) -> str:
    compact = re.sub(r"[^A-Z0-9]", "", str(value).upper())
    m = VEHICLE.match(compact)
    if not m:
        return str(value).strip()
    state, district, series, number = m.groups()
    return " ".join(x for x in (f"{state}{district}", series, number) if x)


def code(value: str) -> str:
    return re.sub(r"\s+", "", str(value)).upper()


def po(value: str) -> str:
    """Kaveri's PO numbers are 'PO-' + digits. Any spelling of that becomes exactly that.

    A value that is not a PO number at all is left as it was, so the match engine reports
    UNKNOWN_PO instead of quietly matching the wrong order.
    """
    compact = re.sub(r"[^A-Z0-9]", "", str(value).upper())
    m = re.fullmatch(r"PO(\d+)", compact)
    return f"PO-{m.group(1)}" if m else str(value).strip()


INVOICE_PREFIX = re.compile(r"^(TAXINVOICE|INVOICENO|INVOICE|INVNO|INV|BILLNO|BILL)")


def invoice_key(value: str) -> str:
    """For deciding 'is this the same invoice?' only, never for display.

    'INV-00123', 'Inv 123' and '123' are one invoice: punctuation, a word like INV or BILL in
    front, and leading zeros are how people write a number, not part of it. A series code
    ('SI/26-27/56132', 'TI61707') is part of the number and is kept.
    """
    compact = re.sub(r"[^A-Z0-9]", "", str(value).upper())
    rest = INVOICE_PREFIX.sub("", compact) or compact
    return (rest.lstrip("0") or "0") if rest.isdigit() else rest


def name(value: str) -> str:
    """For COMPARING names only: ignore capitals and extra spaces. Names decide nothing; GSTINs do."""
    return " ".join(str(value).split()).casefold()


def form(fields: dict) -> dict:
    """A copy of a filled form with every value in its one spelling (lines and items too)."""
    out = {}
    for key, value in fields.items():
        if isinstance(value, list):
            out[key] = [form(row) if isinstance(row, dict) else row for row in value]
        elif not isinstance(value, str) or not value.strip():
            out[key] = value
        elif key in DATE_FIELDS:
            out[key] = date(value)
        elif key == "vehicle_number":
            out[key] = vehicle(value)
        elif key == "po_number":
            out[key] = po(value)
        elif key in CODE_FIELDS or key in GSTIN_FIELDS:
            out[key] = code(value)
        elif key == "hsn":
            out[key] = re.sub(r"\D", "", value)
        elif key == "result":
            out[key] = value.strip().upper()
        else:
            out[key] = value.strip()
    return out
