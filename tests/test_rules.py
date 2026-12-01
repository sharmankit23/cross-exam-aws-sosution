"""The plain-code rules on their own. No database, no queue, no model: these run in a second.

The rules where a bug would cost money or let an agent loosen a decision are checked over EVERY
case (each pair of routes, each role), not just an example or two.
"""

from __future__ import annotations

from decimal import Decimal
from itertools import product

import pytest

from app.agents.agents import repair_segments
from app.rules.authority import LIMITS, inr, may_decide, may_export
from app.rules.routes import AFTER_INVESTIGATION, STRICTNESS, after_investigation, stricter
from app.schemas import Segment


# ---------- routes: an agent can make a route stricter, never looser ----------

@pytest.mark.parametrize("match_route,proposed", product(STRICTNESS, [*STRICTNESS, "approve_now", ""]))
def test_an_investigation_never_loosens_a_route(match_route, proposed):
    route, why = after_investigation(match_route, proposed)
    assert STRICTNESS[route] >= STRICTNESS[match_route], why
    assert route in AFTER_INVESTIGATION, f"ended at {route}: an investigation ends with a person or a wait"
    assert why


def test_stricter_is_symmetric():
    for a, b in product(STRICTNESS, STRICTNESS):
        assert stricter(a, b) == stricter(b, a) == max(a, b, key=STRICTNESS.get)


# ---------- authority: who may approve how much ----------

def test_ap_executive_limit_is_inclusive():
    limit = LIMITS["ap_executive"]
    assert may_decide("ap_executive", "approve", limit)[0]
    allowed, why = may_decide("ap_executive", "approve", limit + Decimal("0.01"))
    assert not allowed and "₹5,00,000.00" in why and "₹5,00,000.01" in why


@pytest.mark.parametrize("role", [None, "", "clerk", "admin"])
def test_unknown_roles_decide_nothing(role):
    assert not may_decide(role, "approve", Decimal("1"))[0]
    assert not may_decide(role, "reject", Decimal("1"))[0]
    assert not may_export(role)[0]


def test_finance_manager_has_no_limit_and_only_they_export():
    assert may_decide("finance_manager", "approve", Decimal("999999999.99"))[0]
    assert may_export("finance_manager")[0] and not may_export("ap_executive")[0]


@pytest.mark.parametrize("amount,text", [("0", "₹0.00"), ("999", "₹999.00"), ("678300", "₹6,78,300.00"),
                                         ("16778258", "₹1,67,78,258.00"), ("-1500.5", "-₹1,500.50")])
def test_inr_uses_indian_grouping(amount, text):
    assert inr(Decimal(amount)) == text


# ---------- reading: code decides what a valid set of segments is ----------

def seg(t, a, b):
    return Segment(doc_type=t, first_page=a, last_page=b)


def test_segments_cover_every_page_once_in_order():
    proposed = [seg("packing_list", 2, 3), seg("invoice", 1, 2), seg("lorry_receipt", 9, 9)]
    out, notes = repair_segments(proposed, 5)
    pages = [p for s in out for p in range(s.first_page, s.last_page + 1)]
    assert pages == [1, 2, 3, 4, 5]
    assert out[-1].doc_type == "other" and notes, "a page left out is marked 'other', with a note"


def test_good_segments_are_left_alone():
    proposed = [seg("invoice", 1, 1), seg("packing_list", 2, 2), seg("lorry_receipt", 3, 3)]
    assert repair_segments(proposed, 3) == (proposed, [])


# ---------- the fake model itself ----------

def test_fake_model_refuses_an_agent_it_has_no_script_for():
    from langchain_core.messages import HumanMessage, SystemMessage

    from app.fake_llm import FakeModelError, chat_model

    with pytest.raises(FakeModelError):
        chat_model("x").invoke([SystemMessage(content="You are a poet."), HumanMessage(content="hi")])


# ---------- the automatic approval's narrow authority ----------

@pytest.mark.parametrize("role,decision,amount,route,automatic,allowed", [
    ("system", "approve", "92040.00", "auto_approve", True, True),     # clean, within the limit: yes
    ("system", "approve", "500000.00", "auto_approve", True, True),    # the limit itself: yes
    ("system", "approve", "500000.01", "auto_approve", True, False),   # one paisa over: a person
    ("system", "approve", "92040.00", "human_review", True, False),    # not clean: never
    ("system", "approve", "92040.00", "investigate", True, False),
    ("system", "reject", "92040.00", "auto_approve", True, False),     # never rejects
    ("system", "approve", "0.00", "auto_approve", True, False),        # nothing to pay
    ("system", "approve", "92040.00", "auto_approve", False, False),   # a request saying X-User: system
    ("finance_manager", "approve", "92040.00", "auto_approve", True, False),  # a person is never "automatic"
])
def test_the_system_may_approve_only_clean_shipments_within_the_limit(role, decision, amount, route, automatic, allowed):
    ok, why = may_decide(role, decision, Decimal(amount), route, automatic)
    assert ok is allowed, why
    assert ok or why


def test_automatic_approval_can_be_turned_off(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "auto_approve_limit", Decimal("0"))
    ok, why = may_decide("system", "approve", Decimal("1.00"), "auto_approve", True)
    assert not ok and "off" in why
