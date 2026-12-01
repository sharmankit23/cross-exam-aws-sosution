"""Who may approve how much. Plain code, like every money rule.

  role             may approve a payment of            may reject
  ap_executive     up to ₹5,00,000.00                  yes
  finance_manager  any amount                          yes

The amount is what the pack says is payable (the match engine's number), never an amount typed by a
person or proposed by an agent. A user who is not in the `users` table may decide nothing.

`system`, the automatic approval of clean shipments (app/services/auto_approve.py):
  system           approve only, only a CLEAN shipment (route auto_approve: every check passed),
                   only up to AUTO_APPROVE_LIMIT (default ₹5,00,000.00; 0 = off), and only when the
                   code calls it (automatic=True): a request that merely says `X-User: system` is refused
"""

from __future__ import annotations

from decimal import Decimal

from app.config import settings

LIMITS: dict[str, Decimal | None] = {
    "ap_executive": Decimal("500000.00"),
    "finance_manager": None,  # no limit
}


SYSTEM = "system"  # the role (and user name) of automatic approval
EXPORTERS = {"finance_manager"}  # who may send approved payments to the ERP


def may_export(role: str | None) -> tuple[bool, str]:
    if role in EXPORTERS:
        return True, ""
    return False, "only a finance manager may export payments to the ERP" if role else "unknown user"


def inr(amount: Decimal) -> str:
    """₹ in Indian grouping: 678300 -> ₹6,78,300.00 (lakhs and crores, as the screen shows money)."""
    rupees, paise = f"{amount:.2f}".split(".")
    sign, rupees = ("-", rupees[1:]) if rupees.startswith("-") else ("", rupees)
    head, tail = rupees[:-3], rupees[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return f"{sign}₹{','.join([*groups, tail]) if groups else tail}.{paise}"


def may_decide(role: str | None, decision: str, amount: Decimal, route: str = "",
               automatic: bool = False) -> tuple[bool, str]:
    """(allowed?, why not). `role` None: the user is unknown. `route`: the pack's route now.
    `automatic`: called by the code's automatic approval, not on behalf of a request."""
    if role is None:
        return False, "unknown user: only people in the users table may decide"
    if role == SYSTEM or automatic:
        return _may_system_decide(role, decision, amount, route, automatic)
    if role not in LIMITS:
        return False, f"role {role!r} may not decide payments"
    if decision == "reject":
        return True, ""
    limit = LIMITS[role]
    if limit is not None and amount > limit:
        return False, (f"{role.replace('_', ' ')} may approve up to {inr(limit)}; this pays {inr(amount)}: "
                       f"a finance manager must approve it")
    return True, ""


def _may_system_decide(role: str | None, decision: str, amount: Decimal, route: str, automatic: bool) -> tuple[bool, str]:
    """The automatic approval's narrow authority. Every condition must hold."""
    limit = Decimal(str(settings.auto_approve_limit))
    if role != SYSTEM or not automatic:
        return False, "only the code's automatic approval decides as system; no request may"
    if decision != "approve":
        return False, "automatic approval never rejects: a person does"
    if route != "auto_approve":
        return False, f"only a clean shipment (every check passed) is approved automatically; this one is {route}"
    if limit <= 0:
        return False, "automatic approval is off (AUTO_APPROVE_LIMIT=0)"
    if amount <= 0:
        return False, "nothing to pay"
    if amount > limit:
        return False, f"above the automatic limit of {inr(limit)} ({inr(amount)}): a person approves it"
    return True, ""
