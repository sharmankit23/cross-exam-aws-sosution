"""The log lines themselves. No database: these run in a second."""

from __future__ import annotations

import io
import json
import logging
import sys

import pytest

from app.observability import logging as obs


@pytest.fixture
def lines():
    """Send every log line to a buffer; return a function giving the lines written so far, parsed."""
    buf = io.StringIO()
    obs.configure(stream=buf)
    obs.clear()
    yield lambda: [json.loads(x) for x in buf.getvalue().splitlines()]
    obs.clear()
    obs.configure(stream=sys.stdout)


def test_one_json_object_per_line_with_the_bound_ids(lines):
    obs.bind(request_id="r-1", batch_id=2, file=None)  # None: left out, not written as null
    obs.get_logger("app.test").info("file read", papers=3, ms=412)
    [line] = lines()
    assert line["event"] == "file read" and line["papers"] == 3 and line["ms"] == 412
    assert line["request_id"] == "r-1" and line["batch_id"] == 2 and "file" not in line
    assert line["level"] == "info" and line["logger"] == "app.test" and line["service"]
    assert line["timestamp"].endswith("Z")


def test_plain_logging_lines_are_json_with_the_same_ids(lines):
    """uvicorn, boto3 and parts of our own code use the standard logging module: same format, same ids."""
    obs.bind(request_id="r-2")
    logging.getLogger("app.workers.jobs").warning("queue unreachable: batch %s is saved", 7)
    [line] = lines()
    assert line["event"] == "queue unreachable: batch 7 is saved" and line["request_id"] == "r-2"
    assert line["level"] == "warning" and line["logger"] == "app.workers.jobs"


def test_the_ledger_labels_are_on_the_line_too(lines):
    from app.agents.ledger import tracking

    with tracking(agent="extractor", pack_id=5):
        obs.get_logger().info("model answered")
    [line] = lines()
    assert line["agent"] == "extractor" and line["pack_id"] == 5


def test_bound_ids_end_with_their_block(lines):
    with obs.bound(pack_id=9):
        obs.get_logger().info("inside")
    obs.get_logger().info("outside")
    inside, outside = lines()
    assert inside["pack_id"] == 9 and "pack_id" not in outside


def test_secrets_never_reach_a_line(lines, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "openrouter_api_key", "abcd1234efgh5678")
    log = obs.get_logger()
    log.info("calling", api_key="abcd1234efgh5678", authorization="Bearer xyz.abc", tokens_in=812)
    log.error("provider said: invalid key abcd1234efgh5678 (sk-or-v1-0123456789abcdef)")
    try:
        raise RuntimeError("401 for key abcd1234efgh5678")
    except RuntimeError:
        log.exception("model call failed")
    text = "\n".join(json.dumps(x) for x in lines())
    assert "abcd1234efgh5678" not in text and "sk-or-v1-0123456789abcdef" not in text and "xyz.abc" not in text
    first = lines()[0]
    assert first["api_key"] == first["authorization"] == obs.REDACTED
    assert first["tokens_in"] == 812, "a count of tokens is not a secret"


def test_a_line_written_inside_a_span_carries_its_trace(lines):
    from app.observability import tracing

    tracing.setup()
    with tracing.span("read file") as s:
        obs.get_logger().info("inside a span")
    [line] = lines()
    assert line["trace_id"] == format(s.get_span_context().trace_id, "032x")
    assert line["span_id"] == format(s.get_span_context().span_id, "016x")


def test_a_task_starts_a_new_trace_linked_to_its_sender():
    from opentelemetry import trace

    from app.observability import tracing

    tracing.setup()
    headers: dict = {}
    with tracing.span("POST /batches") as sender:
        tracing.inject(headers)
    assert headers["traceparent"].split("-")[1] == format(sender.get_span_context().trace_id, "032x")
    token = tracing.start_task("crossexam.read_file", headers, batch_item_id=7)
    task = trace.get_current_span()
    tracing.end_task(token, "SUCCESS")
    assert task.get_span_context().trace_id != sender.get_span_context().trace_id, "its own trace"
    assert task.links[0].context.span_id == sender.get_span_context().span_id, "linked to the sender"
    assert task.attributes["crossexam.batch_item_id"] == 7 and task.attributes["crossexam.task.state"] == "SUCCESS"


def test_agentcores_start_probe_is_debug_not_a_warning(lines, monkeypatch):
    """AgentCore's probe of a new microVM makes uvicorn warn once per job; in the Runtime server it is debug.
    Only that exact message: any other uvicorn warning stays a warning."""
    from app.workers.runtime_server import _StartProbe, quiet_start_probe

    uv = logging.getLogger("uvicorn.error")
    monkeypatch.setattr(uv, "filters", list(uv.filters))  # leave the logger as it was after the test
    quiet_start_probe()
    quiet_start_probe()
    assert sum(isinstance(f, _StartProbe) for f in uv.filters) == 1
    uv.warning("Invalid HTTP request received.")
    uv.warning("Invalid HTTP request received, but another one.")
    assert [(x["level"], x["event"]) for x in lines()] == [
        ("warning", "Invalid HTTP request received, but another one.")]

    root = logging.getLogger()
    before = root.level
    root.setLevel(logging.DEBUG)  # with LOG_LEVEL=debug it is still there (setLevel: logging caches levels)
    try:
        uv.warning("Invalid HTTP request received.")
    finally:
        root.setLevel(before)
    assert (lines()[-1]["level"], lines()[-1]["event"]) == ("debug", "Invalid HTTP request received.")
