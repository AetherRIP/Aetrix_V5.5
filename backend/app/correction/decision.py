"""The acceptance outcome of one stored marking decision.

``acceptance`` knows the policy — the strict confidence threshold and the concerns
that are hard stops or technical gaps — but it deliberately decides nothing about
marks or stored state.  This module joins the two: given a stored question row it
says whether that row's decision was accepted, needs a person, could not be
completed, or was never made.

Keeping the join here (rather than in the results service) means the API, the
student report and the review queue classify a row through one function.  A row
cannot be ``ACCEPTED`` on one surface and ``HUMAN_REVIEW`` on another, because no
surface re-derives the rule.

The stored state is the gate, not the confidence:

* a row the engine decided and did not flag is accepted, even if a concern was
  later resolved by a person (an override keeps its history);
* a row the engine flagged stays in front of a person whatever its confidence
  was, because the flag is the engine's promise that something is unresolved;
* a row with no decision and no reason is ``NOT_PROCESSED`` — not a zero and not
  a review item.
"""

from __future__ import annotations

from typing import Any

from . import acceptance
from .processing import ProcessingState, effective_state, is_scoreable


def classify(
    row: Any, *, floor: float = acceptance.AUTO_ACCEPT_THRESHOLD
) -> dict[str, Any]:
    """Classify one stored question result.

    ``row`` is duck-typed (``status``, ``processing_state``, ``review_required``,
    ``confidence``, ``scheme_concerns``) so it works for the ORM row and for a
    read model without converting between them.
    """

    state = effective_state(
        str(getattr(row, "status", "") or ""),
        getattr(row, "processing_state", None),
        review_required=bool(getattr(row, "review_required", False)),
    )
    concerns = [
        concern
        for concern in (getattr(row, "scheme_concerns", None) or [])
        if isinstance(concern, dict)
    ]
    decision = acceptance.evaluate(
        getattr(row, "confidence", None), concerns, floor=floor
    )
    described = decision.describe()
    if is_scoreable(state) and not getattr(row, "review_required", False):
        # A person may already have decided this row (an override or a review
        # outcome).  Their decision is the accepted one; the concerns that led
        # them there are history, not an outstanding requirement.
        return {**described, "classification": acceptance.ACCEPTED, "reasons": []}
    if (
        state == ProcessingState.UNMARKED.value
        and getattr(row, "confidence", None) is None
        and not concerns
    ):
        return {
            **described,
            "classification": acceptance.NOT_PROCESSED,
            "reasons": [],
        }
    if described["classification"] == acceptance.ACCEPTED:
        return {
            **described,
            "classification": acceptance.HUMAN_REVIEW,
            "reasons": [
                "This question is flagged for review, so a person must decide it."
            ],
        }
    return described


__all__ = ["classify"]
