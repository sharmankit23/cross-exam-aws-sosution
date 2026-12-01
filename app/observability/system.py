""""Is it stuck, or just busy?" as numbers, and as a verdict per pool.

    snapshot(s, queue) -> {"pools": {...}, "queues": {...}, "people": {...}, "flow": {...}, ...}

Read from the queue (how many messages wait in each SQS queue) and PostgreSQL (the work the database
expects), never from a Lambda's memory: so it is right with nothing running, after a crash, and from any
process. GET /ops returns it; app/observability/monitor.py publishes it as metrics.

Three numbers decide it, per pool; none of them alone is enough:

  waiting   work the pool still has to do                     (a long queue may just be month end)
  flow      work it finished in the last 5 minutes            (moving?)
  oldest    how long the oldest waiting piece has waited      (a short queue can still be stuck)

  idle      nothing waiting
  busy      waiting, and work finished in the last 5 minutes (or the oldest is still young)
  stuck     waiting, and nothing finished while the oldest waited > STUCK_AFTER_S

Work waiting for a PERSON is reported apart: an agent's proposal waiting for approval is not stuck
machinery, and more Lambdas will not move it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import Batch, BatchItem, Decision, Investigation, LLMCall, Pack, Resolution

WINDOW = timedelta(minutes=5)


def _age(now: datetime, since: datetime | None) -> int | None:
    return max(0, round((now - since).total_seconds())) if since else None


def _verdict(waiting: int, flow: int, oldest: int | None) -> str:
    if not waiting:
        return "idle"
    if flow == 0 and oldest is not None and oldest > settings.stuck_after_s:
        return f"stuck: nothing finished in {WINDOW.seconds // 60} min, oldest waiting {oldest} s"
    return "busy"


def snapshot(s: Session, queue=None) -> dict:
    """queue: the backend from app/workers/queue.py, or None when it cannot be reached (then the queue
    numbers are unknown, and the database's view is all there is)."""
    now = datetime.now(timezone.utc)
    since = now - WINDOW
    q = queue.numbers() if queue is not None else {}

    def count_oldest(model, statuses, at):
        n, oldest = s.execute(select(func.count(), func.min(at)).where(model.status.in_(statuses))).one()
        return n, _age(now, oldest)

    # what the machines still have to do (the database's view: true whatever the queue holds)
    files, files_oldest = count_oldest(BatchItem, ("queued", "reading"), BatchItem.queued_at)
    grouping = s.scalar(select(func.count()).select_from(Batch).where(Batch.status == "grouping"))
    invs, invs_oldest = count_oldest(Investigation, ("queued", "running"), Investigation.queued_at)
    res, res_oldest = count_oldest(Resolution, ("queued", "running", "resuming"), Resolution.updated_at)
    # what people still have to do
    proposals, proposals_oldest = count_oldest(Resolution, ("waiting",), Resolution.updated_at)
    packs = {f"{route}/{status}": n for route, status, n in
             s.execute(select(Pack.route, Pack.status, func.count()).group_by(Pack.route, Pack.status))}
    # what was finished in the last 5 minutes
    files_done = dict(s.execute(select(BatchItem.status, func.count()).where(BatchItem.finished_at >= since)
                                .group_by(BatchItem.status)).all())
    invs_done = s.scalar(select(func.count()).select_from(Investigation).where(Investigation.finished_at >= since))
    # who decided (approvals and rejections): the automation rate
    by_system, by_people = s.execute(select(func.count().filter(Decision.decided_by == "system"),
                                            func.count().filter(Decision.decided_by != "system"))).one()
    calls, cost = s.execute(select(func.count(), func.coalesce(func.sum(LLMCall.cost), 0))
                            .where(LLMCall.at >= now - timedelta(hours=1))).one()
    ledger_minute = _ledger_last_minute(s, now)

    def pool_queue(pool: str) -> tuple[int, int | None]:
        rows = [v for k, v in q.items() if k.startswith(pool + ".")]
        ages = [v["oldest_s"] for v in rows if v["oldest_s"] is not None]
        return sum(v["waiting"] for v in rows), max(ages, default=None)

    pools = {}
    for pool, waiting, flow, oldest in (
            ("reader", files, sum(files_done.values()), files_oldest),
            ("agent", grouping + invs + res, invs_done, max([a for a in (invs_oldest, res_oldest) if a is not None],
                                                            default=None))):
        in_queue, queue_oldest = pool_queue(pool)
        pools[pool] = {"verdict": _verdict(waiting, flow, oldest),
                       "waiting": waiting, "oldest_waiting_s": oldest, "done_last_5_min": flow,
                       "in_queue": in_queue, "queue_oldest_s": queue_oldest}
    pools["agent"]["detail"] = {"batches_grouping": grouping, "investigations": invs, "resolutions": res}

    return {
        "at": now.isoformat(timespec="seconds"),
        "pools": pools,
        "people": {"proposals_waiting": proposals, "oldest_waiting_s": proposals_oldest,
                   "packs_to_decide": sum(n for k, n in packs.items() if k.endswith("/open") and
                                          not k.startswith("auto_approve"))},
        "flow": {"files_last_5_min": files_done, "investigations_last_5_min": invs_done,
                 "files_per_minute": round(sum(files_done.values()) / (WINDOW.seconds / 60), 1)},
        "queues": q,
        "packs": packs,
        "ai_last_hour": {"calls": calls, "cost_usd": f"{cost:.4f}"},
        "ai_last_minute": ledger_minute,
        "decisions": {"system": by_system, "people": by_people},
    }


def _ledger_last_minute(s: Session, now: datetime) -> dict:
    """The cost ledger's previous COMPLETE minute, by agent, model and ok: what the monitor publishes.

    Every model call is in the ledger (Lambdas and Runtime alike), so these are the one count of calls, tokens
    and cost for the dashboard. A whole minute that has ended, so each minute is counted once whatever second
    the monitor runs at; a minute whose run is missed is missing from the graphs (the ledger keeps it)."""
    end = now.replace(second=0, microsecond=0)
    start = end - timedelta(minutes=1)
    rows = s.execute(select(LLMCall.agent, LLMCall.model, LLMCall.ok, func.count(),
                            func.coalesce(func.sum(LLMCall.cost), 0), func.coalesce(func.sum(LLMCall.tokens_in), 0),
                            func.coalesce(func.sum(LLMCall.tokens_out), 0), func.coalesce(func.sum(LLMCall.waited_ms), 0))
                     .where(LLMCall.at >= start, LLMCall.at < end)
                     .group_by(LLMCall.agent, LLMCall.model, LLMCall.ok)).all()
    return {"from": start.isoformat(timespec="seconds"), "to": end.isoformat(timespec="seconds"),
            "rows": [{"agent": a, "model": m, "ok": ok, "calls": n, "cost_usd": float(c), "tokens_in": int(ti),
                      "tokens_out": int(to), "waited_s": int(w) / 1000} for a, m, ok, n, c, ti, to, w in rows]}
