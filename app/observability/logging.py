"""Structured logs. One JSON object per line, on stdout, from every process.

    {"timestamp": "2026-11-25T08:14:03.512Z", "level": "info", "service": "reader",
     "logger": "app.services.pipeline", "event": "file read", "request_id": "3f9c...",
     "task": "crossexam.read_file", "batch_item_id": 7, "batch_id": 2, "file": "0001_bundle_scan.pdf",
     "papers": 3, "ms": 412}

Why JSON: a person reads a line; a machine reads millions. With fields, "every line about batch 2" or
"every refused approval today" is one query instead of a grep through prose. On AWS ECS sends
stdout to CloudWatch Logs, whose Logs Insights reads these fields as they are:
    fields @timestamp, event, file | filter batch_id = 2 | sort @timestamp

Where the ids come from: nobody passes them around. They are BOUND once per unit of work, in a
context variable, and every line written inside it carries them:
    the API       request_id, user, method, path     (middleware in app/api/main.py)
    a task        task, task_id, its id argument, and the request_id of the upload that caused it
                  (app/workers/runner.py)
    the pipeline  batch_id, file, pack_id ...         (bind() where the work is)
    the ledger    agent, pack_id, file_sha256 ...     (ledger.tracking, merged in, not repeated)

Everything goes through Python's standard `logging`, so lines from uvicorn, boto3 and other libraries come
out as JSON with the same ids too. LOG_FORMAT=console prints the same lines for people instead.

Secrets never reach a line: fields named like a key, token or password are replaced, and the
OpenRouter key's value is removed from any text (an exception message, say) before it is written.
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TextIO

import structlog
import structlog.tracebacks
from structlog.contextvars import bind_contextvars, bound_contextvars, clear_contextvars, get_contextvars

from app.config import settings

_configured = False

# Field names whose value is a secret (but not e.g. tokens_in, a count of tokens).
SECRET_NAME = re.compile(r"(^|_)(api_?key|key|token|secret|password|authorization|cookie)$", re.I)
SECRET_TEXT = re.compile(r"sk-or-[A-Za-z0-9_-]{8,}|sk-[A-Za-z0-9_-]{20,}|Bearer\s+[A-Za-z0-9._-]+")
REDACTED = "[redacted]"


def _ledger_labels(_, __, event: dict) -> dict:
    """The cost ledger's labels (agent, pack_id, file_sha256, batch_item_id) are context too."""
    from app.agents.ledger import _labels

    for k, v in (_labels.get() or {}).items():
        event.setdefault(k, v)
    return event


def _trace(_, __, event: dict) -> dict:
    """The trace and span this line was written in, so a log line leads to its trace."""
    from app.observability.tracing import current_ids

    for k, v in current_ids().items():
        event.setdefault(k, v)
    return event


def _service(_, __, event: dict) -> dict:
    event.setdefault("service", settings.service_name)
    return event


def _redact(_, __, event: dict) -> dict:
    """Also inside nested values: an exception arrives as a list of dicts (its type, message, frames)."""
    key = settings.openrouter_api_key.strip()

    def clean(value):
        if isinstance(value, str):
            value = SECRET_TEXT.sub(REDACTED, value)
            return value.replace(key, REDACTED) if len(key) >= 8 else value
        if isinstance(value, dict):
            return {k: REDACTED if isinstance(k, str) and SECRET_NAME.search(k) else clean(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [clean(v) for v in value]
        return value

    return clean(event)


def configure(stream: TextIO | None = None) -> None:
    """Once per process: the API at start, a Lambda at its first message.
    `stream`: where lines go (stdout; a test passes its own)."""
    global _configured
    if _configured and stream is None:
        return
    shared = [
        structlog.contextvars.merge_contextvars,
        _ledger_labels,
        _trace,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True, key="timestamp"),
        _service,
    ]
    json_lines = settings.log_format != "console"
    renderer = structlog.processors.JSONRenderer() if json_lines else structlog.dev.ConsoleRenderer(colors=False)
    formatter = structlog.stdlib.ProcessorFormatter(
        # lines from plain `logging` (uvicorn, libraries, parts of our own code)
        foreign_pre_chain=[*shared, structlog.stdlib.ExtraAdder()],
        processors=[structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                    # an exception as data (type, message, file and line of each frame); never the frames'
                    # local variables, which can hold anything, a key included
                    structlog.processors.ExceptionRenderer(structlog.tracebacks.ExceptionDictTransformer(
                        show_locals=False)) if json_lines else structlog.processors.format_exc_info,
                    _redact, renderer])
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(formatter)
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(settings.log_level.upper())

    # uvicorn brings its own handlers and format: send its lines through ours instead
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        lg.handlers, lg.propagate = [], True
    logging.getLogger("uvicorn.access").disabled = True  # the API's middleware logs each request, with ids
    for noisy, level in (("httpx", "WARNING"), ("httpcore", "WARNING"), ("openai", "WARNING"),
                         ("botocore", "WARNING"), ("alembic", "WARNING")):
        logging.getLogger(noisy).setLevel(level)

    structlog.configure(
        processors=[*shared, structlog.stdlib.PositionalArgumentsFormatter(),
                    structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=stream is None,
    )
    _configured = True


def get_logger(name: str = "crossexam"):
    """log = get_logger(__name__); log.info("file read", papers=3, ms=412): an event and its fields."""
    return structlog.stdlib.get_logger(name)


def bind(**ids) -> None:
    """Add ids to every line written from here on in this unit of work (None values are skipped)."""
    bind_contextvars(**{k: v for k, v in ids.items() if v is not None})


@contextmanager
def bound(**ids) -> Iterator[None]:
    """Ids only for the lines written inside this block."""
    with bound_contextvars(**{k: v for k, v in ids.items() if v is not None}):
        yield


def clear() -> None:
    """Start a new unit of work with no ids (a request, a task)."""
    clear_contextvars()


def context() -> dict:
    """The ids bound now (the audit log copies request_id from here)."""
    return get_contextvars()
