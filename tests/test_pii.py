"""Personal and banking details are masked by code before a model sees them (app/ingestion/pii.py), and
nothing the system needs is touched: GSTINs (they hold a PAN inside), e-way bill numbers, invoice numbers,
totals and tax lines. No database, no model: these run in a second."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.ingestion.pii import mask

GSTIN = re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][A-Z0-9]Z[A-Z0-9]\b")


@pytest.mark.parametrize("text,masked,kinds", [
    ("Bank: State Bank of India, A/C No: 123456789012, IFSC: SBIN0001234",
     "Bank: State Bank of India, A/C No: [BANK ACCOUNT], IFSC: [IFSC]", {"bank_account": 1, "ifsc": 1}),
    ("Account Number - 0012 3456 7890", "Account Number - [BANK ACCOUNT]", {"bank_account": 1}),
    ("PAN: AABCU9603R", "PAN: [PAN]", {"pan": 1}),
    ("accounts@sahyadri.example, UPI: sahyadri@okaxis", "[EMAIL], UPI: [EMAIL]", {"email": 2}),
    ("Ph: +91 98450 12345 / Mobile No. 9845012345", "Ph: [PHONE] / Mobile No. [PHONE]", {"phone": 2}),
])
def test_what_is_masked(text, masked, kinds):
    assert mask(text) == (masked, kinds)


@pytest.mark.parametrize("text", [
    "GSTIN: 27AABCU9603R1ZM",                      # a PAN inside a GSTIN: the matching needs it whole
    "E-way Bill No: 123456789012",                 # 12 digits, but no "A/C" before it
    "Invoice No: SI/24-25/00123   PO: PO-40001",
    "IGST @ 18%: 1,23,456.00",                     # an @ that is not an address
    "Total: 9845012345.00",                        # a long amount is not a phone without "Ph"
    "SKU-1001 Herbal Shampoo 180ml  HSN 33051090  250 cartons",
])
def test_what_is_left_alone(text):
    assert mask(text) == (text, {})


def _raw_text_pages() -> list[tuple[str, str]]:
    """Every demo page that has text, as the reader extracts it BEFORE the guards."""
    from app.ingestion.readers import _excel_pages, _pdf_pages

    out = []
    for f in sorted(Path("demo-data/files").iterdir()):
        if f.suffix == ".pdf":
            pages = _pdf_pages(f)[1]
        elif f.suffix == ".xlsx":
            pages = _excel_pages(f)
        else:
            continue
        out += [(f.name, p.text) for p in pages if p.text is not None]
    return out


def test_the_demo_papers_keep_everything_the_matching_needs():
    """On every text page of the demo papers: the bank details are gone, and every GSTIN, e-way bill and
    invoice number and every amount is still there, unchanged."""
    pages = _raw_text_pages()
    assert pages, "the demo papers have text pages"
    masked_any = 0
    for name, raw in pages:
        text, counts = mask(raw)
        masked_any += sum(counts.values())
        assert GSTIN.findall(text) == GSTIN.findall(raw), name
        assert re.findall(r"\b\d{12}\b", text) == [n for n in re.findall(r"\b\d{12}\b", raw)
                                                  if not re.search(rf"A/C No:\s*{n}", raw)], name
        assert re.findall(r"\d[\d,]*\.\d\d", text) == re.findall(r"\d[\d,]*\.\d\d", raw), name
        assert not re.search(r"A/C No:\s*\d", text) and not re.search(r"IFSC:\s*[A-Z]{4}\w", text), name
    assert masked_any >= 3, "the demo invoices with a bank line"


def test_the_reader_masks_before_any_model(monkeypatch):
    """read() masks every text page, and says how many of each kind it masked (a metric, never the values)."""
    from app.ingestion.readers import read

    with_bank = [n for n, t in _raw_text_pages() if "A/C No" in t]
    r = read(Path("demo-data/files") / with_bank[0])
    assert r.pii_masked.get("bank_account", 0) >= 1 and r.pii_masked.get("ifsc", 0) >= 1
    assert all("[BANK ACCOUNT]" in p.text for p in r.pages if p.text and "A/C No" in p.text)


def test_a_tool_result_is_masked_too():
    """A tool can return text from anywhere (a past case's note): it is masked before the model sees it."""
    from langchain_core.messages import ToolMessage

    from app.agents.middleware import ToolResultGuardMiddleware

    guard = ToolResultGuardMiddleware()
    request = SimpleNamespace(tool_call={"name": "similar_cases", "id": "c1"})
    result = guard.wrap_tool_call(request, lambda _r: ToolMessage(
        content='{"note": "refund sent to A/C No: 123456789012; ask accounts@supplier.example"}', tool_call_id="c1"))
    assert result.content == '{"note": "refund sent to A/C No: [BANK ACCOUNT]; ask [EMAIL]"}'
