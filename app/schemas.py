"""The forms: what we want to know about each kind of paper.

Field names match the answer key (demo-data/ground_truth.json), so a filled form can be
compared with it field by field. Government JSON fills Invoice and EwayBill;
the model fills any of the five, after the classifier has said which one.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class InvoiceLine(BaseModel):
    sku: str = ""
    description: str = ""
    hsn: str = ""
    qty_cartons: float = 0
    price_per_carton: float = 0
    amount: float = 0


class Invoice(BaseModel):
    supplier_name: str = ""
    supplier_gstin: str = ""
    buyer_gstin: str = ""
    invoice_number: str = ""
    invoice_date: str = ""
    po_number: str = ""
    eway_bill_number: str = ""
    vehicle_number: str = ""
    lines: list[InvoiceLine] = []
    subtotal: float = 0
    gst_rate: float = 0
    tax_amount: float = 0
    total: float = 0


class EwayItem(BaseModel):
    hsn: str = ""
    qty_cartons: float = 0
    taxable_value: float = 0


class EwayBill(BaseModel):
    eway_bill_number: str = ""
    generated_date: str = ""
    valid_until: str = ""
    supplier_gstin: str = ""
    recipient_gstin: str = ""
    invoice_number: str = ""
    vehicle_number: str = ""
    items: list[EwayItem] = []
    total_value: float = 0


class PackingLine(BaseModel):
    sku: str = ""
    qty_cartons: float = 0
    batch_number: str = ""
    gross_weight_kg: float = 0


class PackingList(BaseModel):
    supplier_name: str = ""
    supplier_gstin: str = ""
    packing_list_number: str = ""
    invoice_number: str = ""
    po_number: str = ""
    lines: list[PackingLine] = []
    total_cartons: float = 0
    total_weight_kg: float = 0


class LorryReceipt(BaseModel):
    transporter_name: str = ""
    lr_number: str = ""
    lr_date: str = ""
    vehicle_number: str = ""
    consignor_gstin: str = ""
    consignee_gstin: str = ""
    invoice_number: str = ""
    packages: float = 0
    weight_kg: float = 0


class QualityCertificate(BaseModel):
    lab_name: str = ""
    supplier_gstin: str = ""
    certificate_number: str = ""
    sku: str = ""
    batch_number: str = ""
    manufacture_date: str = ""
    expiry_date: str = ""
    result: str = ""


class Note(BaseModel):
    """A supplier's credit note (lowers what it claims) or debit note (raises it), against one invoice."""
    supplier_name: str = ""
    supplier_gstin: str = ""
    note_number: str = ""
    note_date: str = ""
    original_invoice_number: str = ""
    reason: str = ""
    amount: float = 0  # the full amount of the note, tax included


# One form per document type. "other" has no form: nothing is filled in for it.
FORMS: dict[str, type[BaseModel]] = {
    "invoice": Invoice,
    "packing_list": PackingList,
    "lorry_receipt": LorryReceipt,
    "eway_bill": EwayBill,
    "quality_certificate": QualityCertificate,
    "credit_note": Note,
    "debit_note": Note,
}

DocType = Literal["invoice", "packing_list", "lorry_receipt", "eway_bill", "quality_certificate",
                  "credit_note", "debit_note", "other"]


# ---------- what the classifier returns: which pages are which paper ----------

class Segment(BaseModel):
    doc_type: DocType
    first_page: int = Field(description="first page of this paper, counting from 1")
    last_page: int = Field(description="last page of this paper, counting from 1")


class Classification(BaseModel):
    segments: list[Segment] = Field(description="one entry per paper in the file, in page order")
