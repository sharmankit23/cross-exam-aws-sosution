"""The whole system, end to end, through the API, with the scripted fake model.

The month-end story:

  1. upload all 51 demo files as one batch -> the reader tasks, then one grouping task
  2. ten shipments, each with the issue codes the data generator planted (ground_truth.json)
  3. the agents investigate; code keeps every route as strict as the match engine's, or stricter
  4. the resolver proposes; an AP executive is refused over her limit and NOTHING changes;
     the finance manager approves; the agent resumes from its checkpoint and drafts an email
  5. a rejected proposal is not proposed again, and decides nothing
  6. the export: finance manager only, each approved invoice exactly once
  7. no call reached a real model

Each part of the story that CHANGES something is a fixture (`month_end`, `approved_40002`,
`rejected_40001`): it runs once, the first time a test needs it, and records what happened. Each
test asks for the parts it needs and checks the record. So any test runs alone (`-k export`) or in
any order: the export test asks for `approved_40002`, and pytest runs the upload and the approval first.

What this proves: the plumbing (queues, tasks, leases, middleware, tools, checkpoints, role limits,
export) works together. What it cannot prove: that a real model reads or reasons well.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path

import pytest

from tests.conftest import as_user

DEMO = Path("demo-data")
TRUTH = json.loads((DEMO / "ground_truth.json").read_text(encoding="utf-8"))
STRICTNESS = ["auto_approve", "investigate", "wait", "human_review"]  # app/rules/routes.py


def packs_by_po(api) -> dict[str, dict]:
    return {p["po_number"]: p for p in api.get("/packs").json()}


def pack(api, po: str) -> dict:
    return api.get(f"/packs/{packs_by_po(api)[po]['id']}").json()


def answer(api, res_id: int, user: str, *answers: dict):
    return api.post(f"/resolutions/{res_id}/answer", json={"answers": list(answers)}, headers=as_user(user))


# ---------- the story: each part runs once, when a test first needs it ----------

@pytest.fixture(scope="module")
def month_end(api, queue) -> dict:
    """Upload all demo files as one batch and run every message it leads to, as the Lambdas would."""
    files = sorted((DEMO / "files").iterdir())
    r = api.post("/batches", files=[("files", (f.name, f.read_bytes())) for f in files],
                 data={"name": "month end (test)", "priority": "normal"}, headers=as_user("meera"))
    assert r.status_code == 202, r.text
    sent = list(queue.pending)
    ran = queue.drain()
    return {"batch": r.json(), "sent_by_upload": sent, "ran": ran}


@pytest.fixture(scope="module")
def approved_40002(api, queue, month_end) -> dict:
    """PO-40002 (payable above ₹5,00,000): Meera tries, Arjun approves, then the supplier email."""
    rec: dict = {"before": pack(api, "PO-40002")}
    res_id = rec["before"]["resolution"]["id"]
    rec["meera"] = answer(api, res_id, "meera", {"type": "approve"})
    rec["queued_after_refusal"] = list(queue.pending)
    rec["after_refusal"] = pack(api, "PO-40002")
    rec["arjun"] = answer(api, res_id, "arjun", {"type": "approve"})
    rec["after_approval"] = pack(api, "PO-40002")
    queue.drain()  # the agent resumes from its checkpoint
    rec["after_resume"] = pack(api, "PO-40002")
    rec["email"] = answer(api, res_id, "meera", {"type": "approve"})
    queue.drain()
    rec["after"] = pack(api, "PO-40002")
    return rec


@pytest.fixture(scope="module")
def rejected_40001(api, queue, month_end) -> dict:
    before = pack(api, "PO-40001")
    r = answer(api, before["resolution"]["id"], "meera",
               {"type": "reject", "message": "check the GRN with the warehouse first"})
    queue.drain()
    return {"before": before, "answer": r, "after": pack(api, "PO-40001")}


# ---------- the checks ----------

def test_1_upload_reads_every_file_then_groups_once(api, month_end):
    sent = month_end["sent_by_upload"]
    assert len(sent) == 51 and {t.task for t in sent} == {"read_file"}
    assert {t.queue for t in sent} == {"reader.normal"}  # the batch's priority picks the queue

    groupings = [t for t in month_end["ran"] if t.task == "group_batch"]
    assert len(groupings) == 1, "exactly one reader (the one that read the last file) hands the batch on"
    assert groupings[0].queue == "agent.normal"

    b = api.get(f"/batches/{month_end['batch']['id']}").json()
    assert b["status"] == "done" and b["counts"]["read"] == 51 and b["counts"]["failed"] == 0
    stats = api.get("/stats").json()
    assert stats["files"] == 51
    assert stats["papers"] == sum(len(f["segments"]) for f in TRUTH["files"])  # 55: bundles were split


def test_2_each_shipment_has_the_planted_problems(api, month_end):
    packs = packs_by_po(api)
    for ship in TRUTH["shipments"]:
        p = packs[ship["po_number"]]
        expected = set(ship["expected_issue_codes"])
        assert expected <= set(p["codes"]), f"{ship['po_number']}: expected {expected}, got {p['codes']}"
        if not expected:
            assert p["match_route"] == "auto_approve", ship["po_number"]
    # The match engine's money, read perfectly: the same total as a real model's run.
    assert sum(Decimal(p["payable"]) for p in packs.values()) == Decimal("16778258.00")


def test_3_investigations_never_loosen_a_route(api, month_end):
    for po, p in packs_by_po(api).items():
        inv = api.get(f"/packs/{p['id']}").json()["investigation"]
        if p["match_route"] != "investigate":
            assert inv is None, f"{po}: only `investigate` packs are investigated"
            continue
        assert inv and inv["status"] == "done", f"{po}: {inv}"
        assert STRICTNESS.index(p["route"]) >= STRICTNESS.index(p["match_route"]), po
        assert p["route"] in ("human_review", "wait"), f"{po}: an investigation ends with a person or a wait"
        assert inv["finding"]["verdict"]["summary"]
    assert pack(api, "PO-40005")["route"] == "wait"  # the missing certificate


def test_4_role_limits_then_resume_from_checkpoint(approved_40002):
    rec = approved_40002
    res = rec["before"]["resolution"]
    assert res["status"] == "waiting" and [a["name"] for a in res["pending"]] == ["propose_fix"]
    assert res["pending"][0]["args"]["action"] == "pay_adjusted"

    assert rec["meera"].status_code == 403
    assert rec["queued_after_refusal"] == [], "a refused answer must not resume the agent"
    assert rec["after_refusal"]["decisions"] == [] and rec["after_refusal"]["resolution"]["status"] == "waiting"

    assert rec["arjun"].status_code == 200, rec["arjun"].text
    p = rec["after_approval"]
    assert [d["decision"] for d in p["decisions"]] == ["approve"]
    assert Decimal(p["decisions"][0]["amount"]) == Decimal(p["payable"]), "the amount is the match engine's"

    assert [a["name"] for a in rec["after_resume"]["resolution"]["pending"]] == ["draft_supplier_email"]
    assert rec["email"].status_code == 200, rec["email"].text
    p = rec["after"]
    assert p["resolution"]["status"] == "done"
    assert len(p["emails"]) == 1 and p["emails"][0]["to_address"], "recipient from master data"


def test_5_a_rejected_proposal_decides_nothing(rejected_40001):
    rec = rejected_40001
    assert rec["before"]["resolution"]["status"] == "waiting"
    assert rec["answer"].status_code == 200, rec["answer"].text
    p = rec["after"]
    assert p["resolution"]["status"] == "done" and p["resolution"]["pending"] == []
    assert p["decisions"] == [] and p["status"] == "open"


@pytest.fixture(scope="module")
def exported(api, approved_40002) -> dict:
    return {"meera": api.post("/exports", headers=as_user("meera")),
            "first": api.post("/exports", headers=as_user("arjun")),
            "again": api.post("/exports", headers=as_user("arjun"))}


def test_6_export_each_approval_once_finance_manager_only(api, exported):
    assert exported["meera"].status_code == 403
    first = exported["first"]
    assert first.status_code == 201, first.text
    approved = [p for p in packs_by_po(api).values() if p["status"] == "approved"]
    assert first.json()["export"]["rows"] == len(approved) >= 1
    again = exported["again"]
    assert again.status_code == 200 and again.json()["export"] is None


def test_7_no_call_reached_a_real_model(month_end):
    from sqlalchemy import select

    from app.db.models import LLMCall
    from app.db.session import session

    with session() as s:
        models = set(s.scalars(select(LLMCall.model)))
    assert models and all(m.startswith("fake:") for m in models), models


# ---------- the audit log ----------

def audit(api, **filters) -> list[dict]:
    return api.get("/audit", params={"limit": 1000, **filters}).json()


def test_8_refused_attempts_are_in_the_audit_log(api, approved_40002, exported):
    pid = approved_40002["before"]["id"]
    [stopped] = audit(api, outcome="refused", action="pack.approve", pack_id=pid)
    assert stopped["actor"] == "meera" and stopped["actor_role"] == "ap_executive"
    assert "₹5,00,000.00" in stopped["reason"] and stopped["details"]["payable"] == approved_40002["before"]["payable"]
    [export_stopped] = audit(api, outcome="refused", action="export.create")
    assert export_stopped["actor"] == "meera" and "finance manager" in export_stopped["reason"]


def test_9_every_change_is_in_the_audit_log_with_its_request(api, month_end, approved_40002, exported):
    pid = approved_40002["before"]["id"]
    done = {a["action"]: a for a in audit(api, outcome="done", pack_id=pid)}
    assert {"pack.route", "resolution.answer", "pack.approve", "email.queue"} <= set(done)
    approve = done["pack.approve"]
    assert approve["actor"] == "arjun" and approve["details"]["via"] == "agent proposal"
    assert approve["details"]["amount"] == approved_40002["after"]["payable"]
    # the audit row and the API's log lines share one id: the X-Request-ID of Arjun's answer
    assert approve["request_id"] == approved_40002["arjun"].headers["x-request-id"]
    assert done["pack.route"]["actor"] == "system" and done["pack.route"]["reason"]

    investigated = [p for p in packs_by_po(api).values() if p["match_route"] == "investigate"]
    assert len(audit(api, action="pack.route")) == len(investigated), "one route row per investigated pack"
    [upload] = [a for a in audit(api, action="batch.upload") if a["object_id"] == month_end["batch"]["id"]]
    assert upload["actor"] == "meera" and upload["details"]["files"] == 51
    [exp] = audit(api, action="export.create", outcome="done")
    assert exp["actor"] == "arjun" and exp["object_id"] == exported["first"].json()["export"]["id"]
    # the same rows on the pack's own page
    assert [a["id"] for a in api.get(f"/packs/{pid}").json()["audit"]] == sorted(
        a["id"] for a in audit(api, pack_id=pid))


def test_10_the_audit_log_cannot_be_changed(month_end):
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    from app.db.session import session

    for sql in ("UPDATE audit_events SET actor = 'someone else'", "DELETE FROM audit_events",
                "TRUNCATE audit_events"):
        with session() as s, pytest.raises(DBAPIError, match="append-only"):
            s.execute(text(sql))


# ---------- the numbers the processes recorded ----------

def _points(name: str) -> list[tuple[dict, float]]:
    from app.observability.metrics import collected

    return collected().get(name, [])


def test_11_every_model_call_is_counted_once(month_end):
    from sqlalchemy import func, select

    from app.db.models import LLMCall
    from app.db.session import session

    with session() as s:
        ledger = dict(s.execute(select(LLMCall.agent, func.count()).group_by(LLMCall.agent)).all())
    counted: dict[str, float] = {}
    for labels, n in _points("crossexam.llm.calls"):
        counted[labels["agent"]] = counted.get(labels["agent"], 0) + n
    assert counted == ledger, "the metric and the cost ledger count the same calls"


def test_12_tasks_are_timed(month_end):
    runs = {labels["task"]: n for labels, n in _points("crossexam.task.duration") if labels["state"] == "SUCCESS"}
    assert runs["crossexam.read_file"] >= 51 and runs["crossexam.group_batch"] >= 1


def test_13_no_label_holds_an_id(api, approved_40002, exported):
    """Every distinct label value is a separate series (paid per month on CloudWatch): ids never."""
    routes = {labels.get("http.route") for labels, _ in _points("http.server.request.duration")}  # FastAPI's own
    assert "/packs/{pack_id}" in routes and "/resolutions/{res_id}/answer" in routes
    assert not routes & {"/livez", "/readyz", "/health"}, "health polls are left out"
    from app.observability.metrics import collected

    numbers_allowed = {"http.response.status_code", "server.port"}  # a small fixed set, not ids
    for name, points in collected().items():
        for labels, _ in points:
            for key, value in labels.items():
                if key in numbers_allowed:
                    continue
                # an id is a whole number, alone or as a path segment (/packs/4); model names like
                # google/gemini-2.5-pro are fine
                assert not re.search(r"(^|/)\d+($|/)", str(value)), f"{name} has an id in label {key}={value}"
    refused = {labels["action"]: n for labels, n in _points("crossexam.audit.refused")}
    assert refused.get("pack.approve", 0) >= 1 and refused.get("export.create", 0) >= 1


# ---------- traces ----------

def _spans():
    from app.observability.tracing import finished_spans

    return finished_spans()


def _trace_of(span, spans):
    return [s for s in spans if s.context.trace_id == span.context.trace_id]


def test_14_each_file_is_its_own_trace_linked_to_the_upload(month_end):
    spans = _spans()
    [upload] = [s for s in spans if s.name == "POST /batches"]  # FastAPI's own server span
    reads = [s for s in spans if s.name == "crossexam.read_file" and s.attributes.get("crossexam.batch_id")
             == month_end["batch"]["id"]]
    assert len(reads) == 51
    assert len({s.context.trace_id for s in reads}) == 51, "one trace per file"
    for s in reads:
        assert s.parent is None, "a task starts its own trace"
        # linked to the upload's trace (to the span that sent it: FastAPI's endpoint span inside POST /batches)
        assert [link.context.trace_id for link in s.links] == [upload.context.trace_id], "linked to the upload"
        assert s.attributes["crossexam.file"] and s.attributes["crossexam.status"] == "read"
    # inside a file's trace: the reading agents and their model calls, children of the task span
    bundle = next(s for s in reads if s.attributes["crossexam.file"] == "0001_bundle_scan.pdf")
    names = [s.name for s in _trace_of(bundle, spans)]
    assert names.count("invoke_agent classifier") == 1 and names.count("invoke_agent extractor") == 3
    assert sum(n.startswith("chat fake:") for n in names) == 4


def test_15_an_investigation_trace_shows_who_did_what(api, month_end):
    from sqlalchemy import func, select

    from app.db.models import LLMCall
    from app.db.session import session

    spans = _spans()
    pid = packs_by_po(api)["PO-40007"]["id"]  # e-way value: supervisor -> reconciler and exception agent
    [task] = [s for s in spans if s.name == "crossexam.investigate_pack" and s.attributes.get("crossexam.pack_id") == pid]
    tree = _trace_of(task, spans)
    by_id = {s.context.span_id: s for s in tree}

    def parent_name(s):
        return by_id[s.parent.span_id].name if s.parent else None

    [exception] = [s for s in tree if s.name == "invoke_agent exception"]
    assert parent_name(exception) == "execute_tool ask_exception_agent", "a sub-agent nests inside its tool call"
    assert parent_name(by_id[exception.parent.span_id]) == "invoke_agent supervisor"
    chats = [s for s in tree if s.name.startswith("chat ")]
    assert all(s.attributes["gen_ai.usage.input_tokens"] > 0 for s in chats)
    with session() as s:
        ledger = s.scalar(select(func.count()).select_from(LLMCall).where(
            LLMCall.pack_id == pid, LLMCall.agent.in_(("supervisor", "reconciler", "exception"))))
    assert len(chats) == ledger, "every model call of the investigation is in its trace"
    tools = {s.attributes["gen_ai.tool.name"] for s in tree if s.name.startswith("execute_tool ")}
    assert {"pack_overview", "match_engine", "ask_reconciler", "ask_exception_agent"} <= tools


def test_16_a_resumed_agent_links_to_the_person_who_answered(approved_40002):
    spans = _spans()
    answers = {s.context.trace_id for s in spans if s.name == "POST /resolutions/{res_id}/answer"}
    resumes = [s for s in spans if s.name == "crossexam.resolve_pack"
               and any(link.context.trace_id in answers for link in s.links)]
    assert len(resumes) >= 2, "after Arjun's approval and after the email's approval"


def test_17_spans_carry_no_paper_text(month_end):
    for s in _spans():
        for key, value in (s.attributes or {}).items():
            assert not (isinstance(value, str) and len(value) > 200), f"{s.name}: {key} is {len(value)} characters"


# ---------- clean shipments approved automatically ----------

def test_18_the_clean_shipment_is_approved_by_the_system(api, month_end):
    p = pack(api, "PO-40010")  # the one clean shipment: ₹92,040.00, within the ₹5,00,000.00 limit
    assert p["route"] == "auto_approve" and p["status"] == "approved"
    [d] = p["decisions"]
    assert d["decided_by"] == "system" and Decimal(d["amount"]) == Decimal(p["payable"]) == Decimal("92040.00")
    [row] = [a for a in p["audit"] if a["action"] == "pack.approve"]
    assert row["actor"] == "system" and row["actor_role"] == "system" and row["details"]["via"] == "automatic"
    # every other shipment has issues: none was approved automatically
    others = [x for x in packs_by_po(api).values() if x["po_number"] != "PO-40010"]
    assert all(api.get(f"/packs/{x['id']}").json()["decisions"][:1] == [] or
               api.get(f"/packs/{x['id']}").json()["decisions"][0]["decided_by"] != "system" for x in others)


def test_19_nobody_can_decide_as_the_system(api, month_end):
    assert "system" not in [u["name"] for u in api.get("/users").json()], "not offered on the screen"
    pid = packs_by_po(api)["PO-40003"]["id"]
    r = api.post(f"/packs/{pid}/decision", json={"decision": "approve", "note": "looks fine"}, headers=as_user("system"))
    assert r.status_code == 403 and "automatic approval" in r.json()["detail"]
    [row] = audit(api, outcome="refused", actor="system", pack_id=pid)
    assert row["action"] == "pack.approve"


# ---------- what the reference build tested and we did not; trace links ----------

@pytest.fixture(scope="module")
def reuploaded(api, queue, month_end) -> dict:
    """The same 51 files again, as a second batch (someone uploads month end twice)."""
    from sqlalchemy import func, select

    from app.db.models import Investigation, LLMCall, Resolution
    from app.db.session import session

    def counts():
        with session() as s:
            return {"calls": s.scalar(select(func.count()).select_from(LLMCall)),
                    "investigations": s.scalar(select(func.count()).select_from(Investigation)),
                    "resolutions": s.scalar(select(func.count()).select_from(Resolution))}

    before, packs_before = counts(), packs_by_po(api)
    files = sorted((DEMO / "files").iterdir())
    r = api.post("/batches", files=[("files", (f.name, f.read_bytes())) for f in files],
                 data={"name": "month end, again", "priority": "normal"}, headers=as_user("meera"))
    queue.drain()
    return {"response": r, "before": before, "after": counts(), "packs_before": packs_before,
            "packs_after": packs_by_po(api)}


def test_20_a_reupload_is_recognised_not_read_again(api, reuploaded):
    assert reuploaded["response"].status_code == 202
    b = api.get(f"/batches/{reuploaded['response'].json()['id']}").json()
    assert b["status"] == "done" and b["counts"]["known"] == 51 and b["counts"]["read"] == 0
    assert reuploaded["after"] == reuploaded["before"], "no model call, no new investigation or proposal"
    keep = ("route", "status", "payable", "codes")
    assert {po: {k: p[k] for k in keep} for po, p in reuploaded["packs_after"].items()} ==            {po: {k: p[k] for k in keep} for po, p in reuploaded["packs_before"].items()}, "the shipments are unchanged"


def test_21_the_injected_shipment_goes_to_a_person_not_an_agent(api, month_end):
    p = pack(api, "PO-40008")  # a paper with a line addressed to the AI
    assert "SUSPICIOUS_CONTENT" in p["codes"] and p["match_route"] == p["route"] == "human_review"
    assert p["investigation"] is None and p["resolution"] is None, "no agent ever looked at it"
    assert p["decisions"] == [] or p["decisions"][0]["decided_by"] != "system"
    removed = {labels["where"]: n for labels, n in _points("crossexam.injection.lines")}
    assert removed.get("paper", 0) >= 1, "the removed line is counted"


def test_22_rows_link_to_their_traces(api, month_end, approved_40002):
    spans = _spans()
    reads = {s.attributes["crossexam.batch_item_id"]: format(s.context.trace_id, "032x")
             for s in spans if s.name == "crossexam.read_file" and "crossexam.batch_item_id" in s.attributes}
    items = api.get(f"/batches/{month_end['batch']['id']}").json()["items"]
    assert all(i["trace_url"] == f"http://traces.test/{reads[i['id']]}" for i in items)

    pid = packs_by_po(api)["PO-40007"]["id"]
    [task] = [s for s in spans if s.name == "crossexam.investigate_pack" and s.attributes.get("crossexam.pack_id") == pid]
    assert pack(api, "PO-40007")["investigation"]["trace_url"].endswith(format(task.context.trace_id, "032x"))

    urls = approved_40002["after"]["resolution"]["trace_urls"]
    assert len(urls) == 3 and len(set(urls)) == 3, "the proposal and two resumes, each its own trace"


def test_23_a_failed_investigation_can_be_asked_again_once(api, queue, month_end):
    """A failed investigation (say, the tool gateway refused) is not stuck: a person asks again, the same row
    goes back to queued, and a second click sends nothing more. A done one is not run again."""
    from app.db.models import Investigation
    from app.db.session import session

    done = next(p for po, p in packs_by_po(api).items()
                if p["match_route"] == "investigate" and p["status"] == "open" and po not in ("PO-40001", "PO-40002"))
    inv_id = pack(api, done["po_number"])["investigation"]["id"]
    assert api.post(f"/packs/{done['id']}/investigate").status_code == 202
    assert not queue.pending, "a done investigation is not run again"

    with session() as s:
        inv = s.get(Investigation, inv_id)
        inv.status, inv.error = "failed", "GatewayError: the tool gateway refused pack_overview: 400"
        s.commit()
    r = api.post(f"/packs/{done['id']}/investigate")
    assert r.status_code == 202, r.text
    assert api.post(f"/packs/{done['id']}/investigate").status_code == 202
    assert len(queue.pending) == 1, "two clicks, one message"
    assert pack(api, done["po_number"])["investigation"]["status"] == "queued"
    queue.drain()
    after = pack(api, done["po_number"])["investigation"]
    assert (after["id"], after["status"], after["error"]) == (inv_id, "done", "")


def test_24_the_numbers_view_matches_the_database(api, month_end, approved_40002, rejected_40001):
    """GET /numbers (the screen's Numbers view): the same counts as /stats and the tables, split into what
    happened in the window and where things stand now; the window leaves older calls out."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import func, select

    from app.db.models import Document, LLMCall
    from app.db.session import session
    from app.services.numbers import numbers

    n, stats = api.get("/numbers", params={"hours": 24}).json(), api.get("/stats").json()
    assert n["window"]["hours"] == 24
    assert n["now"]["shipments"] == stats["packs"] and n["now"]["open"] == stats["by_status"].get("open", 0)
    assert {r: sum(v.values()) for r, v in n["now"]["by_route"].items()} == stats["by_route"]
    assert n["cost"]["calls"] == stats["ledger"]["calls"] and n["cost"]["total_usd"] == stats["ledger"]["cost_usd"]
    assert {a["name"] for a in n["cost"]["by_agent"]} == set(stats["ledger"]["by_agent"])
    assert all("p50_s" in m and "p95_s" in m for m in n["cost"]["by_model"])
    assert n["reading"]["papers"] == stats["papers"] and n["reading"]["files"] == stats["files"]
    with session() as s:
        assert n["reading"]["read_by_code"] == s.scalar(select(func.count()).select_from(Document)
                                                        .where(Document.read_by == "code"))
    assert n["reading"]["suspicious_files"] >= 1, "PO-40008's injected invoice"
    a = n["automation"]
    assert a["by_system"] >= 1 and a["by_people"] >= 1, "PO-40010 automatically; PO-40002 and PO-40001 by people"
    assert a["decided"] == a["by_system"] + a["by_people"] == a["approved"] + a["rejected"]
    assert a["automatic_pct"] == round(100 * a["by_system"] / a["decided"], 1)
    assert api.get("/numbers", params={"hours": 0}).status_code == 422

    with session() as s:  # the window: a call from two days ago is not in the last day; one from an hour ago is
        before = numbers(s, 24)["cost"]["calls"]
        now = datetime.now(timezone.utc)
        s.add_all([LLMCall(agent="extractor", model="m", ok=True, at=now - timedelta(hours=48)),
                   LLMCall(agent="extractor", model="m", ok=True, at=now - timedelta(hours=1))])
        s.flush()
        assert numbers(s, 24)["cost"]["calls"] == before + 1
        assert numbers(s, 72)["cost"]["calls"] == before + 2
        s.rollback()
