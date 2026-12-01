""""Is it stuck or busy?" and the health checks. Independent of the month-end story: the work a test needs
is added inside a transaction and rolled back afterwards."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.observability.system import _verdict


@pytest.mark.parametrize("waiting,flow,oldest,verdict", [
    (0, 0, None, "idle"),       # nothing to do
    (5, 0, 30, "busy"),         # just arrived: give it time
    (5, 3, 9000, "busy"),       # old work, but things are finishing: busy (month end)
    (5, 0, 9000, "stuck"),      # old work and nothing finished: stuck
])
def test_verdict(waiting, flow, oldest, verdict):
    assert _verdict(waiting, flow, oldest).startswith(verdict)


def test_a_queue_shows_its_length_and_oldest_age(queue):
    from app.workers import queue as q

    before = len(queue.pending)
    q.send("read_file", 0, "bulk")
    try:
        n = queue.numbers()
        assert n["reader.bulk"]["waiting"] == 1 and n["reader.bulk"]["oldest_s"] is not None
        assert n["reader.urgent"] == {"waiting": 0, "oldest_s": None}
    finally:
        queue.pending = queue.pending[:before]


def test_old_work_with_nothing_finishing_is_stuck_then_idle_when_gone(api, queue):
    from app.db.models import Batch, BatchItem
    from app.db.session import session
    from app.observability.system import snapshot

    with session() as s:
        b = Batch(name="ops test", priority="normal", created_by="meera")
        b.items.append(BatchItem(name="x.pdf", sha256="0" * 64, queued_at=datetime.now(timezone.utc) - timedelta(hours=1)))
        s.add(b)
        s.flush()  # visible to this session's snapshot only; rolled back below
        reader = snapshot(s, queue)["pools"]["reader"]
        assert reader["waiting"] == 1 and reader["oldest_waiting_s"] >= 3600
        # Busy or stuck depends on whether files finished in the last 5 minutes, which depends on what ran
        # before this test (the month-end story reads 51); test_verdict covers both cases.
        assert reader["verdict"] in ("busy", f"stuck: nothing finished in 5 min, oldest waiting {reader['oldest_waiting_s']} s")
        s.rollback()
        assert snapshot(s, queue)["pools"]["reader"]["verdict"] == "idle"


def test_ops_endpoint_and_health(api):
    ops = api.get("/ops").json()
    assert set(ops["pools"]) == {"reader", "agent"} and "proposals_waiting" in ops["people"]
    assert api.get("/livez").json() == {"status": "ok"}
    ready = api.get("/readyz")
    assert ready.status_code == 200 and ready.json() == {"status": "ready", "database": "ok", "queue": "ok"}


def test_the_monitor_publishes_the_ledgers_previous_whole_minute(api):
    """Every model call (Lambdas and Runtime alike) is in the cost ledger; the monitor publishes the previous
    complete minute of it, so each minute is counted once whatever second the monitor runs at."""
    from decimal import Decimal

    from app.db.models import LLMCall
    from app.db.session import session
    from app.observability.monitor import ledger_points
    from app.observability.system import _ledger_last_minute

    now = datetime(2026, 12, 1, 10, 30, 41, tzinfo=timezone.utc)
    rows = [("exception", "m-large", True, Decimal("0.0100"), now.replace(minute=29, second=0)),   # in
            ("exception", "m-large", False, Decimal("0.0005"), now.replace(minute=29, second=59)),  # in, failed
            ("extractor", "m-small", True, Decimal("0.0001"), now.replace(minute=29, second=30)),   # in
            ("extractor", "m-small", True, Decimal("0.0100"), now.replace(minute=30, second=1)),    # this minute
            ("extractor", "m-small", True, Decimal("0.0100"), now.replace(minute=28, second=59))]   # before
    with session() as s:
        s.add_all([LLMCall(agent=a, model=m, ok=ok, cost=c, tokens_in=100, tokens_out=10, waited_ms=1500, at=at)
                   for a, m, ok, c, at in rows])
        s.flush()
        minute = _ledger_last_minute(s, now)
        s.rollback()
    assert (minute["from"], minute["to"]) == ("2026-12-01T10:29:00+00:00", "2026-12-01T10:30:00+00:00")
    points = {name: {tuple(sorted(labels.items())): v for labels, v in pts}
              for name, pts in ledger_points(minute["rows"]).items()}
    assert points["crossexam.ledger.cost"] == {(("agent", "exception"), ("model", "m-large")): 0.0105,
                                               (("agent", "extractor"), ("model", "m-small")): 0.0001}
    assert points["crossexam.ledger.calls"] == {
        (("agent", "exception"), ("model", "m-large"), ("ok", "false")): 1,
        (("agent", "exception"), ("model", "m-large"), ("ok", "true")): 1,
        (("agent", "extractor"), ("model", "m-small"), ("ok", "true")): 1}
    assert points["crossexam.ledger.tokens"][(("agent", "exception"), ("direction", "in"))] == 200
    assert points["crossexam.ledger.waited"] == {(("agent", "exception"),): 3.0, (("agent", "extractor"),): 1.5}
    assert ledger_points([]) == {"crossexam.ledger.calls": [], "crossexam.ledger.cost": [],
                                 "crossexam.ledger.tokens": [], "crossexam.ledger.waited": []}
