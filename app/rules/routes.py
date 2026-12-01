"""Routes and the one rule agents live under: an agent can make a route stricter, never looser.

  auto_approve  <  investigate  <  wait  <  human_review        (strictness, low to high)

The match engine (plain code) sets a pack's route. An investigation may propose another;
code takes the stricter of the two. And an investigation always ends with a person or a wait:
  * it never ends at auto_approve (an agent cannot approve money), and
  * it never ends at investigate again (that would loop): both become human_review, and
  * it ends at wait only when the exception analyst was sure enough of its finding: a pack put
    aside on a guess could sit unseen, so below the minimum a person decides instead.
"""

from __future__ import annotations

STRICTNESS = {"auto_approve": 0, "investigate": 1, "wait": 2, "human_review": 3}
AFTER_INVESTIGATION = ("human_review", "wait")  # the only routes an investigation can end at


def stricter(a: str, b: str) -> str:
    """The stricter of two routes."""
    return a if STRICTNESS[a] >= STRICTNESS[b] else b


def after_investigation(match_route: str, proposed: str, confidence: float | None = None,
                        minimum: float = 0.0) -> tuple[str, str]:
    """(the route the pack takes, why), given the match engine's route, the agent's proposal and how sure
    the exception analyst was of its finding (None: it was not asked; nothing to gate)."""
    if proposed not in STRICTNESS:
        return stricter(match_route, "human_review"), f"unknown route {proposed!r} proposed: a person decides"
    if proposed not in AFTER_INVESTIGATION:
        return stricter(match_route, "human_review"), f"an investigation cannot end at {proposed}: a person decides"
    if proposed == "wait" and confidence is not None and confidence < minimum:
        return stricter(match_route, "human_review"), (f"the agent proposed wait, but the exception analyst was only "
                                                       f"{confidence:.2f} sure (minimum {minimum:.2f}): a person decides")
    route = stricter(match_route, proposed)
    if route != proposed:
        return route, f"the agent proposed {proposed}; the match engine's {match_route} is stricter and stays"
    return route, f"the agent proposed {proposed}"
