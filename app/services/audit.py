"""The audit log. Who did, or tried to do, what, and when (table audit_events).

Two ways to write, because a refusal and a success need opposite things from the transaction:

  record(s, ...)    something HAPPENED. Added to the caller's session, so it commits together with
                    the change it describes, or not at all: there is never a decision without its
                    audit row, nor an audit row for a decision that was rolled back.
  refused(...)      something was STOPPED. The caller rolls its work back, so this row is written in
                    its own transaction and survives that rollback. (The same reason the cost ledger,
                    writes in its own: what was attempted stays recorded.)

Both also write a log line (event "audit"), so the logs and the table tell the same story, and
request_id links a row to every other line of the same request or task.

Actions so far: batch.upload, pack.approve, pack.reject, pack.route (code's route after an
investigation), resolution.answer, export.create, email.queue.
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy.orm import Session

from app.db.models import AuditEvent, User
from app.observability.logging import context, get_logger

log = get_logger(__name__)
SYSTEM = "system"


def _row(s: Session | None, actor: str, action: str, outcome: str, object_type: str, object_id: int | None,
         pack_id: int | None, reason: str, details: dict | None) -> AuditEvent:
    actor = (actor or "").strip() or "(nobody)"
    role = ""
    if actor == SYSTEM:
        role = SYSTEM  # also a user now (automatic approval), with this role
    elif s is not None:
        user = s.get(User, actor)
        role = user.role if user else ""
    ctx = context()
    return AuditEvent(actor=actor, actor_role=role, action=action, outcome=outcome, reason=(reason or "")[:2000],
                      object_type=object_type, object_id=object_id, pack_id=pack_id,
                      details=_plain(details or {}), request_id=str(ctx.get("request_id") or ctx.get("task_id") or ""))


def record(s: Session, *, actor: str, action: str, object_type: str, object_id: int | None = None,
           pack_id: int | None = None, reason: str = "", details: dict | None = None) -> AuditEvent:
    """Something happened. Commits with the caller's transaction."""
    row = _row(s, actor, action, "done", object_type, object_id, pack_id, reason, details)
    s.add(row)
    log.info("audit", action=action, outcome="done", actor=row.actor, role=row.actor_role,
             object_type=object_type, object_id=object_id, pack_id=pack_id)
    return row


def refused(*, actor: str, action: str, object_type: str, object_id: int | None = None,
            pack_id: int | None = None, reason: str, details: dict | None = None) -> None:
    """Something was stopped. Written now, in its own transaction; never raises (the refusal itself
    must still reach the person even if the audit table cannot be written)."""
    from app.db.session import session
    from app.observability.metrics import refused as refused_count

    refused_count.add(1, {"action": action})  # a rising count of refusals is worth an alert
    log.warning("audit", action=action, outcome="refused", actor=actor, object_type=object_type,
                object_id=object_id, pack_id=pack_id, reason=reason)
    try:
        with session() as s:
            s.add(_row(s, actor, action, "refused", object_type, object_id, pack_id, reason, details))
            s.commit()
    except Exception:  # noqa: BLE001
        log.exception("could not write the audit row for a refused attempt", action=action, actor=actor)


def _plain(value):
    """JSON-safe details: money as text (exact), never a float."""
    if isinstance(value, Decimal):
        return f"{value:.2f}"
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value
