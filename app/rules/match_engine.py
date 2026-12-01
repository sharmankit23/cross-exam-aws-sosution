"""The match engine: one shipment pack against the purchase order, the goods receipt (GRN),
master data and its own papers. Every money decision lives here, in plain code.

  match(pack, master) -> {issues, billed, payable, debit_note, route, ...}

Each rule is a few lines with its threshold in plain sight. A model never decides an amount:
the agents CALL this engine as a tool and explain its result, never override it.
Money is Decimal, rounded half-up to the paisa: never a float.

Rules (issue codes). Every issue blocks payment unless it is listed in INFO_CODES.
  NO_INVOICE             shipping papers but no invoice yet                       -> route wait
  NO_GRN                 the warehouse has not recorded the goods: nothing payable -> route wait
  UNKNOWN_PO / SEVERAL_POS   the pack cannot be matched to one order
  POSSIBLE_DUPLICATE     an invoice looks like another one, in this batch or an earlier one (dedupe.py)
  SUPPLIER_MISMATCH      invoice GSTIN is not the PO's supplier
  SUPPLIER_DEBIT_NOTE    the supplier's own debit note asks for more than the invoice
  NOT_ON_PO              an invoice line for a product the PO did not order (not paid)
  PRICE_MISMATCH         a line's price is above the PO price by more than the supplier's tolerance
  QTY_ABOVE_PO           invoiced more cartons than ordered
  TAX_RATE_MISMATCH      invoice GST rate is not the product's rate (master data)
  PACKING_QTY_MISMATCH   packing list cartons differ from the invoice
  LR_QTY_MISMATCH        the lorry receipt carried a different number of packages than invoiced
  SHORT_SHIPMENT         the warehouse received fewer cartons than invoiced (GRN)
  EWAY_VALUE_MISMATCH    e-way bill value differs from the invoice total
  EWAY_GSTIN_MISMATCH    e-way bill names a different supplier than the invoice
  VEHICLE_MISMATCH       papers / GRN name different lorries                        (info)
  MISSING_COA            a product that needs a quality certificate has none in the pack
  COA_FAILED             a certificate says FAIL
  COA_BATCH_MISMATCH     a certificate is for a batch the warehouse did not receive
  SHORT_SHELF_LIFE       a batch arrived with less than MIN_SHELF_LIFE_DAYS before expiry
  SUSPICIOUS_CONTENT     a paper held a line talking to an AI             -> route human_review
  CHECK_FAILED           a paper still failed its checks after the re-read     -> route human_review
  LOW_CONFIDENCE         the model was still unsure of a paper after the re-read -> route human_review
                         (its own confidence below READING_CONFIDENCE_MIN: a weak signal, so it only
                         ever stops an automatic approval, never lets one through)

Money:
  billed      what the supplier claims = invoice total - its credit notes + its debit notes
  payable     what we owe (never more than `billed`), per invoice line:
                quantity = the lowest of invoiced, ordered and received (GRN)
                price    = the invoice price if within the supplier's tolerance of the PO price, else the PO price
                tax      = at the PRODUCT's GST rate (master data), not the rate the invoice printed
  debit_note  billed - payable when positive: what we claim back. A supplier credit note that
              already covers a shortfall lowers `billed`, so it is never counted twice.
  Without a GRN nothing is payable yet, and there is no debit note: it is a hold, not a claim.

Routes (the most serious wins):
  human_review  SUSPICIOUS_CONTENT, CHECK_FAILED or LOW_CONFIDENCE: a person, not an agent, must look
  wait          NO_INVOICE or NO_GRN: something has not arrived yet
  investigate   any other blocking issue (the agents investigate, then a person decides)
  auto_approve  no blocking issue
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from app.rules import normalize
from app.rules.dedupe import find_duplicates

PAISA = Decimal("0.01")
MONEY = Decimal("1.00")  # rupees of rounding allowed when comparing two totals
MIN_SHELF_LIFE_DAYS = 180  # policy: a batch must have at least this long left when it arrives

BLOCK, INFO = "block", "info"
INFO_CODES = {"VEHICLE_MISMATCH"}  # worth showing; goods do change lorries on the way
HUMAN_CODES = {"SUSPICIOUS_CONTENT", "CHECK_FAILED", "LOW_CONFIDENCE"}
WAIT_CODES = {"NO_INVOICE", "NO_GRN"}


def money(value) -> Decimal:
    """Any number from a form or master data, as rupees and paise. Via str(): 0.1 stays 0.1."""
    return Decimal(str(value or 0)).quantize(PAISA, rounding=ROUND_HALF_UP)


def qty(value) -> Decimal:
    """Cartons, rates, percentages: exact, and a whole number stays whole (250.0 -> 250)."""
    d = Decimal(str(value or 0))
    return d.to_integral_value() if d == d.to_integral_value() else d


def _by_type(docs: list[dict], doc_type: str) -> list[dict]:
    return [d for d in docs if d["doc_type"] == doc_type]


def _days(a: str, b: str) -> int | None:
    try:
        return (date.fromisoformat(b) - date.fromisoformat(a)).days
    except ValueError:
        return None


def match(pack: dict, master: dict, suspicious_files: Iterable[str] = (), history: Iterable[dict] = ()) -> dict:
    """`history`: invoices from earlier batches, for the duplicate check (read from the database)."""
    docs = pack["docs"]
    issues: list[dict] = []

    def issue(code: str, detail: str) -> None:
        issues.append({"code": code, "severity": INFO if code in INFO_CODES else BLOCK, "detail": detail})

    zero = money(0)
    result = {"po_number": None, "supplier": "", "issues": issues, "invoice_total": zero, "notes": zero,
              "billed": zero, "payable": zero, "debit_note": zero}

    # ---- what earlier moves found: these hold even if nothing else can be matched ----
    for f in sorted({d["file"] for d in docs} & set(suspicious_files)):
        issue("SUSPICIOUS_CONTENT", f"{f}: a line addressed to an AI was removed before reading")
    for d in docs:
        if d.get("needs_review"):
            issue("CHECK_FAILED", f"{d['file']} {d['doc_type']}: {'; '.join(d.get('problems', []))}")
        if d.get("low_confidence"):
            unclear = ", ".join(d.get("unclear_fields") or []) or "no field named"
            issue("LOW_CONFIDENCE", f"{d['file']} {d['doc_type']}: the reader was only {d['confidence']:.2f} sure "
                                    f"of the reading kept (unclear: {unclear})")

    # ---- can this pack be matched at all? ----
    invoices = _by_type(docs, "invoice")
    if not invoices:
        issue("NO_INVOICE", "shipping papers received, no invoice yet: the pack waits")
        return _route(result)
    if len(pack["po_numbers"]) > 1:
        issue("SEVERAL_POS", f"papers name several POs: {', '.join(pack['po_numbers'])}")
        return _route(result)
    pos = {normalize.po(p["po_number"]): p for p in master["purchase_orders"]}
    po = pos.get(normalize.po(pack["po_numbers"][0])) if pack["po_numbers"] else None
    if po is None:
        issue("UNKNOWN_PO", f"PO {pack['po_numbers'] or '(none)'} is not in master data")
        return _route(result)

    for dup in find_duplicates(docs, history):
        then = "matched and paid once" if any(dup["b"] is d for d in docs) else "a person checks whether it was already paid"
        issue("POSSIBLE_DUPLICATE", f"{dup['a']['file']} and {dup['b']['file']}: {dup['why']}; {then}")
    inv = invoices[0]["fields"]  # one invoice is matched; a duplicate is never paid on top of it

    supplier = next(s for s in master["suppliers"] if s["code"] == po["supplier_code"])
    products = {p["sku"]: p for p in master["products"]}
    grn = next((g for g in master["goods_receipts"] if g["po_number"] == po["po_number"]), None)

    # ---- what the supplier claims: the invoice, adjusted by its own notes ----
    credit = sum((money(n["fields"].get("amount")) for n in _by_type(docs, "credit_note")), zero)
    debit = sum((money(n["fields"].get("amount")) for n in _by_type(docs, "debit_note")), zero)
    result.update(po_number=po["po_number"], supplier=supplier["name"], invoice_total=money(inv["total"]),
                  notes=debit - credit, billed=money(inv["total"]) - credit + debit)

    if inv.get("supplier_gstin") != supplier["gstin"]:
        issue("SUPPLIER_MISMATCH", f"invoice GSTIN {inv.get('supplier_gstin')} is not {supplier['name']} ({supplier['gstin']})")
    if grn is None:
        issue("NO_GRN", f"the warehouse has not recorded receiving {po['po_number']}: nothing is payable until it does")

    # ---- line by line: price, quantity, tax; and what to pay ----
    po_lines = {l["sku"]: l for l in po["lines"]}
    received = {l["sku"]: qty(l["qty_cartons"]) for l in (grn or {}).get("lines", [])}
    tol = qty(supplier["price_tolerance_pct"])
    invoice_rate = qty(inv.get("gst_rate"))
    payable = zero
    for line in inv.get("lines") or []:
        sku, billed_qty, price = line["sku"], qty(line["qty_cartons"]), money(line["price_per_carton"])
        po_line, product = po_lines.get(sku), products.get(sku)
        if po_line is None or product is None:
            issue("NOT_ON_PO", f"{sku} is not on {po['po_number']}: not paid")
            continue
        po_price, ordered = money(po_line["price_per_carton"]), qty(po_line["qty_cartons"])
        over_pct = ((price - po_price) / po_price * 100).quantize(PAISA, rounding=ROUND_HALF_UP)
        pay_price = price
        if over_pct > tol:
            issue("PRICE_MISMATCH", f"{sku}: billed {price:,} per carton, PO {po_price:,} (+{over_pct}%, tolerance {tol}%)")
            pay_price = po_price
        if billed_qty > ordered:
            issue("QTY_ABOVE_PO", f"{sku}: billed {billed_qty} cartons, ordered {ordered}")
        got = received.get(sku, Decimal(0))  # no GRN: nothing received yet, so nothing is paid
        if grn and got < billed_qty:
            issue("SHORT_SHIPMENT", f"{sku}: billed {billed_qty} cartons, warehouse received {got} ({grn['grn_number']})")
        rate = qty(product["gst_rate"])
        if invoice_rate != rate:
            issue("TAX_RATE_MISMATCH", f"{sku}: invoice charges {invoice_rate}% GST, {product['name']} is {rate}%")
        goods = money(min(billed_qty, got, ordered) * pay_price)
        payable += goods + money(goods * rate / 100)
    result["payable"] = min(payable, result["billed"])  # never pay more than the supplier asks
    if debit:
        issue("SUPPLIER_DEBIT_NOTE", f"the supplier asks {debit:,} more than the invoice: a person decides whether it is owed")
    if grn:  # without a GRN the gap is a hold, not a claim on the supplier
        result["debit_note"] = max(result["billed"] - payable, zero)

    # ---- the other papers against the invoice ----
    billed_cartons = sum((qty(l["qty_cartons"]) for l in inv.get("lines") or []), Decimal(0))
    for pl in _by_type(docs, "packing_list"):
        if qty(pl["fields"].get("total_cartons")) != billed_cartons:
            issue("PACKING_QTY_MISMATCH", f"packing list {pl['fields'].get('packing_list_number')}: {qty(pl['fields'].get('total_cartons'))} cartons, invoice {billed_cartons}")
    for lr in _by_type(docs, "lorry_receipt"):
        if qty(lr["fields"].get("packages")) != billed_cartons:
            issue("LR_QTY_MISMATCH", f"lorry receipt {lr['fields'].get('lr_number')}: {qty(lr['fields'].get('packages'))} packages, invoice {billed_cartons} cartons")
    for ewb in _by_type(docs, "eway_bill"):
        value = money(ewb["fields"].get("total_value"))
        if abs(value - result["invoice_total"]) > MONEY:
            issue("EWAY_VALUE_MISMATCH", f"e-way bill {ewb['fields'].get('eway_bill_number')}: value {value:,}, invoice {result['invoice_total']:,}")
        ewb_gstin = ewb["fields"].get("supplier_gstin")
        if ewb_gstin and inv.get("supplier_gstin") and ewb_gstin != inv["supplier_gstin"]:
            issue("EWAY_GSTIN_MISMATCH", f"e-way bill {ewb['fields'].get('eway_bill_number')}: supplier {ewb_gstin}, invoice {inv['supplier_gstin']}")

    vehicles = {d["file"]: d["fields"].get("vehicle_number") for d in docs if d["fields"].get("vehicle_number")}
    if grn and grn.get("vehicle_no"):
        vehicles[grn["grn_number"]] = normalize.vehicle(grn["vehicle_no"])  # the warehouse's spelling, made ours
    if len(set(vehicles.values())) > 1:
        issue("VEHICLE_MISMATCH", "different lorries: " + ", ".join(f"{k} {v}" for k, v in sorted(vehicles.items())))

    # ---- quality: certificates and shelf life ----
    coas = {c["fields"].get("sku"): c["fields"] for c in _by_type(docs, "quality_certificate")}
    grn_batches = {normalize.code(l["batch_no"]): l["sku"] for l in (grn or {}).get("lines", []) if l.get("batch_no")}
    # a certificate covers a product if it names the SKU, or names a batch the warehouse received for it
    covered = set(coas) | {grn_batches[c.get("batch_number")] for c in coas.values() if c.get("batch_number") in grn_batches}
    for line in inv.get("lines") or []:
        product = products.get(line["sku"])
        if product and product["requires_coa"] and line["sku"] not in covered:
            issue("MISSING_COA", f"{line['sku']} ({product['name']}) needs a quality certificate; none in this pack")
    for sku, coa in coas.items():
        if coa.get("result") == "FAIL":
            issue("COA_FAILED", f"{sku} batch {coa.get('batch_number')}: certificate says FAIL")
        if grn_batches and coa.get("batch_number") and coa["batch_number"] not in grn_batches:
            issue("COA_BATCH_MISMATCH", f"{sku} certificate is for batch {coa['batch_number']}, which the warehouse did not receive ({', '.join(sorted(grn_batches))})")
        left = _days(grn["received_date"], coa.get("expiry_date", "")) if grn else None
        if left is not None and left < MIN_SHELF_LIFE_DAYS:
            issue("SHORT_SHELF_LIFE", f"{sku} batch {coa.get('batch_number')}: expires {coa['expiry_date']}, {left} days after it arrived (minimum {MIN_SHELF_LIFE_DAYS})")

    return _route(result)


def _route(result: dict) -> dict:
    """The most serious route wins. Info-only issues never stop an automatic approval."""
    codes = {i["code"] for i in result["issues"]}
    blocking = {i["code"] for i in result["issues"] if i["severity"] == BLOCK}
    result["codes"] = sorted(codes)
    if codes & HUMAN_CODES:
        result["route"] = "human_review"
    elif codes & WAIT_CODES:
        result["route"] = "wait"
    elif blocking:
        result["route"] = "investigate"
    else:
        result["route"] = "auto_approve"
    return result
