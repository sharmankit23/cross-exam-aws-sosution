"""A scripted stand-in for the model. No key, no network, no cost.

    LLM_PROVIDER=fake

Every agent of this system is recognised by its instruction (system prompt) and played by a short
script, so the whole pipeline (reading, grouping, matching, investigation, approval, export) runs
end to end in the tests (tests/), and on AWS for a deploy check without a key (AWS_LLM_PROVIDER=fake).

How each part is played:

  classifier, extractor   answer from demo-data/ground_truth.json: the file is found by the
                          `file_sha256` label the pipeline sets for the cost ledger, the paper by
                          its first page number. Only the demo papers can be read. The extractor is
                          sure of every reading unless a test puts a file in UNSURE.
  supervisor, reconciler, exception, resolver
                          call the same tools a real model would, in a fixed order, and build their
                          answer from what the TOOLS return (the match engine's issue codes), never
                          from the ground truth. So the tools, the middleware, the route rule, the
                          human approval and the checkpoints all really run.
  embed()                 a hashed bag of words: texts that share words end up close together.

What it is NOT: a measure of how well a real model reads or reasons. It reads perfectly and
always takes the same path. Accuracy needs a real model.

Its model names start with "fake:", so its answers never mix with a real model's in the answer
cache (llm_cache keys include the model name) or in the cost ledger.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.utils.function_calling import convert_to_openai_tool

from app.config import settings

PREFIX = "fake:"
_ids = itertools.count(1)

# Issue codes that are about papers disagreeing with each other: the supervisor asks the reconciler.
RECONCILE_CODES = {"PACKING_QTY_MISMATCH", "LR_QTY_MISMATCH", "EWAY_VALUE_MISMATCH", "EWAY_GSTIN_MISMATCH",
                   "VEHICLE_MISMATCH"}
# Issue codes where paying what the match engine computed (and claiming the rest) is the usual answer.
ADJUST_CODES = {"PRICE_MISMATCH", "SHORT_SHIPMENT", "TAX_RATE_MISMATCH", "QTY_ABOVE_PO", "NOT_ON_PO",
                "LR_QTY_MISMATCH", "PACKING_QTY_MISMATCH", "POSSIBLE_DUPLICATE"}
WAIT_CODES = {"NO_INVOICE", "NO_GRN", "MISSING_COA"}


class FakeModelError(RuntimeError):
    """The fake was asked something it has no script for. Never retried (not a transient error)."""


# ---------- the ground truth (readers only) ----------

@lru_cache
def _ground_truth() -> dict[str, dict]:
    """sha256 of each demo file -> its ground-truth entry (segments with the fields printed on them)."""
    base = Path(settings.demo_data_dir)
    truth = json.loads((base / "ground_truth.json").read_text(encoding="utf-8"))
    by_sha = {}
    for entry in truth["files"]:
        path = base / "files" / entry["file"]
        if path.exists():
            by_sha[hashlib.sha256(path.read_bytes()).hexdigest()] = entry
    return by_sha


def _current_file() -> dict:
    from app.agents.ledger import _labels

    sha = (_labels.get() or {}).get("file_sha256", "")
    entry = _ground_truth().get(sha)
    if entry is None:
        raise FakeModelError("the fake model can only read the demo papers (demo-data/files); "
                             f"this file ({sha[:12] or 'no file label'}) is not one of them")
    return entry


def _first_page(messages: list[BaseMessage]) -> int:
    for m in messages:
        if isinstance(m, HumanMessage):
            found = re.search(r"--- page (\d+)", _text(m))
            if found:
                return int(found.group(1))
    raise FakeModelError("no '--- page N ---' marker in the question")


# ---------- the scripts ----------

def _classifier(messages, tools) -> AIMessage:
    segments = [{"doc_type": s["doc_type"], "first_page": s["pages"][0], "last_page": s["pages"][1]}
                for s in _current_file()["segments"]]
    return _call(("Classification", {"segments": segments}))


# How sure the extractor says it is: fully, unless a test makes it unsure of a file, e.g.
#   UNSURE["0009_invoice.pdf"] = {"first": (0.55, ["invoice_date"]), "re-read": (0.9, [])}
SURE = (0.97, [])
UNSURE: dict[str, dict[str, tuple[float, list[str]]]] = {}


def _extractor(messages, tools) -> AIMessage:
    from app.agents.agents import REREAD

    entry, page = _current_file(), _first_page(messages)
    seg = next((s for s in entry["segments"] if s["pages"][0] == page), None)
    if seg is None:
        raise FakeModelError(f"{entry['file']}: no paper starts on page {page}")
    form = next(t for t in tools if t[0].isupper())  # the form's tool (ToolStrategy names it after the class)
    reading = "re-read" if any(REREAD.strip() in _text(m) for m in messages if isinstance(m, SystemMessage)) else "first"
    confidence, unclear = UNSURE.get(entry["file"], {}).get(reading, SURE)
    return _call((form, {**seg["fields"], "confidence": confidence, "unclear_fields": unclear}))


def _supervisor(messages, tools) -> AIMessage:
    done = _results(messages)
    if "pack_overview" not in done:
        return _call(("pack_overview", {}))
    codes = {i["code"] for i in json.loads(done["pack_overview"]).get("issues", [])}
    if codes & RECONCILE_CODES and "ask_reconciler" not in done:
        return _call(("ask_reconciler", {"question": "Do the papers agree? Issues: " + ", ".join(sorted(codes))}))
    if "ask_exception_agent" not in done:
        return _call(("ask_exception_agent", {"brief": "The match engine found: " + ", ".join(sorted(codes))}))
    finding = json.loads(done["ask_exception_agent"])
    return _call(("Verdict", {
        "summary": f"{finding['cause']} Proposed: {finding['recommended_action']}.",
        "recommended_action": finding["recommended_action"],
        "proposed_route": finding["proposed_route"],
        "reason": "scripted: wait when a paper is missing, otherwise a person decides"}))


def _reconciler(messages, tools) -> AIMessage:
    done = _results(messages)
    if "pack_overview" not in done:
        return _call(("pack_overview", {}))
    overview = json.loads(done["pack_overview"])
    papers = [p["paper_id"] for p in overview.get("papers", [])]
    issues = [i for i in overview.get("issues", []) if i["code"] in RECONCILE_CODES]
    return _call(("ReconcilerReport", {
        "papers_agree": not issues,
        "discrepancies": [{"field": i["code"], "paper_ids": papers[:2], "values": ["", ""], "comment": i["detail"]}
                          for i in issues],
        "summary": "; ".join(i["detail"] for i in issues) or "The papers agree with each other."}))


def _exception(messages, tools) -> AIMessage:
    done = _results(messages)
    if "match_engine" not in done:
        return _call(("match_engine", {}))
    result = json.loads(done["match_engine"])
    codes = set(result.get("codes", []))
    blocking = [i for i in result.get("issues", []) if i.get("severity") == "block"]
    if "similar_cases" not in done:
        return _call(("similar_cases", {"description": " ".join(i["detail"] for i in blocking) or "no issue"}))
    if codes & WAIT_CODES:
        action, route = "wait_for_document", "wait"
    elif codes & ADJUST_CODES:
        action, route = "pay_adjusted", "human_review"
    else:
        action, route = "ask_supplier", "human_review"
    return _call(("Finding", {
        "cause": "; ".join(i["detail"] for i in blocking) or "No blocking issue was found.",
        "evidence": [{"source": "match engine", "fact": f"{i['code']}: {i['detail']}"} for i in blocking]
                    or [{"source": "match engine", "fact": "no blocking issue"}],
        "recommended_action": action,
        "proposed_route": route,
        "supplier_message_points": [i["detail"] for i in blocking][:3],
        "confidence": 0.9}))


def _resolver(messages, tools) -> AIMessage:
    done = _results(messages, with_status=True)
    if "propose_fix" not in done:
        brief = _text(next(m for m in messages if isinstance(m, HumanMessage)))
        verdict = json.loads(brief[brief.index("{"):]).get("verdict") or {}
        action = verdict.get("recommended_action", "ask_supplier")
        return _call(("propose_fix", {"action": action, "note": f"As the investigation found: {verdict.get('summary', '')}"[:400]}))
    content, status = done["propose_fix"]
    if status == "error":  # a person rejected the proposal: do not propose it again
        return AIMessage(content="The proposal was rejected by a person; nothing was done.")
    if "draft_supplier_email" not in done:
        return _call(("draft_supplier_email", {
            "subject": "About your invoice",
            "body": "Dear supplier,\n\nWe have checked your invoice against our order and goods receipt. "
                    "Our accounts payable team will write to you with the details.\n\n"
                    "Accounts Payable, Kaveri Distributors"}))
    return AIMessage(content="The decision was recorded and the supplier email is in the outbox.")


SCRIPTS: list[tuple[str, Any]] = []  # (start of the instruction, script); filled on first use


def _scripts() -> list[tuple[str, Any]]:
    if not SCRIPTS:
        from app.agents.agents import CLASSIFY, EXTRACT
        from app.agents.investigators import EXCEPTION, RECONCILER, SUPERVISOR
        from app.agents.resolver import RESOLVER

        SCRIPTS.extend([(CLASSIFY[:60], _classifier), (EXTRACT.split("{")[0], _extractor),
                        (SUPERVISOR[:60], _supervisor), (RECONCILER[:60], _reconciler),
                        (EXCEPTION[:60], _exception), (RESOLVER[:60], _resolver)])
    return SCRIPTS


# ---------- the chat model ----------

class ScriptedChatModel(BaseChatModel):
    model_name: str = PREFIX + "model"
    tools: list[str] = []

    @property
    def _llm_type(self) -> str:
        return "scripted-fake"

    def bind_tools(self, tools, **kwargs) -> ScriptedChatModel:
        return self.model_copy(update={"tools": [convert_to_openai_tool(t)["function"]["name"] for t in tools]})

    def _generate(self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs) -> ChatResult:
        system = next((_text(m) for m in messages if isinstance(m, SystemMessage)), "")
        script = next((s for start, s in _scripts() if system.startswith(start)), None)
        if script is None:
            raise FakeModelError(f"no script for an agent whose instruction starts: {system[:80]!r}")
        msg = script(messages, self.tools)
        tokens_in = sum(len(_text(m)) for m in messages) // 4  # about 4 characters a token
        msg.usage_metadata = {"input_tokens": tokens_in, "output_tokens": 50, "total_tokens": tokens_in + 50}
        msg.response_metadata = {"model_name": self.model_name, "token_usage": {"cost": 0}}
        return ChatResult(generations=[ChatGeneration(message=msg)])


def chat_model(model: str) -> ScriptedChatModel:
    return ScriptedChatModel(model_name=model if model.startswith(PREFIX) else PREFIX + model)


def embed(texts: list[str]) -> list[list[float]]:
    """A hashed bag of words, normalised: deterministic, and texts sharing words are near each other."""
    dims = settings.embedding_dims
    out = []
    for t in texts:
        v = [0.0] * dims
        for word in re.findall(r"[a-z0-9]+", t.lower()):
            v[int(hashlib.md5(word.encode()).hexdigest(), 16) % dims] += 1.0
        norm = math.sqrt(sum(x * x for x in v))
        out.append([x / norm for x in v] if norm else [1.0 / math.sqrt(dims)] * dims)
    return out


# ---------- helpers ----------

def _text(m: BaseMessage) -> str:
    c = m.content
    return c if isinstance(c, str) else " ".join(p.get("text", "") for p in c if isinstance(p, dict))


def _results(messages: list[BaseMessage], with_status: bool = False) -> dict:
    """tool name -> its latest result in this conversation (and its status, if asked)."""
    names = {tc["id"]: tc["name"] for m in messages if isinstance(m, AIMessage) for tc in m.tool_calls}
    found = {}
    for m in messages:
        if isinstance(m, ToolMessage):
            name = names.get(m.tool_call_id, m.name or "")
            found[name] = (_text(m), m.status) if with_status else _text(m)
    return found


def _call(*calls: tuple[str, dict]) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": n, "args": a, "id": f"call_{next(_ids)}", "type": "tool_call"}
                                             for n, a in calls])
