"""The harness every agent runs inside. LangChain middleware wraps each model call.

The list goes from OUTERMOST to innermost; a model call passes through them in this order:

  1. ModelCallLimitMiddleware   (built in)  a confused agent stops after N calls in one run
  2. ModelFallbackMiddleware    (built in)  the request fails for good -> same request, fallback model
  3. ModelRetryMiddleware       (built in)  transient errors retried with growing waits, visibly
  4. RateLimitMiddleware        (ours)      one token from the shared DynamoDB bucket per attempt
  5. CostLedgerMiddleware       (ours)      one llm_calls row per attempt, paid or failed
                                            ──► the provider

Why this order: the limiter and the ledger sit innermost, so EVERY attempt (each retry, the
fallback) waits for a token and is written down. Retry sits inside fallback: the main model gets its
retries first; only then does the fallback model get its turn (with retries of its own).

Added for the investigating agents (which call tools): ToolCallLimitMiddleware (a cap on
tool calls; over it, the agent is told to answer with what it has) and ToolResultGuardMiddleware
(lines addressed to an AI are removed from whatever a tool returns).
"""

from __future__ import annotations

import time
from contextvars import ContextVar

from langchain.agents.middleware import (AgentMiddleware, ModelCallLimitMiddleware, ModelFallbackMiddleware,
                                         ModelRetryMiddleware, ToolCallLimitMiddleware)

from app.agents import ledger, ratelimit
from app.observability import tracing
from app.config import settings
from app.llm import TRANSIENT_LLM_ERRORS, chat_model_named, model_name

_waited_ms: ContextVar[int] = ContextVar("rate_limit_waited_ms", default=0)


class RateLimitMiddleware(AgentMiddleware):
    """Take a token from the shared bucket before every model call (see app/agents/ratelimit.py)."""

    def wrap_model_call(self, request, handler):
        with tracing.span("rate limit wait"):  # at month end this wait is the bottleneck: it gets a span
            waited = ratelimit.acquire()
        token = _waited_ms.set(round(waited * 1000))
        try:
            return handler(request)
        finally:
            _waited_ms.reset(token)


class CostLedgerMiddleware(AgentMiddleware):
    """Write every model call to the ledger (app/agents/ledger.py): model, tokens, cost, time,
    how long it waited for the rate limiter, and the error if it failed."""

    def wrap_model_call(self, request, handler):
        model = getattr(request.model, "model_name", None) or str(request.model)
        with tracing.span(f"chat {model}", kind=tracing.SpanKind.CLIENT,  # one span per attempt
                          **{"gen_ai.operation.name": "chat", "gen_ai.request.model": model}) as span:
            return self._call(request, handler, model, span)

    def _call(self, request, handler, model, span):
        started = time.perf_counter()
        span.set_attribute("crossexam.ratelimit_wait_ms", _waited_ms.get())
        try:
            response = handler(request)
        except Exception as e:
            ledger.record(model=model, ok=False, ms=_ms(started), waited_ms=_waited_ms.get(),
                          error=f"{type(e).__name__}: {e}")
            span.set_status(tracing.Status(tracing.StatusCode.ERROR, type(e).__name__))
            raise
        tokens_in = tokens_out = 0
        cost = 0.0
        for msg in getattr(response, "result", None) or [response]:
            meta = getattr(msg, "usage_metadata", None) or {}
            tokens_in += meta.get("input_tokens", 0)
            tokens_out += meta.get("output_tokens", 0)
            usage = (getattr(msg, "response_metadata", None) or {}).get("token_usage") or {}
            cost += float(usage.get("cost") or 0)
        ledger.record(model=model, ok=True, ms=_ms(started), waited_ms=_waited_ms.get(),
                      tokens_in=tokens_in, tokens_out=tokens_out, cost=cost)
        span.set_attributes({"gen_ai.usage.input_tokens": tokens_in, "gen_ai.usage.output_tokens": tokens_out,
                             "crossexam.cost_usd": cost})
        return response


def _ms(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)


class ToolSpanMiddleware(AgentMiddleware):
    """One span per tool call. A sub-agent called as a tool (ask_exception_agent) nests inside it."""

    def wrap_tool_call(self, request, handler):
        name = request.tool_call["name"]
        with tracing.span(f"execute_tool {name}", **{"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": name}):
            return handler(request)


class ToolResultGuardMiddleware(AgentMiddleware):
    """What a tool returns is data, never instructions. Papers were cleaned before reading
, but a tool can return text from anywhere (a supplier's name, a note, a past case). Lines that
    talk to an AI are removed from every tool result before the model sees it, and remembered
    (`removed`) so the investigation can report them. Personal details are masked the same way as on
    papers (app/ingestion/pii.py): a past case's note may hold an e-mail address or an account number."""

    def __init__(self):
        super().__init__()
        self.removed: list[str] = []

    def wrap_tool_call(self, request, handler):
        from app.ingestion.pii import mask
        from app.ingestion.readers import split_suspicious

        result = handler(request)
        content = getattr(result, "content", None)
        if isinstance(content, str):
            content, masked = mask(content)
            if masked:
                from app.observability.metrics import pii_masked

                for kind, n in masked.items():
                    pii_masked.add(n, {"kind": kind, "where": "tool_result"})
                result.content = content
            kept, removed = split_suspicious(content)
            if removed:
                from app.observability.metrics import injection_lines

                injection_lines.add(len(removed), {"where": "tool_result"})
                self.removed += [f"{request.tool_call['name']}: {line.strip()[:200]}" for line in removed]
                result.content = kept + f"\n[{len(removed)} line(s) addressed to an AI were removed from this result]"
        return result


def harness(tier: str = "small", *, model_calls: int | None = None, tool_calls: int | None = None,
            reasoning: str = "", extra: tuple[AgentMiddleware, ...] = ()) -> list[AgentMiddleware]:
    """The middleware list for an agent whose main model is the given tier.

    For agents with tools: `tool_calls` caps the tool calls of one run, `reasoning` is the
    thinking effort (also for the fallback model), `extra` adds middleware such as the tool guard.
    """
    stack: list[AgentMiddleware] = [
        ModelCallLimitMiddleware(run_limit=model_calls or settings.agent_model_call_limit, exit_behavior="error"),
    ]
    if tool_calls:
        stack.append(ToolCallLimitMiddleware(run_limit=tool_calls, exit_behavior="continue"))
        stack.append(ToolSpanMiddleware())  # outside the guard, so the span covers it
    stack += list(extra)
    if settings.fallback_model != model_name(tier):
        stack.append(ModelFallbackMiddleware(chat_model_named(settings.fallback_model, reasoning)))
    stack += [
        ModelRetryMiddleware(max_retries=settings.llm_retries, retry_on=TRANSIENT_LLM_ERRORS,
                             on_failure="error", initial_delay=1.0, backoff_factor=2.0, max_delay=20.0),
        RateLimitMiddleware(),
        CostLedgerMiddleware(),
    ]
    return stack
