"""The monitor: publishes the system's numbers (system.py) as metrics, once a minute, from ONE place.

    publish()        run by a schedule once a minute (an EventBridge-triggered Lambda)

Why one place: the system's numbers (queue lengths, work waiting, the oldest waiting, work waiting for a
person) are the same whoever reads them. Published by every API task or Lambda, each would be counted
several times; published by one scheduled run, once. It holds no state and does no work, so if it fails,
nothing stops: only the numbers pause (and that gap is itself visible to an alarm).

It also writes one log line whenever a pool's verdict changes (busy -> stuck, stuck -> busy ...).
"""

from __future__ import annotations

from opentelemetry import metrics as otel
from opentelemetry.metrics import Observation

from app.config import settings
from app.db.session import session
from app.observability import logging as obs
from app.observability import metrics
from app.observability.system import snapshot

log = obs.get_logger("app.monitor")
_latest: dict = {}


def _gauges() -> None:
    """Gauges read the latest snapshot whenever the metrics are exported."""
    m = otel.get_meter("crossexam.monitor")

    def each(path: str, labels_of, value_of):
        def callback(_options):
            snap = _latest
            if not snap:
                return []
            return [Observation(value_of(v), labels_of(k)) for k, v in snap[path].items() if value_of(v) is not None]
        return callback

    def one(get):
        def callback(_options):
            value = get(_latest) if _latest else None
            return [Observation(value)] if value is not None else []
        return callback

    m.create_observable_gauge("crossexam.queue.length", [each("queues", lambda k: {"queue": k}, lambda v: v["waiting"])],
                              description="Messages waiting in each SQS queue")
    m.create_observable_gauge("crossexam.queue.oldest_age", [each("queues", lambda k: {"queue": k}, lambda v: v["oldest_s"])],
                              unit="s", description="How long the oldest message in each queue has waited (empty on SQS: CloudWatch has it)")
    m.create_observable_gauge("crossexam.pool.waiting", [each("pools", lambda k: {"pool": k}, lambda v: v["waiting"])],
                              description="Work a pool still has to do, from the database")
    m.create_observable_gauge("crossexam.pool.oldest_waiting", [each("pools", lambda k: {"pool": k},
                                                                       lambda v: v["oldest_waiting_s"])],
                              unit="s", description="How long the pool's oldest waiting work has waited")
    m.create_observable_gauge("crossexam.pool.done", [each("pools", lambda k: {"pool": k}, lambda v: v["done_last_5_min"])],
                              description="Work a pool finished in the last 5 minutes")
    m.create_observable_gauge("crossexam.pool.stuck", [each("pools", lambda k: {"pool": k},
                                                              lambda v: int(v["verdict"].startswith("stuck")))],
                              description="1 while the pool is stuck (see system.py), else 0: the alarm")
    m.create_observable_gauge("crossexam.people.proposals_waiting", [one(lambda s: s["people"]["proposals_waiting"])],
                              description="Agent proposals waiting for a person")
    m.create_observable_gauge("crossexam.people.oldest_waiting", [one(lambda s: s["people"]["oldest_waiting_s"])],
                              unit="s", description="How long the oldest proposal has waited for a person")
    m.create_observable_gauge("crossexam.packs", [each("packs", lambda k: dict(zip(("route", "status"), k.split("/"))),
                                                        lambda v: v)],
                              description="Shipments by route and status (the business view)")
    m.create_observable_gauge("crossexam.decisions", [each("decisions", lambda k: {"by": k}, lambda v: v)],
                              description="Shipments decided, by system (automatic approval) or by people")
    m.create_observable_gauge("crossexam.llm.cost.last_hour", [one(lambda s: float(s["ai_last_hour"]["cost_usd"]))],
                              unit="USD", description="AI spend in the cost ledger over the last hour")

    # The cost ledger's previous complete minute (system.py): every model call, from the Lambdas and from the
    # agents in Runtime alike, counted once. Summed over time on the dashboard; zero minutes publish nothing.
    def ledger(name: str):
        def callback(_options):
            rows = (_latest.get("ai_last_minute") or {}).get("rows", []) if _latest else []
            return [Observation(value, labels) for labels, value in ledger_points(rows)[name]]
        return callback

    m.create_observable_gauge("crossexam.ledger.calls", [ledger("crossexam.ledger.calls")],
                              description="Model calls in the previous minute (cost ledger), by agent, model and ok")
    m.create_observable_gauge("crossexam.ledger.cost", [ledger("crossexam.ledger.cost")], unit="USD",
                              description="AI spend in the previous minute (cost ledger), by agent and model")
    m.create_observable_gauge("crossexam.ledger.tokens", [ledger("crossexam.ledger.tokens")],
                              description="Tokens in the previous minute (cost ledger), by agent and direction")
    m.create_observable_gauge("crossexam.ledger.waited", [ledger("crossexam.ledger.waited")], unit="s",
                              description="Seconds model calls waited for the shared rate limiter in the previous "
                                          "minute (cost ledger), by agent: rising = the provider limit is the bottleneck")


def ledger_points(rows: list[dict]) -> dict[str, list[tuple[dict, float]]]:
    """The ledger rows of one minute (system.py) as metric points: {name: [(labels, value)]}. Rows that end up
    with the same labels (a model's paid and failed calls, for the cost) are added up."""
    out: dict[str, dict[tuple, float]] = {"crossexam.ledger.calls": {}, "crossexam.ledger.cost": {},
                                          "crossexam.ledger.tokens": {}, "crossexam.ledger.waited": {}}

    def add(name: str, labels: dict, value: float) -> None:
        key = tuple(sorted(labels.items()))
        out[name][key] = out[name].get(key, 0) + value

    for r in rows:
        add("crossexam.ledger.calls", {"agent": r["agent"], "model": r["model"], "ok": str(r["ok"]).lower()}, r["calls"])
        add("crossexam.ledger.cost", {"agent": r["agent"], "model": r["model"]}, r["cost_usd"])
        add("crossexam.ledger.tokens", {"agent": r["agent"], "direction": "in"}, r["tokens_in"])
        add("crossexam.ledger.tokens", {"agent": r["agent"], "direction": "out"}, r["tokens_out"])
        add("crossexam.ledger.waited", {"agent": r["agent"]}, r["waited_s"])
    return {name: [(dict(k), v) for k, v in points.items()] for name, points in out.items()}


def run_once(q) -> dict:
    global _latest
    with session() as s:
        snap = snapshot(s, q)
    before = {p: v["verdict"] for p, v in (_latest.get("pools") or {}).items()}
    for pool, v in snap["pools"].items():
        if before.get(pool) != v["verdict"]:
            (log.warning if v["verdict"].startswith("stuck") else log.info)(
                "pool verdict", pool=pool, verdict=v["verdict"], waiting=v["waiting"],
                oldest_waiting_s=v["oldest_waiting_s"])
    _latest = snap
    return snap


_ready = False


def publish() -> dict:
    """Take one snapshot and push it now (a scheduled Lambda lives only for this one call)."""
    global _ready
    from app.workers import queue

    if not _ready:
        obs.configure()
        metrics.setup()
        _gauges()
        _ready = True
    snap = run_once(queue.backend())
    metrics.flush()
    return snap
