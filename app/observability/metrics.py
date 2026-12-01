"""Metrics: numbers over time, pushed by each process to an OpenTelemetry collector.

    ECS task  ──OTLP/HTTP every METRICS_EVERY_S──► the ADOT sidecar ──► CloudWatch
    Lambda    ──EMF log lines, at the end of each invocation (flush)──► CloudWatch Logs ──► CloudWatch

Push, not scrape: nothing has to find each process's address (tasks and Lambdas come and go). Each process
says who it is (service.name, service.instance.id). A Lambda has no collector next to it and may be frozen
right after it returns, so it writes its numbers as CloudWatch Embedded Metric Format (EMF) lines in its own
log before it returns (flush()); CloudWatch Logs turns those lines into metrics.

Two kinds of numbers, on purpose:

  * what a PROCESS saw while working (here): how long each piece of work took, each model call, the wait
    for the rate limiter, refusals. Each process counts its own, which CloudWatch's delta handling expects.
  * what the SYSTEM looks like (system.py, published once a minute by the monitor): queue lengths, work
    waiting, the oldest waiting, work waiting for a person. Read from SQS and PostgreSQL, so they are right
    even when nothing runs, and counted once.

Labels: only small, fixed sets (task, queue, agent, model, outcome ...). NEVER an id: every distinct label
combination is a separate series, which CloudWatch bills per month (a pack_id label would be a new paid
metric per shipment). Ids belong in logs and traces.

METRICS_EXPORTER: otlp (to the collector) | emf (Lambda) | console (print, for a quick look) | none | memory (tests).
"""

from __future__ import annotations

import socket

from opentelemetry import metrics as otel

from app.config import settings

_reader = None      # the in-memory reader, when METRICS_EXPORTER=memory (tests)
_emf_reader = None  # the reader flush() turns into EMF lines, when METRICS_EXPORTER=emf
_started = False

SECONDS = [0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600]  # a piece of work: 20 ms to 10 min


def setup() -> None:
    """Once per process: the API at import, a Lambda at its first message, the monitor at its first run.
    Until it runs, the instruments below record nothing (they are the API's no-op proxies)."""
    global _started, _reader, _emf_reader
    if _started or settings.metrics_exporter == "none":
        return
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import (ConsoleMetricExporter, InMemoryMetricReader,
                                                  PeriodicExportingMetricReader)
    from opentelemetry.sdk.resources import Resource

    every_ms = settings.metrics_every_s * 1000
    if settings.metrics_exporter == "otlp":
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

        # endpoint from OTEL_EXPORTER_OTLP_ENDPOINT (the collector next to the process: http://localhost:4318)
        reader = PeriodicExportingMetricReader(OTLPMetricExporter(), export_interval_millis=every_ms)
    elif settings.metrics_exporter == "console":
        reader = PeriodicExportingMetricReader(ConsoleMetricExporter(), export_interval_millis=every_ms)
    elif settings.metrics_exporter == "emf":
        # DELTA: each flush reports what happened since the last one. A warm Lambda serves many messages in
        # one process; with running totals, every line would count the earlier messages again.
        from opentelemetry.sdk.metrics import Counter, Histogram, UpDownCounter
        from opentelemetry.sdk.metrics.export import AggregationTemporality

        delta = AggregationTemporality.DELTA
        reader = _emf_reader = InMemoryMetricReader(
            preferred_temporality={Counter: delta, UpDownCounter: delta, Histogram: delta})
    else:  # memory
        reader = _reader = InMemoryMetricReader()
    resource = Resource.create({"service.name": settings.service_name,
                                "service.instance.id": socket.gethostname()})  # one series per replica
    otel.set_meter_provider(MeterProvider(resource=resource, metric_readers=[reader]))
    _started = True


def flush() -> None:
    """Push what was recorded now, instead of at the next interval (a Lambda may be frozen before it)."""
    if _emf_reader is not None:
        import sys
        import time

        for line in emf_lines(_emf_reader.get_metrics_data(), settings.metrics_namespace, int(time.time() * 1000)):
            sys.stdout.write(line + "\n")  # raw, not through the JSON logger: CloudWatch reads the line as is
        sys.stdout.flush()
        return
    provider = otel.get_meter_provider()
    if _started and hasattr(provider, "force_flush"):
        provider.force_flush()


_UNITS = {"s": "Seconds", "ms": "Milliseconds", "By": "Bytes"}


def emf_lines(data, namespace: str, timestamp_ms: int) -> list[str]:
    """One EMF line per metric and label set. The labels become the metric's dimensions (the same small,
    fixed sets as everywhere: never an id). A histogram becomes two metrics, <name>.count and <name>.sum,
    so CloudWatch can show how many and the average (EMF has no buckets)."""
    import json

    out: list[str] = []

    def line(name: str, unit: str, value: float, attrs: dict) -> None:
        dims = {k: str(v).lower() if isinstance(v, bool) else str(v) for k, v in attrs.items()}
        out.append(json.dumps({"_aws": {"Timestamp": timestamp_ms, "CloudWatchMetrics": [
            {"Namespace": namespace, "Dimensions": [sorted(dims)], "Metrics": [{"Name": name, "Unit": unit}]}]},
            **dims, name: value}, separators=(",", ":")))

    for rm in (data.resource_metrics if data else []):
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                unit = _UNITS.get(m.unit or "", "None")
                for p in m.data.data_points:
                    attrs = dict(p.attributes or {})
                    if hasattr(p, "bucket_counts"):  # a histogram
                        if p.count:
                            line(f"{m.name}.count", "Count", p.count, attrs)
                            line(f"{m.name}.sum", unit, p.sum, attrs)
                    elif p.value is not None:
                        line(m.name, unit, p.value, attrs)
    return out


def collected() -> dict[str, list[tuple[dict, float]]]:
    """Tests: {metric name: [(labels, value), ...]} recorded so far (sum for counters, count for histograms)."""
    out: dict[str, list[tuple[dict, float]]] = {}
    data = _reader.get_metrics_data() if _reader else None
    for rm in (data.resource_metrics if data else []):
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                for p in m.data.data_points:
                    value = getattr(p, "value", None)
                    out.setdefault(m.name, []).append((dict(p.attributes), value if value is not None else p.count))
    return out


_m = otel.get_meter("crossexam")

# ---- the work of one process ----
task_duration = _m.create_histogram(
    "crossexam.task.duration", unit="s", explicit_bucket_boundaries_advisory=SECONDS,
    description="How long a task ran, by task and how it ended (SUCCESS, RETRY, FAILURE)")
# API requests: FastAPI records them itself, as the standard http.server.request.duration (app/api/main.py)
llm_calls = _m.create_counter("crossexam.llm.calls", description="Model calls, by agent, model and ok (paid or failed)")
llm_duration = _m.create_histogram("crossexam.llm.duration", unit="s", explicit_bucket_boundaries_advisory=SECONDS,
                                   description="How long a model call took (without the rate limiter's wait)")
llm_tokens = _m.create_counter("crossexam.llm.tokens", unit="{token}", description="Tokens, by agent, model and direction")
llm_cost = _m.create_counter("crossexam.llm.cost", unit="USD", description="AI spend reported by the provider")
ratelimit_wait = _m.create_histogram(
    "crossexam.llm.ratelimit.wait", unit="s", explicit_bucket_boundaries_advisory=SECONDS,
    description="Time a model call waited for the shared rate limiter: rising = the provider limit is the bottleneck")
refused = _m.create_counter("crossexam.audit.refused", description="Attempts the rules stopped, by action")
injection_lines = _m.create_counter(
    "crossexam.injection.lines",
    description="Lines addressed to an AI, removed before any model saw them, by where (paper | tool_result)")
pii_masked = _m.create_counter(
    "crossexam.pii.masked",
    description="Personal or banking details masked before a model saw them, by kind (bank_account | ifsc | pan | "
                "email | phone) and where (paper | tool_result)")
low_confidence_papers = _m.create_counter(
    "crossexam.reading.low_confidence",
    description="Papers whose first reading was below READING_CONFIDENCE_MIN, by doc_type and outcome "
                "(cleared_by_reread | to_person)")
auto_approve = _m.create_counter("crossexam.auto_approve",
                                 description="Clean shipments approved automatically, or left for a person (over the limit)")


def record_llm_call(*, agent: str, model: str, ok: bool, ms: int, waited_ms: int, tokens_in: int, tokens_out: int,
                    cost: float) -> None:
    """Called by the cost ledger (app/agents/ledger.py) for every model call: one place, every call."""
    labels = {"agent": agent or "none", "model": model}
    llm_calls.add(1, {**labels, "ok": ok})
    llm_duration.record(ms / 1000, labels)
    ratelimit_wait.record(waited_ms / 1000, {"agent": labels["agent"]})
    if tokens_in:
        llm_tokens.add(tokens_in, {**labels, "direction": "in"})
    if tokens_out:
        llm_tokens.add(tokens_out, {**labels, "direction": "out"})
    if cost:
        llm_cost.add(float(cost), labels)
