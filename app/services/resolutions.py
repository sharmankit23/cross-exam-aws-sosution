"""From a finding to actions a person approves. The plain-code side of the resolver agent.

  request_resolution(pack)      a pack whose investigation is done gets one resolution (per case)
  run_resolution(id)            a Lambda starts the agent, or resumes it from its checkpoint, until it
                                waits for a person (status `waiting`) or finishes (`done`)
  answer(id, user, answers)     a person approves / edits / rejects each waiting action. Approving the
                                proposed fix IS the pack's decision, made here with decisions.decide()
                                (role limits included) BEFORE the agent resumes, in the same transaction
                                as the answer: both are saved, or neither.

The agent never decides: its write tools run only after a person said yes, and the money decision
is already written by then.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import Investigation, Pack, Resolution, User
from app.llm import TRANSIENT_LLM_ERRORS
from app.rules.authority import may_decide
from app.observability.logging import bind, get_logger
from app.services import audit
from app.services.decisions import DecisionError, decide

log = get_logger(__name__)

PAYING = {"pay_adjusted", "pay_as_billed"}
TEMPORARY = (*TRANSIENT_LLM_ERRORS,)


class TemporaryResolutionError(Exception):
    """The agent could not reach the model this time; the task retries later."""


def request_resolution(s: Session, pack: Pack, priority: str = "normal") -> int | None:
    """One resolution per pack as it is now, once its investigation of that same case is done."""
    if pack.status != "open" or not pack.fingerprint:
        return None
    done = s.scalar(select(Investigation).where(Investigation.pack_id == pack.id, Investigation.status == "done",
                                                Investigation.fingerprint == pack.fingerprint))
    if done is None:
        return None
    row = s.execute(insert(Resolution).values(pack_id=pack.id, fingerprint=pack.fingerprint, priority=priority,
                                              thread_id=f"pack-{pack.id}-{pack.fingerprint[:16]}")
                    .on_conflict_do_nothing(index_elements=["pack_id", "fingerprint"]).returning(Resolution.id)).first()
    s.commit()
    return row[0] if row else None


def _claim(s: Session, res_id: int) -> bool:
    """queued / resuming -> running, or take over a run whose lease expired (its Lambda died)."""
    row = s.execute(text("""
        UPDATE resolutions SET status = 'running', claimed_at = now(), attempts = attempts + 1
         WHERE id = :id
           AND (status IN ('queued', 'resuming')
                OR (status = 'running' AND claimed_at < now() - make_interval(secs => :lease)))
        RETURNING id"""), {"id": res_id, "lease": settings.task_time_limit_s}).first()
    s.commit()
    return row is not None


def run_resolution(s: Session, res_id: int, last_try: bool = True) -> Resolution:
    """Start or resume the resolver agent. Safe to run twice (the lease decides who runs it)."""
    from app.agents import resolver

    res = s.get(Resolution, res_id)
    if res is None or res.status in ("waiting", "done", "failed", "superseded"):
        return res
    pack = s.get(Pack, res.pack_id)
    bind(pack_id=res.pack_id, resolution_id=res.id)
    from app.observability.tracing import annotate

    annotate(pack_id=res.pack_id, po_number=pack.po_number if pack else None)
    if res.status == "queued" and (pack is None or pack.status != "open" or pack.fingerprint != res.fingerprint):
        res.status = "superseded"  # decided directly, or changed, before the agent started
        s.commit()
        return res
    before = res.status
    if not _claim(s, res_id):
        s.refresh(res)
        return res
    s.refresh(res)
    try:
        if res.resume:
            out = resolver.resume(res.pack_id, res.id, res.thread_id, res.resume)
        else:
            inv = s.scalar(select(Investigation).where(Investigation.pack_id == res.pack_id,
                                                       Investigation.fingerprint == res.fingerprint))
            out = resolver.start(res.pack_id, res.id, res.thread_id, inv.finding)
    except TEMPORARY as e:
        s.rollback()
        res = s.get(Resolution, res_id)
        res.error = f"{type(e).__name__}: {e}"[:500]
        res.status = (before if before != "running" else ("resuming" if res.resume else "queued")) if not last_try else "failed"
        s.commit()
        if not last_try:
            raise TemporaryResolutionError(res.error) from e
        return res
    except Exception as e:  # noqa: BLE001 - the pack stays with a person
        s.rollback()
        res = s.get(Resolution, res_id)
        res.status, res.error = "failed", f"{type(e).__name__}: {e}"[:500]
        s.commit()
        return res
    res = s.get(Resolution, res_id, populate_existing=True)
    res.resume, res.error = None, ""
    from app.observability.tracing import current_ids

    res.trace_ids = [*res.trace_ids, current_ids().get("trace_id", "")]  # one trace per run
    if out["waiting"]:
        res.status, res.pending = "waiting", out["waiting"]
    else:
        res.status, res.pending, res.summary = "done", [], out["summary"]
    s.commit()
    log.info("resolver stopped", status=res.status, waiting_for=[a["name"] for a in res.pending])
    return res


def answer(s: Session, res_id: int, by: str, answers: list[dict]) -> Resolution:
    """A person's answer to every waiting action, in order. Each answer: {"type": "approve"} |
    {"type": "edit", "args": {...}} | {"type": "reject", "message": "..."}.

    Raises DecisionError (403 / 409 / 422) and changes nothing if any part is refused.
    """
    res = s.get(Resolution, res_id, with_for_update=True, populate_existing=True)
    pack_id = res.pack_id if res else None
    try:
        if res is None or res.status != "waiting":
            raise DecisionError(f"nothing is waiting for a decision here (status {res.status if res else 'none'})",
                                conflict=True)
        if len(answers) != len(res.pending):
            raise DecisionError(f"{len(res.pending)} action(s) wait; {len(answers)} answer(s) given", conflict=False)
        user = s.get(User, (by or "").strip())
        allowed, why = may_decide(user.role if user else None, "reject", 0)  # a known user with a deciding role
        if not allowed:
            raise DecisionError(why, conflict=False, forbidden=True)

        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        decisions, history, pack_decision = [], [], None
        for req, ans in zip(res.pending, answers):
            kind = ans.get("type")
            if kind not in ("approve", "edit", "reject"):
                raise DecisionError(f"{req['name']}: answer approve, edit or reject, not {kind!r}", conflict=False)
            args = {**req["args"], **(ans.get("args") or {})} if kind == "edit" else req["args"]
            message = (ans.get("message") or "").strip()
            if kind == "reject" and not message:
                raise DecisionError(f"{req['name']}: say why you reject it; the agent is told", conflict=False)
            if req["name"] == "propose_fix" and kind != "reject":
                if args.get("action") in PAYING:
                    pack_decision = ("approve", args.get("note", ""))
                elif args.get("action") == "reject_invoice":
                    pack_decision = ("reject", args.get("note", ""))
            decisions.append({"type": "approve"} if kind == "approve" else
                             {"type": "edit", "edited_action": {"name": req["name"], "args": args}} if kind == "edit" else
                             {"type": "reject", "message": message})
            history.append({"action": req["name"], "proposed": req["args"], "args": args, "decision": kind,
                            "message": message, "by": user.name, "at": now})

        res.history = [*res.history, *history]
        res.resume, res.pending, res.status = {"decisions": decisions}, [], "resuming"
        # In this transaction. If the pack decision below is refused, both roll back, and the
        # refusal is recorded by decide() instead.
        audit.record(s, actor=user.name, action="resolution.answer", object_type="resolution", object_id=res.id,
                     pack_id=res.pack_id, reason="; ".join(h["message"] for h in history if h["message"]),
                     details={"answers": [{k: h[k] for k in ("action", "decision", "args")} for h in history]})
        if pack_decision:  # the pack's decision and this answer are committed together, or not at all
            decide(s, s.get(Pack, res.pack_id), pack_decision[0], user.name, pack_decision[1], superseding=False)
        else:
            s.commit()
    except DecisionError as e:
        s.rollback()
        if not e.audited:
            audit.refused(actor=by, action="resolution.answer", object_type="resolution", object_id=res_id,
                          pack_id=pack_id, reason=str(e), details={"answers": answers})
            e.audited = True
        raise
    return res


def find_stale(s: Session) -> list[tuple[int, str]]:
    """For the sweeper: resolutions queued/resuming too long, or running long past their lease."""
    after, redelivery = settings.sweep_after_s, settings.queue_visibility_timeout_s + settings.sweep_after_s
    return [tuple(r) for r in s.execute(text("""
        SELECT id, priority FROM resolutions
         WHERE (status IN ('queued', 'resuming') AND updated_at < now() - make_interval(secs => :after))
            OR (status = 'running' AND claimed_at < now() - make_interval(secs => :redelivery))
         ORDER BY id"""), {"after": after, "redelivery": redelivery}).all()]
