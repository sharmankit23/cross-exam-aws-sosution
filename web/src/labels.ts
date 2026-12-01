// Words a person reads on the screen, for the codes the API uses.
import type { Route, Status } from "./api";

export const ROUTE_LABEL: Record<Route, string> = {
  auto_approve: "Clean",
  investigate: "Investigate",
  human_review: "Person must review",
  wait: "Waiting",
};

export const ROUTE_HINT: Record<Route, string> = {
  auto_approve: "Every check passed. Within the automatic limit it is approved by the system; above it, a person approves it as it is.",
  investigate: "The papers disagree with each other or with the order. Check the issues before deciding.",
  human_review: "A paper tried to instruct the system, or could not be read reliably. Look at the originals.",
  wait: "Something has not arrived yet (the invoice or the goods). Nothing is payable until it does.",
};

export const STATUS_LABEL: Record<Status, string> = {
  open: "Needs a decision",
  approved: "Approved",
  rejected: "Rejected",
};

// The order fields appear in on the forms (app/schemas.py). PostgreSQL's JSONB does not keep key
// order (it sorts keys by length), so the screen puts them back in reading order.
const FIELD_ORDER = [
  "supplier_name", "lab_name", "transporter_name", "supplier_gstin", "consignor_gstin", "buyer_gstin",
  "consignee_gstin", "recipient_gstin", "invoice_number", "packing_list_number", "lr_number", "eway_bill_number",
  "certificate_number", "note_number", "invoice_date", "lr_date", "note_date", "generated_date", "valid_until",
  "original_invoice_number", "po_number", "vehicle_number", "sku", "description", "batch_number", "hsn",
  "manufacture_date", "expiry_date", "result", "qty_cartons", "packages", "price_per_carton", "amount",
  "taxable_value", "gross_weight_kg", "weight_kg", "subtotal", "gst_rate", "tax_amount", "total",
  "total_cartons", "total_weight_kg", "total_value", "reason", "lines", "items",
];

export function inFormOrder<T>(entries: [string, T][]): [string, T][] {
  const rank = (k: string) => (FIELD_ORDER.indexOf(k) + 1 || FIELD_ORDER.length + 1);
  return [...entries].sort((a, b) => rank(a[0]) - rank(b[0]));
}

export const DOC_LABEL: Record<string, string> = {
  invoice: "Invoice",
  packing_list: "Packing list",
  lorry_receipt: "Lorry receipt",
  eway_bill: "E-way bill",
  quality_certificate: "Quality certificate",
  credit_note: "Credit note",
  debit_note: "Debit note",
  other: "Other",
};
