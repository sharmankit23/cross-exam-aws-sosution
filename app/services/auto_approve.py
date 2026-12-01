"""Clean shipments are approved automatically, up to a limit. Plain code; no agent.

    run(s)   after every regrouping (tasks.group_batch): each OPEN shipment whose route is auto_approve
             (every check passed) and whose payable is within AUTO_APPROVE_LIMIT is approved by `system`

The design docs' flow ("clean? yes -> approved automatically") with three guards:

  * the SAME door as a person: decisions.decide(), so the same rules hold (a decided pack is frozen,
    nothing payable without goods received ...) and the decision is in the audit log, with actor `system`;
  * a narrow authority (app/rules/authority.py): approve only, clean only, within the limit, and only from
    this code (automatic=True), never from a request;
  * a clean shipment ABOVE the limit is left for a person: a large payment gets human eyes even when every
    check passed. It is counted and logged, not refused: nothing was attempted.

AUTO_APPROVE_LIMIT=0 turns it off: every shipment then waits for a person.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import Pack
from app.observability.logging import get_logger
from app.observability.metrics import auto_approve as counter
from app.rules.authority import SYSTEM, inr
from app.services.decisions import DecisionError, decide

log = get_logger(__name__)


def run(s: Session) -> dict:
    """Approve what may be approved now. Returns {"approved": [pack ids], "left_for_person": [...]}."""
    out: dict[str, list[int]] = {"approved": [], "left_for_person": []}
    limit = settings.auto_approve_limit
    if limit <= 0:
        return out
    clean = s.scalars(select(Pack.id).where(Pack.status == "open", Pack.route == "auto_approve").order_by(Pack.id)).all()
    for pack_id in clean:
        pack = s.get(Pack, pack_id)
        if pack.payable <= 0:
            continue  # nothing to pay yet (decide() would refuse it anyway)
        if pack.payable > limit:
            out["left_for_person"].append(pack.id)
            counter.add(1, {"outcome": "left_for_person"})
            log.info("clean shipment left for a person", pack_id=pack.id, po_number=pack.po_number,
                     payable=str(pack.payable), limit=str(limit))
            continue
        try:
            decide(s, pack, "approve", SYSTEM, automatic=True,
                   note=f"Every check passed; within the automatic limit of {inr(limit)}.")
        except DecisionError as e:  # e.g. decided by a person a moment ago: their decision stands
            log.info("automatic approval not made", pack_id=pack.id, reason=str(e))
            continue
        out["approved"].append(pack.id)
        counter.add(1, {"outcome": "approved"})
        log.info("approved automatically", pack_id=pack.id, po_number=pack.po_number, payable=str(pack.payable))
    return out
