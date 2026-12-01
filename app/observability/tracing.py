"""Traces. Where did the time go inside ONE unit of work?

A trace is a tree of spans (named, timed steps); each span knows its parent. Logs say what
happened, metrics how much and how often; a trace says, for one file or one shipment, which
step took the time: the queue, the reading, the model, a tool.

    read_file  0001_bundle_scan.pdf                              2.4 s   (one trace per file)
     ├─ read file                                                2.4 s
     │   ├─ invoke_agent classifier
     │   │   └─ chat fake:google/gemini-3.5-flash-lite           0.8 s   tokens in/out, cost
     │   └─ invoke_agent extractor  ×3 ...

    investigate_pack  PO-40002                                  31 s    (one trace per shipment)
     └─ invoke_agent supervisor
         ├─ chat ...
         ├─ execute_tool pack_overview
         └─ execute_tool ask_exception_agent
             └─ invoke_agent exception
                 ├─ chat ...  └─ execute_tool match_engine ...

ONE TRACE PER TASK, LINKED TO ITS SENDER. A month-end upload fans out into thousands of file reads,
then a grouping, then investigations, then resolver runs that wait days for a person. As one trace
that would be enormous and hours long. So every task starts its own trace, with a LINK to the span
that sent it (the upload request, the grouping, a person's answer): small traces, still connected.
The W3C `traceparent` of the sender travels in the message's headers (app/workers/queue.py).

Spans carry ids as attributes (crossexam.batch_id, crossexam.pack_id, crossexam.file): unlike metric
labels, ids are what traces are for. They never carry prompts, paper text or amounts typed by
people: only names, sizes, tokens and cost.

TRACES_EXPORTER: otlp (to the collector) | console | none | memory (tests). The API's request spans come
from FastAPI's own OpenTelemetry support; everything else is started here.
"""

from __future__ import annotations

import socket
from collections.abc import Iterator
from contextlib import contextmanager

from opentelemetry import context as otel_context
from opentelemetry import propagate, trace
from opentelemetry.trace import Link, SpanKind, Status, StatusCode

from app.config import settings

_exporter = None  # InMemorySpanExporter when TRACES_EXPORTER=memory
_started = False
tracer = trace.get_tracer("crossexam")


def setup() -> None:
    """Once per process (the API at import, a Lambda at its first message). Until then spans are no-ops."""
    global _started, _exporter
    if _started or settings.traces_exporter == "none":
        return
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter, SimpleSpanProcessor
    from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

    provider = TracerProvider(
        resource=Resource.create({"service.name": settings.service_name, "service.instance.id": socket.gethostname()}),
        # keep this share of NEW traces (a child follows its parent's choice). 1.0 by default; lower at month-end volume
        sampler=ParentBased(TraceIdRatioBased(settings.traces_sample_ratio)))
    if settings.traces_exporter == "otlp":
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))  # OTEL_EXPORTER_OTLP_ENDPOINT
    elif settings.traces_exporter == "console":
        provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
    else:  # memory
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        _exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(_exporter))
    trace.set_tracer_provider(provider)
    _started = True


def finished_spans() -> list:
    """Tests: every span finished so far."""
    return list(_exporter.get_finished_spans()) if _exporter else []


@contextmanager
def span(name: str, kind: SpanKind = SpanKind.INTERNAL, **attributes) -> Iterator[trace.Span]:
    """A child of whatever span is current. Attributes with None values are left out."""
    with tracer.start_as_current_span(name, kind=kind, attributes=_attrs(attributes)) as s:
        yield s


def _attrs(attributes: dict) -> dict:
    return {(k if "." in k else f"crossexam.{k}"): v for k, v in attributes.items() if v is not None}


# ---------- across the queue ----------

def inject(headers: dict) -> None:
    """Sender side: put the current span's W3C `traceparent` into a task's message headers."""
    propagate.inject(headers)


def start_task(name: str, headers: dict, **attributes):
    """Receiving side: a NEW trace for this piece of work, linked to the span that sent it. Returns a token for end_task()."""
    sender = trace.get_current_span(propagate.extract(headers or {})).get_span_context()
    links = [Link(sender)] if sender.is_valid else []
    s = tracer.start_span(name, context=otel_context.Context(),  # empty context: a new trace, not a child
                          kind=SpanKind.CONSUMER, links=links, attributes=_attrs(attributes))
    return s, otel_context.attach(trace.set_span_in_context(s))


def end_task(token, state: str | None) -> None:
    s, ctx_token = token
    if state == "FAILURE":
        s.set_status(Status(StatusCode.ERROR))
    s.set_attribute("crossexam.task.state", state or "")
    s.end()
    otel_context.detach(ctx_token)


def annotate(**attributes) -> None:
    """Add attributes to the current span (e.g. what a task turned out to be about)."""
    trace.get_current_span().set_attributes(_attrs(attributes))


def agent_span(name: str):
    """One agent run (OpenTelemetry's GenAI names, so trace tools recognise it)."""
    return span(f"invoke_agent {name}", **{"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": name})


def current_ids() -> dict:
    """{trace_id, span_id} of the current span, for log lines: a log line leads to its trace."""
    ctx = trace.get_current_span().get_span_context()
    if not ctx.is_valid:
        return {}
    return {"trace_id": format(ctx.trace_id, "032x"), "span_id": format(ctx.span_id, "016x")}
