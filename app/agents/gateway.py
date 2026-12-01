"""The agents' tools behind AgentCore Gateway: the agent side.

    agent (AgentCore Runtime) ──MCP tools/call, signed with the Runtime's role──► Gateway ──► tool Lambda
                                                                                             (app/workers/lambdas.py:
                                                                                              tool_handler)

What the model sees does not change. Each tool keeps its local definition (its name, its description, its
arguments: app/agents/tools.py, app/agents/resolver.py), and only its body changes: it sends the call to the
gateway, with the ids this run is about (pack_id; for the resolver also resolution_id) added by code. The model
never sees those ids and cannot pass them, so it cannot be talked into another shipment's papers; the tool Lambda
checks them again against the database.

MCP over HTTP is JSON-RPC 2.0: one POST with {"method": "tools/call", "params": {"name", "arguments"}}, answered as
JSON or as one Server-Sent Event. Gateway's tool names are "<target>___<tool>". The gateway admits callers by IAM
(SigV4, like any AWS API), so the Runtime's role is the credential: no key to keep.

The gateway accepts only the MCP versions it is configured for (gateway.tf: supported_versions, from the same
setting as GATEWAY_MCP_VERSION here). As MCP asks, a process opens a session once (initialize, then
notifications/initialized) and sends every tools/call in it, with the gateway's Mcp-Session-Id when it gives one;
a session the gateway has ended (404) is opened again once.

schema_document() writes what the gateway must advertise for each tool (infra/main/tools.json, read by Terraform);
a test fails if it and the code ever disagree.

    python -m app.agents.gateway > infra/main/tools.json
"""

from __future__ import annotations

import itertools
import json
import threading

from langchain_core.tools import StructuredTool

from app.config import settings

TARGET = "crossexam"           # the gateway target's name (infra/main/gateway.tf): tools are crossexam___<name>
SESSION_HEADER = "Mcp-Session-Id"
FIXED = {
    "pack_id": "The shipment this run is about. Set by code, never by the model.",
    "resolution_id": "The resolution this run belongs to. Set by code, never by the model.",
}
_ids = itertools.count(1)


class GatewayError(RuntimeError):
    """The gateway could not be reached or refused the call (not a tool's own refusal)."""


def _url() -> str:
    url = settings.agent_tools_gateway_url.rstrip("/")
    return url if url.endswith("/mcp") else url + "/mcp"


def _answer(r) -> dict:
    """The JSON-RPC answer, from a JSON body or from the `data:` line of an event stream."""
    if r.headers.get("content-type", "").startswith("text/event-stream"):
        for line in r.text.splitlines():
            if line.startswith("data:"):
                msg = json.loads(line[5:].strip())
                if "result" in msg or "error" in msg:
                    return msg
        raise GatewayError("the gateway's event stream held no answer")
    return r.json()


class _Session:
    """This process's MCP session with the gateway: opened on the first call, shared by every thread."""

    def __init__(self):
        self.lock = threading.Lock()
        self.open = False
        self.id: str | None = None                       # the gateway's Mcp-Session-Id, if it gives one
        self.version = settings.gateway_mcp_version      # what initialize agreed on

    def reset(self):
        self.open, self.id, self.version = False, None, settings.gateway_mcp_version


_session = _Session()


def _post(message: dict, version: str, session_id: str | None):
    """One signed POST of a JSON-RPC message. A transport failure is temporary (the job is tried again)."""
    import boto3
    import httpx
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest

    from app.services.pipeline import TemporaryError

    url = _url()
    body = json.dumps(message)
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": version}
    if session_id:
        headers[SESSION_HEADER] = session_id
    aws = boto3.Session()
    request = AWSRequest(method="POST", url=url, data=body, headers=headers)
    SigV4Auth(aws.get_credentials().get_frozen_credentials(), settings.gateway_sigv4_service,
              aws.region_name).add_auth(request)
    try:
        return httpx.post(url, content=body, headers=dict(request.headers.items()), timeout=settings.llm_timeout_s)
    except httpx.TransportError as e:
        raise TemporaryError(f"the tool gateway did not answer: {type(e).__name__}") from e


def _check(r, what: str) -> None:
    from app.services.pipeline import TemporaryError

    if r.status_code == 429 or r.status_code >= 500:
        raise TemporaryError(f"the tool gateway answered {r.status_code}")
    if r.status_code >= 400:
        raise GatewayError(f"the tool gateway refused {what}: {r.status_code} {r.text[:300]}")


def _open() -> None:
    """initialize, then notifications/initialized. Called with the session's lock held."""
    version = settings.gateway_mcp_version
    r = _post({"jsonrpc": "2.0", "id": next(_ids), "method": "initialize",
               "params": {"protocolVersion": version, "capabilities": {},
                          "clientInfo": {"name": "crossexam-agents", "version": "1"}}}, version, None)
    _check(r, "initialize")
    msg = _answer(r)
    if "error" in msg:
        raise GatewayError(f"the tool gateway refused initialize: {msg['error']}")
    version = (msg.get("result") or {}).get("protocolVersion") or version
    session_id = r.headers.get(SESSION_HEADER) or r.headers.get(SESSION_HEADER.lower())
    _check(_post({"jsonrpc": "2.0", "method": "notifications/initialized"}, version, session_id),
           "notifications/initialized")
    _session.open, _session.id, _session.version = True, session_id, version


def call(tool: str, arguments: dict) -> str:
    """One tools/call. Returns the tool's text, or a JSON error the model can read."""
    message = {"jsonrpc": "2.0", "id": next(_ids), "method": "tools/call",
               "params": {"name": f"{TARGET}___{tool}", "arguments": arguments}}
    for attempt in (1, 2):
        with _session.lock:
            if not _session.open:
                _open()
            version, session_id = _session.version, _session.id
        r = _post(message, version, session_id)
        if r.status_code == 404 and session_id and attempt == 1:  # the gateway ended the session: open a new one
            with _session.lock:
                if _session.id == session_id:
                    _session.reset()
            continue
        break
    _check(r, tool)
    msg = _answer(r)
    if "error" in msg:
        return json.dumps({"error": msg["error"].get("message", str(msg["error"]))})
    result = msg.get("result") or {}
    text = "\n".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
    return json.dumps({"error": text or "the tool failed"}) if result.get("isError") else text


def remote(tool: StructuredTool, fixed: dict) -> StructuredTool:
    """The same tool for the model, whose body asks the gateway, with `fixed` (the run's ids) added by code."""

    def run(**kwargs) -> str:
        return call(tool.name, {**kwargs, **fixed})

    return StructuredTool.from_function(func=run, name=tool.name, description=tool.description,
                                        args_schema=tool.args_schema)


def enabled() -> bool:
    return bool(settings.agent_tools_gateway_url)


# ---------- what the gateway advertises ----------

def _property(name: str, spec: dict, required: bool) -> dict:
    kind = spec.get("type") or ("string" if "enum" in spec else "string")
    text = spec.get("description") or ""
    if "enum" in spec:
        text = (text + " " if text else "") + "One of: " + ", ".join(spec["enum"]) + "."
    return {"name": name, "type": kind, "description": text, "required": required}


def schema_document() -> list[dict]:
    """Every tool the gateway offers: its description and its arguments, the run's ids included (required)."""
    from app.agents import resolver
    from app.agents.tools import tools_for

    local = {**{name: (t, ("pack_id",)) for name, t in tools_for(0, local=True).items()},
             **{t.name: (t, ("pack_id", "resolution_id")) for t in resolver.gated_tools(0, 0, local=True)}}
    out = []
    for name in sorted(local):
        t, fixed = local[name]
        schema = t.args_schema.model_json_schema() if t.args_schema else {"properties": {}}
        needed = set(schema.get("required", []))
        props = [_property(k, v, k in needed) for k, v in schema.get("properties", {}).items()]
        props += [{"name": k, "type": "integer", "description": FIXED[k], "required": True} for k in fixed]
        out.append({"name": name, "description": " ".join((t.description or name).split()), "properties": props})
    return out


if __name__ == "__main__":
    print(json.dumps(schema_document(), indent=2, ensure_ascii=False))
