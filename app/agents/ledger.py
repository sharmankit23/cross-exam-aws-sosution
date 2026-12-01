"""The cost ledger. One row in `llm_calls` for every real API call, paid or failed.

Summing cost from the messages an agent returns would miss calls that failed and were retried,
calls that went to the fallback model, and calls a crashed Lambda paid for. The
ledger is written by middleware around the model call itself, so nothing that reaches the provider
escapes it.

What a call was for comes from labels set around the work, not passed through every function:

    with tracking(batch_item_id=7, file_sha256="ab12..."):   # pipeline: this file
        with tracking(agent="extractor"):                     # agents: this agent
            ... every model call in here is written with both labels

Outside any `tracking` block nothing is written.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal

log = logging.getLogger(__name__)

_labels: ContextVar[dict | None] = ContextVar("llm_call_labels", default=None)
LABELS = ("agent", "batch_item_id", "file_sha256", "pack_id")


@contextmanager
def tracking(**labels) -> Iterator[None]:
    """Every model call inside this block is written to the ledger with these labels (see LABELS).
    Blocks nest: an inner block adds labels to the outer ones."""
    unknown = set(labels) - set(LABELS)
    if unknown:
        raise ValueError(f"unknown ledger labels: {', '.join(sorted(unknown))}")
    token = _labels.set({**(_labels.get() or {}), **labels})
    try:
        yield
    finally:
        _labels.reset(token)


def labels() -> dict:
    """The labels set now."""
    return dict(_labels.get() or {})


def active() -> bool:
    return _labels.get() is not None


def record(*, model: str, ok: bool, ms: int, waited_ms: int = 0, tokens_in: int = 0, tokens_out: int = 0,
           cost: float | str = 0, error: str = "") -> None:
    """Write one call. Its own transaction: the row stays even if the file's work is rolled back
    (the money was spent either way). A ledger that cannot be written is logged, never fatal: the
    answer was already paid for, and failing the reading now would only pay for it again."""
    labels = _labels.get()
    from app.observability.metrics import record_llm_call  # the same call, as numbers over time

    record_llm_call(agent=(labels or {}).get("agent", ""), model=model, ok=ok, ms=ms, waited_ms=waited_ms,
                    tokens_in=tokens_in, tokens_out=tokens_out, cost=float(cost or 0))
    if labels is None:
        return
    from app.db.models import LLMCall
    from app.db.session import session

    try:
        with session() as s:
            s.add(LLMCall(agent=labels.get("agent", ""), model=model, ok=ok, ms=ms, waited_ms=waited_ms,
                          tokens_in=tokens_in, tokens_out=tokens_out, cost=Decimal(str(cost or 0)),
                          error=error[:500], batch_item_id=labels.get("batch_item_id"),
                          file_sha256=labels.get("file_sha256", ""), pack_id=labels.get("pack_id")))
            s.commit()
    except Exception:  # noqa: BLE001
        log.exception("could not write the cost ledger row for a %s call", model)
