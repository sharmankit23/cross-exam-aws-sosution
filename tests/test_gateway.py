"""The agents' tools behind AgentCore Gateway, checked without AWS: the agent side (app/agents/gateway.py) and the
tool function (app/workers/lambdas.py: tool_handler), fed the way Gateway feeds it.

  * What the gateway advertises (infra/main/tools.json) is exactly what the code defines: no drift.
  * The model's view of a tool has no pack_id, yet every call the agent makes carries it, added by code.
  * A tools/call is JSON-RPC, signed with SigV4, sent in an MCP session opened once (initialize, then
    notifications/initialized) with the configured version and the gateway's session id; a session the gateway
    ended is opened again; a JSON or an event-stream answer is read; a gateway outage is a temporary error (the
    job is tried again).
  * The tool function refuses a missing or unknown shipment and another shipment's paper, and puts an email in
    the outbox only when a person approved exactly that email; a refusal is in the audit log.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.conftest import as_user


def test_the_gateways_tool_list_is_the_codes():
    from app.agents.gateway import schema_document

    on_file = json.loads(Path("infra/main/tools.json").read_text(encoding="utf-8"))
    assert on_file == schema_document(), "regenerate: python -m app.agents.gateway > infra/main/tools.json"
    assert {t["name"] for t in on_file} >= {"pack_overview", "paper", "match_engine", "propose_fix", "draft_supplier_email"}
    for t in on_file:
        names = {p["name"] for p in t["properties"] if p["required"]}
        assert "pack_id" in names, t["name"]


def test_the_model_never_sees_pack_id_but_every_call_carries_it(monkeypatch):
    from app.agents import gateway, resolver
    from app.agents.tools import tools_for
    from app.config import settings

    sent = []
    monkeypatch.setattr(settings, "agent_tools_gateway_url", "https://gw.example/mcp")
    monkeypatch.setattr(gateway, "call", lambda tool, arguments: sent.append((tool, arguments)) or '{"ok": true}')
    tools = tools_for(42)
    for t in tools.values():
        assert "pack_id" not in t.args_schema.model_json_schema().get("properties", {}), t.name
    assert tools["paper"].invoke({"paper_id": 7}) == '{"ok": true}'
    fix = next(t for t in resolver.gated_tools(42, 9) if t.name == "propose_fix")
    assert "resolution_id" not in fix.args_schema.model_json_schema()["properties"]
    fix.invoke({"action": "pay_adjusted", "note": "short by 25 cartons"})
    assert sent == [("paper", {"paper_id": 7, "pack_id": 42}),
                    ("propose_fix", {"action": "pay_adjusted", "note": "short by 25 cartons", "pack_id": 42,
                                     "resolution_id": 9})]


class FakeResponse:
    def __init__(self, status: int, body: str, content_type: str = "application/json", headers: dict | None = None):
        self.status_code, self.text, self.headers = status, body, {"content-type": content_type, **(headers or {})}

    def json(self):
        return json.loads(self.text)


def _initialized(session_id: str = "s-1") -> FakeResponse:
    return FakeResponse(200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
        "protocolVersion": "2025-03-26", "capabilities": {"tools": {}}, "serverInfo": {"name": "gw"}}}),
        headers={"mcp-session-id": session_id})


@pytest.fixture
def signed(monkeypatch):
    """The gateway on the wire: records each request, answers what the test sets (per method, else answer["r"])."""
    import httpx

    from app.agents import gateway
    from app.config import settings

    for k, v in {"AWS_ACCESS_KEY_ID": "AKIDEXAMPLE", "AWS_SECRET_ACCESS_KEY": "secret", "AWS_DEFAULT_REGION": "ap-south-1"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(settings, "agent_tools_gateway_url", "https://abc.gateway.bedrock-agentcore.ap-south-1.amazonaws.com")
    gateway._session.reset()
    seen = []
    answer = {"initialize": _initialized(), "notifications/initialized": FakeResponse(202, "")}

    def post(url, content, headers, timeout):
        body = json.loads(content)
        seen.append({"url": url, "body": body, "headers": headers})
        r = answer.get(body["method"]) or answer["r"]
        return r.pop(0) if isinstance(r, list) else r

    monkeypatch.setattr(httpx, "post", post)
    yield seen, answer
    gateway._session.reset()


def test_a_call_is_signed_json_rpc(signed):
    from app.agents import gateway

    seen, answer = signed
    answer["r"] = FakeResponse(200, json.dumps({"jsonrpc": "2.0", "id": 1,
                                                "result": {"content": [{"type": "text", "text": '{"pack_id": 42}'}]}}))
    assert gateway.call("pack_overview", {"pack_id": 42}) == '{"pack_id": 42}'
    assert gateway.call("pack_overview", {"pack_id": 42}) == '{"pack_id": 42}'  # the same session
    assert [q["body"]["method"] for q in seen] == ["initialize", "notifications/initialized", "tools/call", "tools/call"]
    init, _, req, _ = seen
    assert init["body"]["params"]["protocolVersion"] == "2025-03-26"
    assert "Mcp-Session-Id" not in init["headers"]
    assert req["url"].endswith("/mcp")
    assert req["body"]["params"] == {"name": "crossexam___pack_overview", "arguments": {"pack_id": 42}}
    for q in seen:
        assert q["headers"]["Authorization"].startswith("AWS4-HMAC-SHA256")
        assert "/ap-south-1/bedrock-agentcore/aws4_request" in q["headers"]["Authorization"]
        assert q["headers"]["MCP-Protocol-Version"] == "2025-03-26"
    assert all(q["headers"]["Mcp-Session-Id"] == "s-1" for q in seen[1:])


def test_a_session_the_gateway_ended_is_opened_again(signed):
    from app.agents import gateway

    seen, answer = signed
    ok = FakeResponse(200, json.dumps({"jsonrpc": "2.0", "id": 3, "result": {"content": [{"type": "text", "text": "ok"}]}}))
    answer["initialize"] = [_initialized("s-1"), _initialized("s-2")]
    answer["notifications/initialized"] = [FakeResponse(202, ""), FakeResponse(202, "")]
    answer["r"] = [ok, FakeResponse(404, "session not found"), ok]
    assert gateway.call("paper", {"paper_id": 1, "pack_id": 1}) == "ok"
    assert gateway.call("paper", {"paper_id": 1, "pack_id": 1}) == "ok"
    calls = [q["headers"]["Mcp-Session-Id"] for q in seen if q["body"]["method"] == "tools/call"]
    assert calls == ["s-1", "s-1", "s-2"]


def test_a_refused_version_is_not_retried_but_reported(signed):
    from app.agents import gateway

    _, answer = signed
    answer["initialize"] = FakeResponse(400, '{"jsonrpc":"2.0","id":1,"error":{"code":-32600,'
                                             '"message":"Unsupported protocol version: 2025-03-26"}}')
    with pytest.raises(gateway.GatewayError, match="refused initialize: 400"):
        gateway.call("pack_overview", {"pack_id": 1})


def test_an_event_stream_answer_and_a_tool_error_are_read(signed):
    from app.agents import gateway

    _, answer = signed
    event = {"jsonrpc": "2.0", "id": 2, "result": {"isError": True, "content": [{"type": "text", "text": "no such paper"}]}}
    answer["r"] = FakeResponse(200, f"event: message\ndata: {json.dumps(event)}\n\n", "text/event-stream")
    assert json.loads(gateway.call("paper", {"paper_id": 1, "pack_id": 1})) == {"error": "no such paper"}


def test_a_gateway_outage_is_a_temporary_error(signed):
    from app.agents import gateway
    from app.services.pipeline import TemporaryError

    _, answer = signed
    answer["r"] = FakeResponse(503, "unavailable")
    with pytest.raises(TemporaryError):
        gateway.call("match_engine", {"pack_id": 1})


# ---------- the tool function, as Gateway calls it ----------

def _context(tool: str):
    return SimpleNamespace(client_context=SimpleNamespace(custom={"bedrockAgentCoreToolName": f"crossexam___{tool}"}))


@pytest.fixture
def shipment(api, queue):
    """A shipment of its own: one e-way bill (read by code), uploaded and grouped."""
    from sqlalchemy import select

    from app.db.models import Document
    from app.db.session import session

    e = json.loads(Path("demo-data/files/0001_ewaybill.json").read_text(encoding="utf-8"))
    e.update(ewbNo=899999900003, docNo="TI99903")
    e["VehiclListDetails"] = [{"vehicleNo": "KA01ZZ9003"}]
    r = api.post("/batches", files=[("files", ("gw_ewaybill.json", json.dumps(e).encode(), "application/json"))],
                 data={"name": "gateway", "priority": "normal"}, headers=as_user("meera"))
    assert r.status_code == 202, r.text
    queue.drain()
    with session() as s:
        doc = s.scalars(select(Document).join(Document.file).where(Document.pack_id.is_not(None))
                        .order_by(Document.id.desc())).first()
        return doc.pack_id, doc.id


def test_the_tool_function_reads_only_its_shipment(shipment):
    from sqlalchemy import select

    from app.db.models import Document
    from app.db.session import session
    from app.workers.lambdas import tool_handler

    pack_id, paper_id = shipment
    overview = tool_handler({"pack_id": pack_id}, _context("pack_overview"))
    assert overview["pack_id"] == pack_id and overview["papers"]
    assert tool_handler({"pack_id": pack_id, "paper_id": paper_id}, _context("paper"))["paper_id"] == paper_id
    with session() as s:
        other = s.scalar(select(Document.id).where(Document.pack_id.is_not(None), Document.pack_id != pack_id))
    if other:
        assert "error" in tool_handler({"pack_id": pack_id, "paper_id": other}, _context("paper"))
    assert "error" in tool_handler({}, _context("pack_overview"))
    assert "error" in tool_handler({"pack_id": 999999}, _context("pack_overview"))
    assert "error" in tool_handler({"pack_id": pack_id}, _context("no_such_tool"))


def test_an_email_goes_out_only_as_a_person_approved_it(shipment):
    from sqlalchemy import func, select

    from app.db.models import AuditEvent, EmailOutbox, Pack, Resolution
    from app.db.session import session
    from app.workers.lambdas import tool_handler

    pack_id, _ = shipment
    approved = {"subject": "Debit note for TI99903", "body": "We will pay for the cartons received."}
    with session() as s:
        res = Resolution(pack_id=pack_id, fingerprint=s.get(Pack, pack_id).fingerprint, thread_id=f"gw-{pack_id}",
                         history=[{"action": "draft_supplier_email", "proposed": approved, "args": approved,
                                   "decision": "approve", "message": "", "by": "arjun", "at": "now"}])
        s.add(res)
        s.commit()
        res_id = res.id
        refused_before = s.scalar(select(func.count()).select_from(AuditEvent).where(AuditEvent.outcome == "refused"))

    changed = {**approved, "body": "We will pay in full by Friday."}  # not what Arjun approved
    r = tool_handler({**changed, "pack_id": pack_id, "resolution_id": res_id}, _context("draft_supplier_email"))
    assert "error" in r and "approved" in r["error"]
    r = tool_handler({**approved, "pack_id": pack_id, "resolution_id": 999999}, _context("draft_supplier_email"))
    assert "error" in r
    r = tool_handler({**approved, "pack_id": pack_id, "resolution_id": res_id}, _context("draft_supplier_email"))
    assert "outbox" in r["result"]
    with session() as s:
        rows = s.scalars(select(EmailOutbox).where(EmailOutbox.resolution_id == res_id)).all()
        assert [(e.subject, e.body, e.approved_by) for e in rows] == [(approved["subject"], approved["body"], "arjun")]
        refused_after = s.scalar(select(func.count()).select_from(AuditEvent).where(AuditEvent.outcome == "refused"))
    assert refused_after == refused_before + 1
