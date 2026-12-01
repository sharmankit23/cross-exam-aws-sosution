"""The numbers for the people who use CrossExam: GET /numbers?hours=..., the screen's Numbers view.

Two kinds, kept apart on purpose:

  in the window   what HAPPENED in the last `hours`: model calls and their cost (the cost ledger), decisions
                  (who decided: the system or a person), files and papers read (files.received_at)
  right now       where things STAND: shipments by route and status, open ones and the oldest of them,
                  proposals waiting for a person (whenever they started)

Everything is read from PostgreSQL, so it matches the rest of the screen; the CloudWatch dashboard shows the
same ledger for whoever runs the system. Plain code, no model: these are counts and sums.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import BatchItem, Decision, Document, File, LLMCall, Pack, Resolution
from app.rules.authority import SYSTEM

READING_AGENTS = ("classifier", "extractor", "extractor (re-read)")  # every other agent investigates or resolves
CENT = Decimal("0.0001")


def _usd(x) -> str:
    return str(Decimal(x or 0).quantize(CENT))


def _age_s(now: datetime, since: datetime | None) -> int | None:
    return max(0, round((now - since).total_seconds())) if since else None


def numbers(s: Session, hours: int) -> dict:
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)
    return {"window": {"hours": hours, "since": since.isoformat(timespec="seconds")},
            "now": _now(s, now), "automation": _automation(s, since), "cost": _cost(s, since),
            "reading": _reading(s, since)}


def _now(s: Session, now: datetime) -> dict:
    by_route: dict[str, dict[str, int]] = {}
    for route, status, n in s.execute(select(Pack.route, Pack.status, func.count()).group_by(Pack.route, Pack.status)):
        by_route.setdefault(route, {})[status] = n
    open_n, oldest = s.execute(select(func.count(), func.min(Pack.created_at)).where(Pack.status == "open")).one()
    proposals, proposals_oldest = s.execute(select(func.count(), func.min(Resolution.updated_at))
                                            .where(Resolution.status == "waiting")).one()
    return {"shipments": sum(sum(v.values()) for v in by_route.values()), "open": open_n,
            "oldest_open_s": _age_s(now, oldest), "by_route": by_route,
            "proposals_waiting": proposals, "oldest_proposal_s": _age_s(now, proposals_oldest)}


def _automation(s: Session, since: datetime) -> dict:
    """Decisions in the window. Automatic = made by `system` (a clean shipment within the limit)."""
    rows = [(by == SYSTEM, d, n, amount) for by, d, n, amount in s.execute(
        select(Decision.decided_by, Decision.decision, func.count(), func.coalesce(func.sum(Decision.amount), 0))
        .where(Decision.decided_at >= since).group_by(Decision.decided_by, Decision.decision))]
    count: dict[tuple[bool, str], int] = {}
    for auto, d, n, _ in rows:
        count[(auto, d)] = count.get((auto, d), 0) + n
    by_system = sum(n for (auto, _), n in count.items() if auto)
    decided = sum(count.values())
    return {"decided": decided, "by_system": by_system, "by_people": decided - by_system,
            "approved": sum(n for (_, d), n in count.items() if d == "approve"),
            "rejected": sum(n for (_, d), n in count.items() if d == "reject"),
            "automatic_pct": round(100 * by_system / decided, 1) if decided else None,
            "approved_amount": str(sum((Decimal(a) for _, d, _, a in rows if d == "approve"), Decimal("0.00")))}


def _cost(s: Session, since: datetime) -> dict:
    """The cost ledger in the window: every real model call, paid or failed, by agent and by model."""
    in_window = LLMCall.at >= since

    def grouped(col, latency: bool = False) -> list[dict]:
        cols = [col, func.count(), func.count().filter(LLMCall.ok.is_(False)), func.coalesce(func.sum(LLMCall.cost), 0)]
        if latency:  # how long a call took, typical and slow (PostgreSQL computes the percentiles)
            cols += [func.percentile_cont(0.5).within_group(LLMCall.ms), func.percentile_cont(0.95).within_group(LLMCall.ms)]
        out = []
        for row in s.execute(select(*cols).where(in_window).group_by(col).order_by(func.sum(LLMCall.cost).desc())):
            item = {"name": row[0], "calls": row[1], "failed": row[2], "cost_usd": _usd(row[3])}
            if latency:
                item.update(p50_s=round((row[4] or 0) / 1000, 1), p95_s=round((row[5] or 0) / 1000, 1))
            out.append(item)
        return out

    calls, failed, total = s.execute(select(func.count(), func.count().filter(LLMCall.ok.is_(False)),
                                            func.coalesce(func.sum(LLMCall.cost), 0)).where(in_window)).one()
    reading = s.scalar(select(func.coalesce(func.sum(LLMCall.cost), 0))
                       .where(in_window, LLMCall.agent.in_(READING_AGENTS)))
    shipments = s.scalar(select(func.count()).select_from(Pack).where(Pack.created_at >= since))
    papers = s.scalar(select(func.count()).select_from(Document).join(File).where(File.received_at >= since))
    total, reading = Decimal(total), Decimal(reading)
    return {"total_usd": _usd(total), "calls": calls, "failed": failed,
            "reading_usd": _usd(reading), "investigating_usd": _usd(total - reading),
            # rough shares: spend in the window over what arrived in it (an investigation of an older shipment
            # counts here too); a person reading them sees the same window on both sides
            "per_shipment_usd": _usd(total / shipments) if shipments else None, "shipments": shipments,
            "per_paper_usd": _usd(reading / papers) if papers else None, "papers": papers,
            "by_agent": grouped(LLMCall.agent), "by_model": grouped(LLMCall.model, latency=True)}


def _reading(s: Session, since: datetime) -> dict:
    """Papers of files received in the window: who read them, what was read again, what went to a person."""
    papers = (select(Document).join(File).where(File.received_at >= since)).subquery()
    p = papers.c
    row = s.execute(select(
        func.count(),
        func.count().filter(p.read_by == "code"),
        func.count().filter(p.escalated.is_not(None)),
        func.count().filter(p.read_by == "model (re-read)"),
        func.count().filter(p.confidence < settings.reading_confidence_min),
        func.count().filter(p.needs_review.is_(True)),
    ).select_from(papers)).one()
    files = s.scalar(select(func.count()).select_from(File).where(File.received_at >= since))
    suspicious = s.scalar(select(func.count()).select_from(File)
                          .where(File.received_at >= since, func.jsonb_array_length(File.suspicious_lines) > 0))
    failed = s.scalar(select(func.count()).select_from(BatchItem)
                      .where(BatchItem.status == "failed", BatchItem.finished_at >= since))
    return {"files": files, "files_failed": failed, "papers": row[0], "read_by_code": row[1],
            "re_read": row[2], "re_read_kept": row[3], "low_confidence": row[4], "check_failed": row[5],
            "suspicious_files": suspicious, "confidence_min": settings.reading_confidence_min}
