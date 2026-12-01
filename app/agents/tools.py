"""The investigating agents' tools. All READ-ONLY; all bound to ONE pack.

`tools_for(pack_id)` builds the tools for one investigation. The pack id is fixed inside them: the
model never passes it, so it cannot look at (or be talked into looking at) a pack it was not given.
Tools that look beyond the pack (related papers, duplicates, history) start from this pack's papers.

Every tool returns JSON text. Money comes from the match engine and master data (plain code), never
from a model: `match_engine` is how an agent asks "what do we owe?".

Nothing here writes. Proposing a fix or drafting a supplier email are write actions (app/agents/resolver.py), where
they wait for a person. ERP export is never a tool.
"""

from __future__ import annotations

import json
from decimal import Decimal

from langchain_core.tools import StructuredTool
from sqlalchemy import select

from app.db.models import Decision, Document, GoodsReceipt, Pack, PastResolution, PurchaseOrder, Supplier
from app.db.session import session
from app.rules import normalize
from app.rules.match_engine import MIN_SHELF_LIFE_DAYS, MONEY


def _json(value) -> str:
    return json.dumps(value, default=lambda o: str(o) if isinstance(o, Decimal) else o.isoformat(), ensure_ascii=False)


def _paper(d: Document) -> dict:
    f = d.fields or {}
    keys = ("invoice_number", "po_number", "invoice_date", "supplier_gstin", "total", "eway_bill_number",
            "vehicle_number", "lr_number", "packages", "packing_list_number", "total_cartons", "certificate_number",
            "sku", "batch_number", "expiry_date", "result", "total_value", "note_number")
    return {"paper_id": d.id, "type": d.doc_type, "file": d.file.name, "pages": [d.page_from, d.page_to],
            "read_by": d.read_by, "key_fields": {k: f[k] for k in keys if f.get(k) not in (None, "", 0)},
            "problems": d.problems}


def _gstin(pack: Pack) -> str:
    for d in pack.documents:
        if d.doc_type == "invoice" and d.fields.get("supplier_gstin"):
            return normalize.code(d.fields["supplier_gstin"])
    return ""


def tools_for(pack_id: int, local: bool = False) -> dict[str, StructuredTool]:
    """The tools of one investigation, by name. Each agent gets the ones it needs.

    With a tool gateway configured (AGENT_TOOLS_GATEWAY_URL, in AgentCore Runtime) each tool keeps its name,
    description and arguments, and its body asks the gateway, with pack_id added by code (app/agents/gateway.py).
    local=True: the plain functions, always (the tool Lambda behind the gateway runs these)."""

    def pack_overview() -> str:
        """The shipment under investigation: supplier, PO, the issues the match engine found, the money
        (billed, payable, debit note) and every paper with its key fields. Start here."""
        with session() as s:
            p = s.get(Pack, pack_id)
            return _json({"pack_id": p.id, "po_number": p.po_number, "supplier": p.supplier, "route": p.match_route,
                          "issues": p.issues, "money": {"invoice_total": p.invoice_total, "notes": p.notes,
                                                        "billed": p.billed, "payable": p.payable,
                                                        "debit_note": p.debit_note},
                          "papers": [_paper(d) for d in sorted(p.documents, key=lambda d: d.id)]})

    def paper(paper_id: int) -> str:
        """Everything read from one paper of THIS shipment (its full form, lines included), and its checks."""
        with session() as s:
            d = s.get(Document, paper_id)
            if d is None or d.pack_id != pack_id:
                return _json({"error": f"paper {paper_id} is not part of shipment {pack_id}"})
            return _json({**_paper(d), "fields": d.fields})

    def match_engine() -> str:
        """Run the match engine (plain code) on this shipment now: issue codes, billed, payable, debit note.
        The only source of money amounts. Never compute amounts yourself."""
        from app.services.pipeline import match_pack

        with session() as s:
            r = match_pack(s, s.get(Pack, pack_id))
            return _json({k: r[k] for k in ("codes", "issues", "route", "invoice_total", "notes", "billed",
                                             "payable", "debit_note")})

    def tolerance_rules() -> str:
        """The rules the match engine applies to this shipment: price tolerance, rounding, shelf life."""
        with session() as s:
            sup = s.scalar(select(Supplier).where(Supplier.gstin == _gstin(s.get(Pack, pack_id))))
            return _json({"price_tolerance_pct": sup.price_tolerance_pct if sup else None,
                          "quantity_tolerance": "none: pay for the lowest of invoiced, ordered and received cartons",
                          "money_rounding_allowed_rupees": MONEY,
                          "min_shelf_life_days_on_arrival": MIN_SHELF_LIFE_DAYS,
                          "tax": "at the product's GST rate in master data, not the rate the invoice printed"})

    def po_grn_lookup() -> str:
        """This shipment's purchase order (lines, prices) and the goods receipts (GRN) the warehouse made for it."""
        with session() as s:
            p = s.get(Pack, pack_id)
            po_no = normalize.po(p.po_number or "")
            po = s.get(PurchaseOrder, po_no)
            grns = s.scalars(select(GoodsReceipt).where(GoodsReceipt.po_number == po_no)).all()
            return _json({"purchase_order": {"po_number": po.po_number, "supplier_code": po.supplier_code,
                                             "order_date": po.order_date, "lines": po.lines} if po else None,
                          "goods_receipts": [{"grn_number": g.grn_number, "received_date": g.received_date,
                                              "vehicle_no": g.vehicle_no, "lines": g.lines} for g in grns]})

    def supplier_history() -> str:
        """How earlier problems with THIS supplier were settled, and this supplier's shipments people decided."""
        with session() as s:
            p = s.get(Pack, pack_id)
            gstin = _gstin(p)
            past = s.scalars(select(PastResolution).where(PastResolution.supplier_gstin == gstin)).all()
            decided = s.execute(select(Pack.id, Pack.codes, Decision.decision, Decision.amount, Decision.note)
                                .join(Decision).where(Pack.supplier == p.supplier, Pack.id != p.id)).all()
            return _json({"supplier_gstin": gstin,
                          "past_resolutions": [{"case": r.id, "issue_codes": r.issue_codes, "summary": r.summary,
                                                "resolution": r.resolution, "debit_note_amount": r.debit_note_amount,
                                                "days_ago": r.days_ago} for r in past],
                          "decided_shipments": [{"pack_id": i, "codes": c, "decision": d, "amount": a, "note": n}
                                                for i, c, d, a, n in decided]})

    def similar_cases(description: str) -> str:
        """The 3 past cases (any supplier) most similar to a description of this problem, by meaning
        (pgvector). Describe the problem in a sentence or two, e.g. 'billed 500 cartons, received 475'."""
        from app.services.cases import similar

        with session() as s:
            return _json(similar(s, description, k=3))

    def duplicate_search(invoice_number: str) -> str:
        """Every invoice anywhere in the system whose number matches this one (ignoring spaces, dashes
        and letter case), with its shipment and whether that shipment was already decided."""
        key = normalize.invoice_key(invoice_number)
        with session() as s:
            rows = []
            for d in s.scalars(select(Document).where(Document.doc_type == "invoice")):
                if normalize.invoice_key(d.fields.get("invoice_number", "")) == key:
                    pk = d.pack
                    rows.append({"paper_id": d.id, "file": d.file.name, "pack_id": d.pack_id,
                                 "pack_status": pk.status if pk else None, "in_this_shipment": d.pack_id == pack_id,
                                 "supplier_gstin": d.fields.get("supplier_gstin"), "invoice_date": d.fields.get("invoice_date"),
                                 "total": d.fields.get("total"), "received": d.file.received_at})
            return _json({"invoice_key": key, "matches": rows})

    def find_related_docs() -> str:
        """Papers OUTSIDE this shipment that name the same PO, invoice number or e-way bill as a paper
        inside it: papers that may belong here but were grouped elsewhere."""
        with session() as s:
            p = s.get(Pack, pack_id)
            mine = {d.id for d in p.documents}
            keys = {(k, normalize.code(str(d.fields.get(k)))) for d in p.documents
                    for k in ("po_number", "invoice_number", "eway_bill_number") if d.fields.get(k)}
            out = []
            for d in s.scalars(select(Document).where(Document.id.not_in(mine))):
                shared = [k for k, v in keys if d.fields.get(k) and normalize.code(str(d.fields[k])) == v]
                if shared:
                    out.append({**_paper(d), "shares": shared, "pack_id": d.pack_id})
            return _json({"related_papers": out[:20]})

    fns = [pack_overview, paper, match_engine, tolerance_rules, po_grn_lookup, supplier_history, similar_cases,
           duplicate_search, find_related_docs]
    tools = {f.__name__: StructuredTool.from_function(f) for f in fns}
    from app.agents import gateway

    if local or not gateway.enabled():
        return tools
    return {name: gateway.remote(t, {"pack_id": pack_id}) for name, t in tools.items()}
