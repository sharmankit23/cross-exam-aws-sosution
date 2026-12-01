"""A person's decision on a pack. The rules are plain code, kept out of the web layer so the
API, the screen and the agents all meet the same rules.

  decide(pack, "approve" | "reject", by, note)

Rules:
  1. A pack is decided once. A decided pack is frozen; a second decision is refused.
  2. A pack that is waiting (no invoice or no goods receipt yet) cannot be approved: nothing
     is payable until the goods are in.
  3. Approving a pack that has issues needs a note: the reason a person accepts it.
     A clean pack (route auto_approve) may be approved without one.
  4. Rejecting always needs a note: the supplier will ask why.
  5. The decision records the amount approved (the pack's payable now, 0 for a rejection),
     the route and codes at that moment, who decided and when. It is never changed later.

  6. the person must be a known user, and their role must allow it
     (app/rules/authority.py: an AP executive approves up to ₹5,00,000, a finance manager any amount).
  7. deciding a pack directly ends any agent proposal still waiting on it (superseded).
  8. every decision is in the audit log, in the same transaction; every REFUSED attempt too,
     in its own transaction (app/services/audit.py), with who tried and why it was refused.
  9. `system` decides only when the code calls decide(..., automatic=True) for a clean shipment
     within AUTO_APPROVE_LIMIT (app/rules/authority.py); a request saying `X-User: system` is refused.
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy.orm import Session

from app.db.models import Decision, Pack, Resolution, User
from app.rules.authority import may_decide
from app.services import audit


class DecisionError(Exception):
    """Refused. `conflict` is True when the pack's state forbids it (vs. a missing note);
    `forbidden` when the person may not make this decision."""

    def __init__(self, message: str, conflict: bool, forbidden: bool = False):
        super().__init__(message)
        self.conflict = conflict
        self.forbidden = forbidden
        self.audited = False  # True once the refusal is in the audit log (not recorded twice)


def decide(s: Session, pack: Pack, decision: str, by: str, note: str = "", superseding: bool = True,
           automatic: bool = False) -> Decision:
    """superseding=False: the decision comes from approving the agent's own proposal, which
    must not end that proposal. automatic=True: the automatic approval of a clean shipment."""
    # Lock this pack's row until the commit: two people deciding at the same moment are
    # served one after the other, and the second one sees the first one's decision (rule 1).
    pack = s.get(Pack, pack.id, with_for_update=True, populate_existing=True)
    about = {"payable": pack.payable, "route": pack.route, "codes": list(pack.codes), "status": pack.status}
    try:
        return _decide(s, pack, decision, by, (note or "").strip(), superseding, automatic)
    except DecisionError as e:
        s.rollback()  # release the lock: nothing was written
        audit.refused(actor=by, action=f"pack.{decision}", object_type="pack", object_id=pack.id, pack_id=pack.id,
                      reason=str(e), details={**about, "note": note})
        e.audited = True
        raise


def _decide(s: Session, pack: Pack, decision: str, by: str, note: str, superseding: bool,
            automatic: bool = False) -> Decision:
    if decision not in ("approve", "reject"):
        raise DecisionError(f"decision must be 'approve' or 'reject', not {decision!r}", conflict=False)
    if not by.strip():
        raise DecisionError("who is deciding? (X-User header)", conflict=False)
    if pack.status != "open":
        raise DecisionError(f"pack {pack.id} was already {pack.status}: a decided pack is never changed", conflict=True)
    if decision == "approve" and pack.route == "wait":
        raise DecisionError(f"pack {pack.id} is waiting ({', '.join(pack.codes)}): nothing is payable yet", conflict=True)
    if decision == "approve" and pack.route != "auto_approve" and not note:
        raise DecisionError(f"pack {pack.id} has issues ({', '.join(pack.codes)}): say why you approve it", conflict=False)
    if decision == "reject" and not note:
        raise DecisionError("say why you reject it: the supplier will ask", conflict=False)
    user = s.get(User, by.strip())
    allowed, why = may_decide(user.role if user else None, decision, pack.payable, pack.route, automatic)
    if not allowed:
        raise DecisionError(why, conflict=False, forbidden=True)

    row = Decision(pack=pack, decision=decision, amount=pack.payable if decision == "approve" else Decimal("0.00"),
                   route_at_decision=pack.route, codes_at_decision=list(pack.codes), decided_by=by.strip(), note=note)
    pack.status = "approved" if decision == "approve" else "rejected"
    s.add(row)
    audit.record(s, actor=by, action=f"pack.{decision}", object_type="pack", object_id=pack.id, pack_id=pack.id,
                 reason=note, details={"amount": row.amount, "route": pack.route, "codes": list(pack.codes),
                                       "via": "automatic" if automatic else "direct" if superseding else "agent proposal"})
    if superseding:
        for r in s.query(Resolution).filter(Resolution.pack_id == pack.id,
                                            Resolution.status.in_(("queued", "waiting"))):
            r.status, r.pending = "superseded", []
    s.commit()
    return row
