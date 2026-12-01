"""Group a shipment's papers: the union of strong keys.

No single number is on every paper:

  invoice        invoice no., PO, e-way bill no.
  packing list   invoice no., PO, a batch per line
  lorry receipt  invoice no.
  e-way bill     invoice no., e-way bill no.
  certificate    batch only

So papers are linked in a chain, and union-find follows it: two papers that share ANY strong
key are in the same pack, and so is everything linked to either of them. A certificate joins
its shipment through the packing list that names its batch.

Keys are exact (after normalize.form). Invoice and batch numbers are only unique per
supplier, so they carry the supplier's GSTIN; PO numbers (ours) and e-way bill numbers
(national) are unique on their own. Names, dates and amounts are never keys: they are not unique.
"""

from __future__ import annotations

from app.rules import normalize

# Which field holds the supplier's GSTIN on each kind of paper.
SUPPLIER_FIELD = {
    "invoice": "supplier_gstin",
    "packing_list": "supplier_gstin",
    "lorry_receipt": "consignor_gstin",
    "eway_bill": "supplier_gstin",
    "quality_certificate": "supplier_gstin",
    "credit_note": "supplier_gstin",
    "debit_note": "supplier_gstin",
}


def keys_of(doc: dict) -> set[str]:
    """The strong keys one paper carries, e.g. {'po:PO-40001', 'inv:29BRT...|TI61707'}."""
    f = doc["fields"]
    gstin = f.get(SUPPLIER_FIELD.get(doc["doc_type"], ""), "")
    keys = set()
    if f.get("po_number"):
        keys.add(f"po:{f['po_number']}")
    if f.get("eway_bill_number"):
        keys.add(f"ewb:{f['eway_bill_number']}")
    invoice_number = f.get("invoice_number") or f.get("original_invoice_number")  # a note names its invoice
    if gstin and invoice_number:
        keys.add(f"inv:{gstin}|{normalize.invoice_key(invoice_number)}")
    batches = [f.get("batch_number")] + [line.get("batch_number") for line in f.get("lines") or []]
    keys |= {f"batch:{gstin}|{b}" for b in batches if gstin and b}
    return keys


def group(docs: list[dict]) -> list[dict]:
    """Packs of papers: [{'docs': [...], 'keys': {...}, 'po_numbers': [...]}], biggest first.

    Every paper lands in exactly one pack; a paper that shares no key is a pack of its own.
    """
    parent = list(range(len(docs)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    owner: dict[str, int] = {}  # key -> first paper seen with it
    for i, doc in enumerate(docs):
        for key in keys_of(doc):
            if key in owner:
                parent[find(i)] = find(owner[key])  # union: same key, same pack
            else:
                owner[key] = i

    packs: dict[int, list[int]] = {}
    for i in range(len(docs)):
        packs.setdefault(find(i), []).append(i)

    out = []
    for members in packs.values():
        pack_docs = [docs[i] for i in members]
        keys = set().union(*(keys_of(d) for d in pack_docs))
        out.append({
            "docs": pack_docs,
            "keys": keys,
            "po_numbers": sorted(k[3:] for k in keys if k.startswith("po:")),
        })
    out.sort(key=lambda p: (p["po_numbers"] or ["~"], -len(p["docs"])))
    return out
