"""The one place that knows which LLM provider we use.

Everything else asks for a model by tier ("small", "medium", "large") and never names a
provider. Switching to Bedrock later means changing only this file. The model per tier comes
from the settings (MODEL_SMALL=... etc.).
"""

from __future__ import annotations

import httpx
import openai
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_openai import ChatOpenAI

from app.config import settings

OPENROUTER_URL = "https://openrouter.ai/api/v1"

# Errors that may pass if we try again: the network, a rate limit, a timeout, the provider having a
# bad moment. Anything else (a wrong model name, no credit, a refused request) fails the same way
# every time. Used by the retry middleware and by the queue's retries.
TRANSIENT_LLM_ERRORS: tuple[type[BaseException], ...] = (
    openai.APIConnectionError, openai.APITimeoutError, openai.RateLimitError, openai.InternalServerError,
    httpx.TransportError, ConnectionError, TimeoutError,
)


def _fake() -> bool:
    """LLM_PROVIDER=fake, the scripted model of app/fake_llm.py (tests, a deploy check; no key)."""
    return settings.llm_provider.strip().lower() == "fake"


def model_name(tier: str = "small") -> str:
    from app.fake_llm import PREFIX

    return (PREFIX if _fake() else "") + settings.model_for(tier)


def chat_model(tier: str = "small") -> BaseChatModel:
    return chat_model_named(model_name(tier))


def _key() -> str:
    provider = settings.llm_provider.strip().lower()
    if provider != "openrouter":
        raise ValueError(f"LLM_PROVIDER={provider!r} is not supported (only 'openrouter', or 'fake' for tests)")
    key = settings.openrouter_api_key.strip()
    if not key:
        raise RuntimeError("OPENROUTER_API_KEY is not set (on AWS it comes from SSM Parameter Store, or AgentCore Identity for the agents)")
    return key


def chat_model_named(model: str, reasoning_effort: str = "") -> BaseChatModel:
    """reasoning_effort: how much a thinking model may think before it answers."""
    if _fake():
        from app import fake_llm

        return fake_llm.chat_model(model)
    key = _key()
    body: dict = {"usage": {"include": True}}  # ask OpenRouter to report the real cost of each call
    if reasoning_effort:
        body["reasoning"] = {"effort": reasoning_effort}
    return ChatOpenAI(
        model=model,
        base_url=OPENROUTER_URL,
        api_key=key,
        temperature=0,  # reading papers: we want the same answer every time, not creativity
        timeout=settings.llm_timeout_s,  # a hung call must not hold a file past its lease
        # No hidden retries inside the client. ModelRetryMiddleware retries instead, so every
        # attempt passes the rate limiter and is written to the cost ledger.
        max_retries=0,
        # Our answers are small forms (a few hundred tokens). Without a cap every call reserves the
        # model's maximum (65,536 tokens), and OpenRouter refuses calls (402) once the balance is
        # below what that reservation would cost, long before the money is really spent.
        max_tokens=4096,
        extra_body=body,
    )


def embed(texts: list[str]) -> list[list[float]]:
    """Texts -> vectors (settings.embedding_model), for similar past cases in pgvector.
    One API call for the whole list, written to the cost ledger as agent "embedder"."""
    import time

    from app.agents import ledger
    from app.agents.ledger import tracking

    if _fake():
        from app import fake_llm

        return fake_llm.embed(texts)
    client =openai.OpenAI(base_url=OPENROUTER_URL, api_key=_key(), timeout=settings.llm_timeout_s, max_retries=2)
    from app.observability import tracing

    started = time.perf_counter()
    with tracking(agent="embedder"), tracing.span(
            f"embeddings {settings.embedding_model}", kind=tracing.SpanKind.CLIENT,
            **{"gen_ai.operation.name": "embeddings", "gen_ai.request.model": settings.embedding_model,
               "crossexam.texts": len(texts)}):
        try:
            r = client.embeddings.create(model=settings.embedding_model, input=texts)
        except Exception as e:
            ledger.record(model=settings.embedding_model, ok=False, ms=round((time.perf_counter() - started) * 1000),
                          error=f"{type(e).__name__}: {e}")
            raise
        ledger.record(model=settings.embedding_model, ok=True, ms=round((time.perf_counter() - started) * 1000),
                      tokens_in=r.usage.prompt_tokens, cost=getattr(r.usage, "cost", 0) or 0)
    vectors = [d.embedding for d in sorted(r.data, key=lambda d: d.index)]
    if any(len(v) != settings.embedding_dims for v in vectors):
        raise ValueError(f"{settings.embedding_model} returned {len(vectors[0])} numbers, expected {settings.embedding_dims}")
    return vectors
