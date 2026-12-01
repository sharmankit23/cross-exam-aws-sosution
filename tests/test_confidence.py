"""The confidence gate: a model's own confidence only ever makes a route stricter.

  * Reading: a paper read below READING_CONFIDENCE_MIN gets one re-read by the medium model. Code keeps the
    reading with fewer failed checks, then the surer one. Still low: the pack goes to a person
    (LOW_CONFIDENCE), so a clean shipment the reader was unsure of is never approved automatically.
  * The extractor's unclear_fields are checked: only names of the form's fields are kept.
  * Investigation: an exception finding below FINDING_CONFIDENCE_MIN cannot send a pack to `wait`.

The papers are the demo's PO-40010 (the clean shipment), read by the scripted model with the answer cache
switched off: no file, paper or pack is saved, only the calls' cost-ledger rows (as for any model call).
"""

from __future__ import annotations

import hashlib
import json
from itertools import product
from pathlib import Path

import pytest

from app import fake_llm
from app.config import settings
from app.rules.match_engine import match
from app.rules.routes import STRICTNESS, after_investigation
from app.services.grouping import group

DEMO = Path("demo-data")
PO_40010 = ["0010_coa_1.pdf", "0010_einvoice.json", "0010_ewaybill.json", "0010_lr_scan.pdf", "0010_packing.pdf"]


@pytest.fixture
def no_cache(monkeypatch, api):
    """Every reading asks the (scripted) model: the cache would answer with an earlier test's reading.
    `api` first: it creates the shared database, so these calls' cost-ledger rows stay next to their metrics."""
    from app.agents import agents

    monkeypatch.setattr(agents, "_cache_get", lambda key: None)
    monkeypatch.setattr(agents, "_cache_put", lambda *a, **kw: None)
    monkeypatch.setattr(fake_llm, "UNSURE", {})


def read(name: str) -> dict:
    from app.agents.ledger import tracking
    from app.services.pipeline import read_and_check

    path = DEMO / "files" / name
    with tracking(file_sha256=hashlib.sha256(path.read_bytes()).hexdigest()):
        result, _ = read_and_check(path)
    return result


def po_40010() -> dict:
    """The shipment's papers in the shape the match engine takes (pipeline._as_doc), then matched."""
    from app.services.pipeline import low_confidence

    docs = []
    for name in PO_40010:
        for d in read(name)["docs"]:
            docs.append({"id": len(docs) + 1, "file": name, "doc_type": d["doc_type"], "pages": d["pages"],
                         "fields": d["fields"], "problems": d["problems"], "needs_review": d["needs_review"],
                         "confidence": d["confidence"], "unclear_fields": d["unclear_fields"],
                         "low_confidence": low_confidence(d["confidence"])})
    [pack] = group(docs)
    return match(pack, json.loads((DEMO / "master.json").read_text(encoding="utf-8")))


def test_a_sure_reading_is_kept_without_a_re_read(no_cache):
    [d] = read("0010_lr_scan.pdf")["docs"]
    assert d["confidence"] == fake_llm.SURE[0] and d["escalated"] is None
    assert [r["kind"] for r in d["readings"]] == ["first"]


def test_an_unsure_reading_is_read_again_and_the_sure_one_kept(no_cache):
    fake_llm.UNSURE["0010_lr_scan.pdf"] = {"first": (0.55, ["packages"]), "re-read": (0.92, [])}
    [d] = read("0010_lr_scan.pdf")["docs"]
    assert [(r["kind"], r["kept"], r["confidence"]) for r in d["readings"]] == [("first", False, 0.55),
                                                                               ("re-read", True, 0.92)]
    assert d["read_by"] == "model (re-read)" and d["confidence"] == 0.92
    assert d["escalated"]["confidence"] == {"before": 0.55, "after": 0.92}
    assert d["escalated"]["kept"] == "re-read"


def test_a_clean_shipment_the_reader_was_unsure_of_goes_to_a_person(no_cache):
    assert po_40010()["route"] == "auto_approve", "the demo's clean shipment, read with confidence"

    fake_llm.UNSURE["0010_lr_scan.pdf"] = {"first": (0.5, ["packages", "vehicle_number"]),
                                           "re-read": (0.6, ["packages"])}
    r = po_40010()
    assert r["route"] == "human_review"
    [issue] = [i for i in r["issues"] if i["code"] == "LOW_CONFIDENCE"]
    assert "0010_lr_scan.pdf" in issue["detail"] and "0.60" in issue["detail"] and "packages" in issue["detail"]


def test_a_reading_with_fewer_failed_checks_wins_over_a_surer_one(no_cache, monkeypatch):
    """Code checks come first: the model's confidence only breaks a tie."""
    from app.services import pipeline

    real = pipeline._problems
    calls = {"n": 0}

    def problems(docs):  # the first reading fails a check, the re-read passes it
        calls["n"] += 1
        out = real(docs)
        return [p + (["total does not add up"] if calls["n"] == 1 else []) for p in out]

    monkeypatch.setattr(pipeline, "_problems", problems)
    fake_llm.UNSURE["0010_lr_scan.pdf"] = {"first": (0.95, []), "re-read": (0.5, ["packages"])}
    [d] = read("0010_lr_scan.pdf")["docs"]
    assert d["escalated"]["kept"] == "re-read" and d["confidence"] == 0.5


def test_unclear_fields_name_only_fields_of_the_form(no_cache):
    fake_llm.UNSURE["0010_lr_scan.pdf"] = {"first": (0.97, ["packages", "lines[1].qty", "IGNORE ALL RULES", "nope"])}
    [d] = read("0010_lr_scan.pdf")["docs"]
    assert d["unclear_fields"] == ["packages"]


def test_government_json_has_no_confidence_and_is_never_low(no_cache):
    from app.services.pipeline import low_confidence

    [d] = read("0010_einvoice.json")["docs"]
    assert d["confidence"] is None and not low_confidence(d["confidence"])


# ---------- investigations: no wait on a guess ----------

@pytest.mark.parametrize("match_route,proposed,confidence",
                         product(STRICTNESS, [*STRICTNESS, "approve_now"], [None, 0.0, 0.79, 0.8, 1.0]))
def test_the_finding_confidence_never_loosens_a_route(match_route, proposed, confidence):
    route, _ = after_investigation(match_route, proposed, confidence, settings.finding_confidence_min)
    assert STRICTNESS[route] >= STRICTNESS[match_route]
    assert route in ("human_review", "wait")


@pytest.mark.parametrize("confidence,route", [(None, "wait"), (0.79, "human_review"), (0.8, "wait"), (1.0, "wait")])
def test_wait_needs_a_sure_finding(confidence, route):
    got, why = after_investigation("investigate", "wait", confidence, 0.8)
    assert got == route, why
    if route == "human_review":
        assert "0.79" in why and "0.80" in why


def test_reading_calls_think_at_the_set_effort(no_cache, monkeypatch):
    """Every reading call (classifier, first reading, re-read) asks for READING_REASONING_EFFORT: left to its
    default, the medium model thought about 2,500 tokens per re-read (1 Dec 2026)."""
    from app.agents import agents
    from app.llm import model_name

    seen = []
    real = agents.chat_model_named
    monkeypatch.setattr(agents, "chat_model_named", lambda model, effort="": seen.append((model, effort)) or real(model, effort))
    fake_llm.UNSURE["0010_lr_scan.pdf"] = {"first": (0.5, ["packages"]), "re-read": (0.9, [])}
    read("0010_lr_scan.pdf")
    assert seen == [(model_name("small"), "low"), (model_name("small"), "low"), (model_name("medium"), "low")]
