"""Personal and banking details, masked by code before any model reads a paper or a tool result.

    mask(text) -> (the text with each value replaced by a label, {kind: how many})

What is masked, and how each is told apart from the numbers the system needs:

  [BANK ACCOUNT]  digits after "A/C", "Acct", "Account" (No / Number). Only there: a bare 9-18 digit rule
                  would also hit e-way bill numbers (12 digits) and invoice totals.
  [IFSC]          the code after "IFSC".
  [PAN]           ten characters, five letters, four digits, a letter, standing alone. A GSTIN holds its
                  owner's PAN INSIDE it (characters 3 to 12), and the matching needs GSTINs whole: the PAN
                  pattern needs a word boundary on both sides, which the GSTIN's own digits never give it.
  [EMAIL]         an e-mail or UPI address (name@bank).
  [PHONE]         digits after "Ph", "Phone", "Mobile", "Mob", "Tel", "Contact".

Why: no form, rule or tool uses these values (app/schemas.py), so a model never needs them, and they would
otherwise leave for the model provider with every paper. The original file is kept as it was (S3), for people.

What this cannot do: a picture (a scan, a phone photo) goes to the model as an image; its text is not
known to code, so it cannot be masked here.
"""

from __future__ import annotations

import re

_ACCOUNT_WORD = r"(?:a\s*/\s*c|acct|account)(?:\s*(?:no|number|num|#)\.?)?"
_PHONE_WORD = r"(?:ph|phone|mobile|mob|tel|telephone|contact)(?:\s*(?:no|number)\.?)?"

PATTERNS: list[tuple[str, re.Pattern, str]] = [
    # (kind, pattern, label). The value is the group `v`; the words before it stay, so a person reading the
    # masked text (or a model) still knows a bank account was there.
    ("bank_account", re.compile(rf"\b{_ACCOUNT_WORD}\s*[:.\-]?\s*(?P<v>\d[\d \-]{{6,22}}\d)", re.I), "[BANK ACCOUNT]"),
    ("ifsc", re.compile(r"\bIFSC(?:\s*code)?\s*[:.\-]?\s*(?P<v>[A-Z]{4}[A-Z0-9]{7})\b", re.I), "[IFSC]"),
    ("pan", re.compile(r"\b(?P<v>[A-Z]{5}[0-9]{4}[A-Z])\b"), "[PAN]"),
    ("email", re.compile(r"(?P<v>[\w.+\-]+@[A-Za-z][\w\-]*(?:\.[\w\-]+)*)"), "[EMAIL]"),
    ("phone", re.compile(rf"\b{_PHONE_WORD}\s*[:.\-]?\s*(?P<v>\+?\d[\d \-()]{{6,16}}\d)", re.I), "[PHONE]"),
]


def mask(text: str) -> tuple[str, dict[str, int]]:
    """(text with every value replaced by its label, how many of each kind were masked)."""
    counts: dict[str, int] = {}
    for kind, pattern, label in PATTERNS:
        def repl(m: re.Match, kind=kind, label=label) -> str:
            counts[kind] = counts.get(kind, 0) + 1
            start, end = m.span("v")
            return m.group(0)[: start - m.start()] + label + m.group(0)[end - m.start():]
        text = pattern.sub(repl, text)
    return text, counts
