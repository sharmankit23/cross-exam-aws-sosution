"""The resolver agent. It turns an investigation's finding into ACTIONS, and every action
waits for a person.

  propose_fix(action, note)              the decision on the pack: pay adjusted, reject, wait ...
  draft_supplier_email(subject, body)    what to tell the supplier

Both are write tools, gated by HumanInTheLoopMiddleware: when the model calls one, the run STOPS
before the tool runs, and the agent's state is saved in PostgreSQL (checkpoint.py). A person then
approves, edits or rejects it on the screen; the API records that, and a new run resumes the agent
from its checkpoint with the person's answer.

What runs where, so money stays in plain code:
  * Approving `propose_fix` IS the pack's decision: the API writes it with decisions.decide(), with
    the role limits, BEFORE the agent resumes. The tool itself only reports what was decided.
  * Approving `draft_supplier_email` lets the tool put the email in the outbox. The recipient comes
    from master data, never from the agent; an idempotency key stops a second copy.
"""

from __future__ import annotations

import hashlib
import json
from typing import Literal

from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import StructuredTool
from langgraph.types import Command
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.agents.checkpoint import checkpointer
from app.agents.investigators import COMMON
from app.agents.ledger import labels, tracking
from app.observability import tracing
from app.agents.middleware import ToolResultGuardMiddleware, harness
from app.agents.tools import _gstin, tools_for
from app.config import settings
from app.db.models import EmailOutbox, Pack, Resolution, Supplier
from app.db.session import session
from app.llm import chat_model_named, model_name

GATED = ("propose_fix", "draft_supplier_email")
Fix = Literal["pay_adjusted", "pay_as_billed", "reject_invoice", "wait_for_document", "ask_supplier"]
PAYING = {"pay_adjusted", "pay_as_billed"}  # approving these approves the payment (role limits apply)

RESOLVER = f"""You resolve ONE problem shipment for Kaveri Distributors' accounts payable, after an investigation.
You are given the investigation's finding.
1. Call propose_fix once: the action (normally the finding's recommendation) and a short note for the approver
   saying why. Each action is what happens to the WHOLE shipment: pay_adjusted pays what the match engine says
   is payable (the rest is claimed by debit note); reject_invoice pays nothing, so use it only when nothing is
   owed (e.g. already paid in an earlier shipment), never for a second copy inside this shipment, which the
   match engine already pays once.
2. A person reviews your proposal. If it is approved or edited and the supplier needs to be told (a debit note
   to claim, an invoice rejected, a paper missing or to be corrected), call draft_supplier_email: a short, polite
   email from "Accounts Payable, Kaveri Distributors". State only facts from the finding and the tools. No bank
   details. Never promise a payment date.
3. If a person rejects your proposal, do not propose it again: finish.
4. Finish with one sentence saying what was decided and done.
{COMMON}"""


def _tools(pack_id: int, resolution_id: int) -> list:
    t = tools_for(pack_id)
    return [t["pack_overview"], t["match_engine"], *gated_tools(pack_id, resolution_id)]


def gated_tools(pack_id: int, resolution_id: int, local: bool = False) -> list[StructuredTool]:
    """The two write tools. With a tool gateway (AgentCore Runtime) their bodies run in the tool Lambda, which
    also checks that a person approved exactly what is written (app/workers/lambdas.py: tool_handler)."""

    def propose_fix(action: Fix, note: str) -> str:
        """Propose the decision on this shipment to a person. It waits for their approval; you are told
        what they decided. Amounts are always the match engine's: do not put other amounts in the note."""
        with session() as s:
            p = s.get(Pack, pack_id)
            last = p.decisions[-1] if p.decisions else None
            if last:
                done = f"approved ₹{last.amount:,.2f}" if last.decision == "approve" else "rejected"
                return f"A person decided the shipment: {done} by {last.decided_by}. Note: {last.note}"
            return f"A person accepted the proposal '{action}' (no payment decision yet: the shipment stays open)."

    def draft_supplier_email(subject: str, body: str) -> str:
        """Draft an email to this shipment's supplier. It waits for a person to approve or edit it; then
        it goes to the outbox. The recipient is taken from master data."""
        with session() as s:
            p = s.get(Pack, pack_id)
            sup = s.scalar(select(Supplier).where(Supplier.gstin == _gstin(p)))
            res = s.get(Resolution, resolution_id)
            by = next((h["by"] for h in reversed(res.history) if h["action"] == "draft_supplier_email"
                       and h["decision"] in ("approve", "edit")), "")
            key = hashlib.sha256(json.dumps([pack_id, res.fingerprint, subject, body]).encode()).hexdigest()
            row = s.execute(insert(EmailOutbox).values(
                pack_id=pack_id, resolution_id=resolution_id, to_address=sup.email if sup else "", subject=subject,
                body=body, approved_by=by, idempotency_key=key)
                .on_conflict_do_nothing(index_elements=["idempotency_key"]).returning(EmailOutbox.id)).first()
            if row:  # who approved which email, to whom
                from app.services import audit

                audit.record(s, actor=by or audit.SYSTEM, action="email.queue", object_type="email", object_id=row[0],
                             pack_id=pack_id, details={"to": sup.email if sup else "", "subject": subject})
            s.commit()
            to = sup.email if sup else "(no supplier e-mail in master data)"
            return f"Put in the outbox for {to}." if row else f"Already in the outbox for {to}: not added twice."

    tools = [StructuredTool.from_function(propose_fix), StructuredTool.from_function(draft_supplier_email)]
    from app.agents import gateway

    if local or not gateway.enabled():
        return tools
    return [gateway.remote(t, {"pack_id": pack_id, "resolution_id": resolution_id}) for t in tools]


def _agent(pack_id: int, resolution_id: int):
    tier = settings.tier_resolver
    review = {"allowed_decisions": ["approve", "edit", "reject"]}
    return create_agent(
        chat_model_named(model_name(tier), settings.agent_reasoning_effort), tools=_tools(pack_id, resolution_id),
        system_prompt=RESOLVER, checkpointer=checkpointer(),
        middleware=[*harness(tier, model_calls=settings.investigation_model_call_limit,
                             tool_calls=settings.investigation_tool_call_limit,
                             reasoning=settings.agent_reasoning_effort, extra=(ToolResultGuardMiddleware(),)),
                    HumanInTheLoopMiddleware(interrupt_on={name: review for name in GATED},
                                             description_prefix="Waits for a person")])


def start(pack_id: int, resolution_id: int, thread_id: str, finding: dict) -> dict:
    """First run: from the finding to the first action that waits for a person."""
    brief = (f"Shipment (pack) {pack_id}. The investigation found:\n"
             + json.dumps({k: finding.get(k) for k in ("verdict", "exception", "reconciler")}, ensure_ascii=False))
    return _invoke(pack_id, resolution_id, thread_id, {"messages": [HumanMessage(content=brief)]})


def resume(pack_id: int, resolution_id: int, thread_id: str, answer: dict) -> dict:
    """Continue from the checkpoint with a person's answer: {"decisions": [{"type": "approve"}, ...]}."""
    return _invoke(pack_id, resolution_id, thread_id, Command(resume=answer))


def _invoke(pack_id: int, resolution_id: int, thread_id: str, payload) -> dict:
    """{"waiting": [action requests] | [], "summary": the agent's last words}."""
    agent = _agent(pack_id, resolution_id)
    with tracing.agent_span("resolver"), tracking(agent="resolver", pack_id=pack_id):
        result = agent.invoke(payload, {"configurable": {"thread_id": thread_id}, "run_name": "resolver",
                                        "metadata": labels()})  # LangSmith, when on
    waiting = []
    for intr in result.get("__interrupt__", []) or []:
        waiting += [dict(a) for a in intr.value.get("action_requests", [])]
    last = next((m for m in reversed(result.get("messages", [])) if isinstance(m, AIMessage) and m.content), None)
    summary = last.content if last and isinstance(last.content, str) else ""
    return {"waiting": waiting, "summary": "" if waiting else summary}
