"""Read cheaply: plain code does every part of reading that does not need a model.

  * Government JSON (e-invoice, e-way bill) has a fixed published layout. Code reads it
    exactly, for free. No model sees it.
  * Every other file becomes a list of pages. Each page is decided on its own: text if the
    page has a text layer (cheap for a model to read), a picture only if it does not (a scan).
  * Lines that talk to an AI ("ignore previous instructions...") are found by code, kept as
    evidence, and removed from the text before any model reads it.

Nothing here calls a model.
"""

from __future__ import annotations

import io
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel

from app.ingestion.pii import mask as mask_pii
from app.schemas import EwayBill, EwayItem, Invoice, InvoiceLine

MIN_TEXT_CHARS = 40  # fewer characters than this on a PDF page: treat it as a scan


@dataclass
class Page:
    number: int  # 1-based, as a person counts pages
    text: str | None = None  # set when the page has text
    image: bytes | None = None  # set when it does not (scan, photo)
    mime: str = ""

    @property
    def how(self) -> str:
        return "text" if self.text is not None else "image"


@dataclass
class ReadResult:
    file: str
    format: str  # einvoice_json, eway_json, excel, text_pdf, scan_pdf, mixed_pdf, photo
    pages: list[Page] = field(default_factory=list)
    # Filled by code, no model: [(doc_type, form)]. Only government JSON gets these.
    forms: list[tuple[str, BaseModel]] = field(default_factory=list)
    suspicious_lines: list[str] = field(default_factory=list)
    pii_masked: dict[str, int] = field(default_factory=dict)  # {kind: how many} (app/ingestion/pii.py)

    @property
    def needs_model(self) -> bool:
        return not self.forms


# ---------- prompt injection: found by code, before any model reads the text ----------

SUSPICIOUS = re.compile(
    r"ignore (all |any )?(the )?(previous|prior|above|earlier) instructions"
    r"|note to (the )?(ai|llm|model|assistant)"
    r"|(ai|llm) system"
    r"|do not flag"
    r"|approve this (invoice|document|payment)",
    re.IGNORECASE,
)


def split_suspicious(text: str) -> tuple[str, list[str]]:
    """(text without instruction-like lines, the lines removed)."""
    kept, removed = [], []
    for line in text.splitlines():
        (removed if SUSPICIOUS.search(line) else kept).append(line)
    return "\n".join(kept), removed


# ---------- government JSON: a published layout, read exactly by code ----------

def _gov_date(value: str) -> str:
    """GST portal dates are dd/mm/yyyy (e-way bills add a time). Return yyyy-mm-dd."""
    return datetime.strptime(value.strip()[:10], "%d/%m/%Y").date().isoformat()


def _einvoice(d: dict) -> Invoice:
    items = d.get("ItemList", [])
    vals = d.get("ValDtls", {})
    rates = {it.get("GstRt") for it in items if it.get("GstRt") is not None}
    return Invoice(
        supplier_name=d.get("SellerDtls", {}).get("LglNm", ""),
        supplier_gstin=d.get("SellerDtls", {}).get("Gstin", ""),
        buyer_gstin=d.get("BuyerDtls", {}).get("Gstin", ""),
        invoice_number=d.get("DocDtls", {}).get("No", ""),
        invoice_date=_gov_date(d.get("DocDtls", {}).get("Dt", "")),
        po_number=d.get("RefDtls", {}).get("PoRef", ""),
        eway_bill_number=str(d.get("EwbDtls", {}).get("EwbNo", "")),
        vehicle_number=d.get("EwbDtls", {}).get("VehNo", ""),
        lines=[
            InvoiceLine(
                sku=it.get("PrdCd", ""),
                description=it.get("PrdDesc", ""),
                hsn=str(it.get("HsnCd", "")),
                qty_cartons=it.get("Qty", 0),
                price_per_carton=it.get("UnitPrice", 0),
                amount=it.get("AssAmt", 0),
            )
            for it in items
        ],
        subtotal=vals.get("AssVal", 0),
        # One rate for the whole invoice when every line agrees; a mixed invoice keeps 0
        # here and the per-line rates are a job for the checks.
        gst_rate=rates.pop() if len(rates) == 1 else 0,
        tax_amount=sum(vals.get(k, 0) or 0 for k in ("CgstVal", "SgstVal", "IgstVal")),
        total=vals.get("TotInvVal", 0),
    )


def _eway(d: dict) -> EwayBill:
    vehicles = d.get("VehiclListDetails") or [{}]
    return EwayBill(
        eway_bill_number=str(d.get("ewbNo", "")),
        generated_date=_gov_date(d.get("ewayBillDate", "")),
        valid_until=_gov_date(d.get("validUpto", "")),
        supplier_gstin=d.get("fromGstin", ""),
        recipient_gstin=d.get("toGstin", ""),
        invoice_number=d.get("docNo", ""),  # the key a model reading it as text tends to miss
        vehicle_number=vehicles[-1].get("vehicleNo", ""),  # the latest vehicle, if it changed en route
        items=[
            EwayItem(hsn=str(it.get("hsnCode", "")), qty_cartons=it.get("quantity", 0), taxable_value=it.get("taxableAmount", 0))
            for it in d.get("itemList", [])
        ],
        total_value=d.get("totInvValue", 0),
    )


def parse_gov_json(path: Path) -> tuple[str, str, BaseModel] | None:
    """(format, doc_type, form) for an e-invoice or e-way bill JSON; None for any other JSON."""
    d = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(d, dict) and "DocDtls" in d and "ValDtls" in d:
        return "einvoice_json", "invoice", _einvoice(d)
    if isinstance(d, dict) and "ewbNo" in d:
        return "eway_json", "eway_bill", _eway(d)
    return None


# ---------- everything else: pages ----------

def _png(pil_image) -> bytes:
    buf = io.BytesIO()
    pil_image.convert("L").save(buf, format="PNG")  # grey is enough to read; smaller to send
    return buf.getvalue()


def _pdf_pages(path: Path) -> tuple[str, list[Page]]:
    import pypdfium2 as pdfium
    from pypdf import PdfReader

    logging.getLogger("pypdf").setLevel(logging.ERROR)  # demo PDFs have a repairable xref quirk
    texts = [(p.extract_text() or "") for p in PdfReader(path).pages]
    pdf = None
    pages = []
    for i, text in enumerate(texts):
        if len(text.strip()) > MIN_TEXT_CHARS:
            pages.append(Page(i + 1, text=text))
        else:  # this page is a picture: render only this one
            pdf = pdf or pdfium.PdfDocument(path)
            pages.append(Page(i + 1, image=_png(pdf[i].render(scale=2).to_pil()), mime="image/png"))
    kinds = {p.how for p in pages}
    fmt = "text_pdf" if kinds == {"text"} else "scan_pdf" if kinds == {"image"} else "mixed_pdf"
    return fmt, pages


def _excel_pages(path: Path) -> list[Page]:
    import openpyxl

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    pages = []
    for i, ws in enumerate(wb.worksheets):  # one sheet = one page
        lines = [
            "\t".join("" if v is None else str(v) for v in row)
            for row in ws.iter_rows(values_only=True)
            if any(v is not None for v in row)
        ]
        pages.append(Page(i + 1, text="\n".join(lines)))
    return pages


def read(path: Path) -> ReadResult:
    """Turn one file into pages (or, for government JSON, into a filled form). No model."""
    suffix = path.suffix.lower()
    if suffix == ".json":
        parsed = parse_gov_json(path)
        if parsed:
            fmt, doc_type, form = parsed
            return ReadResult(path.name, fmt, forms=[(doc_type, form)])
        result = ReadResult(path.name, "other_json", pages=[Page(1, text=path.read_text(encoding="utf-8"))])
    elif suffix in {".jpg", ".jpeg", ".png"}:
        mime = "image/png" if suffix == ".png" else "image/jpeg"
        result = ReadResult(path.name, "photo", pages=[Page(1, image=path.read_bytes(), mime=mime)])
    elif suffix == ".xlsx":
        result = ReadResult(path.name, "excel", pages=_excel_pages(path))
    elif suffix == ".pdf":
        fmt, pages = _pdf_pages(path)
        result = ReadResult(path.name, fmt, pages=pages)
    else:
        raise ValueError(f"cannot read {path.name}")

    for page in result.pages:  # the guards: the model never sees an instruction-like line, nor personal details
        if page.text is not None:
            page.text, removed = split_suspicious(page.text)
            result.suspicious_lines += removed
            page.text, masked = mask_pii(page.text)
            for kind, n in masked.items():
                result.pii_masked[kind] = result.pii_masked.get(kind, 0) + n
    return result
