"""Whether a marking decision may stand without a person looking at it.

The operator's rule is strict and deliberately narrow:

    a decision is accepted automatically only when the marking model's
    confidence **for that decision** is strictly greater than 0.90, and every
    integrity and evidence check that decision needs both ran and passed.

Three consequences follow, and each one is a design decision rather than an
accident of the code:

* **0.90 is a review item.**  The comparison is ``> 0.90``, not ``>= 0.90``, and
  it is made on the stored score rather than on a rounded display value.  A score
  of exactly 0.90, a score below it, a missing score and a score outside
  ``[0, 1]`` all send the question to a person.
* **A decision, not a paper.**  The score belongs to one question's marking
  reply.  Nothing here averages a paper: a paper is never accepted as a whole,
  so one uncertain answer cannot ride on a confident neighbour and one confident
  answer cannot be dragged into review by a neighbour either — each row is
  classified on its own.
* **A confidence score never overrides a check.**  A concern recorded by the
  engine — an evidence contradiction, an unreadable page, a check that could not
  be bought, a technical failure — keeps the decision in front of a person no
  matter how sure the model was.  High confidence is a statement about the model,
  not about the script.

The three outcomes are kept apart on purpose, because they call for different
work:

``ACCEPTED``
    Every required check ran and passed.  The award stands without a person.
``HUMAN_REVIEW``
    Something about the student's work needs judgement: a contradiction, an
    ambiguity, a page that could not be read.
``TECHNICAL_FAILURE``
    The engine could not complete a check it owes: an unusable reply, a checker
    that could not run, an evidence comparison that was never bought.  This is a
    pipeline problem to repair, not a marking decision to confirm, and reporting
    it as ordinary uncertainty hides the repair.

This module decides nothing about marks.  It reads a confidence and the concerns
a row already carries and says which of the three the row is.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

#: The operator's acceptance threshold.  The comparison is strictly greater
#: than this value; 0.90 itself is a review item.
AUTO_ACCEPT_THRESHOLD = 0.90

ACCEPTED = "ACCEPTED"
HUMAN_REVIEW = "HUMAN_REVIEW"
TECHNICAL_FAILURE = "TECHNICAL_FAILURE"
CLASSIFICATIONS = (ACCEPTED, HUMAN_REVIEW, TECHNICAL_FAILURE)

#: A stored row with no decision at all: the question was never marked, so there
#: is nothing to accept, review or repair.  It is deliberately **not** one of the
#: three acceptance outcomes — reporting it as review would claim a decision
#: exists and report it as a zero would invent one — but a reader of a paper needs
#: it to account for every question.
NOT_PROCESSED = "NOT_PROCESSED"
ROW_CLASSIFICATIONS = (*CLASSIFICATIONS, NOT_PROCESSED)

#: Concerns that describe the student's work, or the mark awarded for it.  They
#: are a reason for a person and can never be cleared by a confidence score.
HARD_STOP_CODES = frozenset(
    {
        "ANSWER_MAY_BE_MISSED",
        "ANSWER_NOT_AWARDED",
        "ANSWER_NOT_IN_EVIDENCE",
        "AMBIGUOUS_CRITERION_CODE",
        "AWARD_EXCEEDS_COMPONENT_CAPACITY",
        "COMPONENT_TOTAL_MISMATCH",
        "DOUBLE_CHECK_DISAGREEMENT",
        "DUPLICATE_QUESTION",
        "EVIDENCE_NOT_FOUND",
        "EVIDENCE_UNSUPPORTED",
        "EVIDENCE_WRONG_QUESTION",
        "FIXED_TOTAL_UNVERIFIED",
        "METHOD_EVIDENCE_IS_ANSWER",
        "OVER_MAX_AWARD",
        "PAGE_COVERAGE",
        "PAGE_LIMIT_TRUNCATED",
        "QUESTION_ABSENT",
        "QUESTION_MISMATCH",
        "QUESTION_ID_MISMATCH",
        # The examination stage's own definite findings.  A policy breach or a
        # mathematical contradiction is a statement about the award, so it must
        # be classed as a hard stop rather than relying on its message to hold
        # the decision in review.
        "MARKING_POLICY_VIOLATION",
        "SCHEME_MATHEMATICAL_DISCREPANCY",
        "SCHEME_RECONCILIATION_BLOCKED",
        "SCHEME_ANSWER_DIFFERENT",
        "SCHEME_ANSWER_WITHHELD",
        "TRANSCRIPTION_CONFLICT",
        "TRANSCRIPTION_DIFFERS",
        "TRANSCRIPTION_DISAGREEMENT",
    }
)

#: Concerns that describe something the engine could not do.  They keep the
#: decision in review exactly as a hard stop does, but they are reported
#: separately: they are repaired, not confirmed.
TECHNICAL_CODES = frozenset(
    {
        "EVIDENCE_NOT_CHECKED",
        "EVIDENCE_UNVERIFIED",
        "INDEPENDENT_CHECK_UNAVAILABLE",
        "MODEL_RESPONSE_INVALID",
        "RECOVERY_EXHAUSTED",
        "TRANSCRIPTION_PAGE_UNVERIFIED",
        "TRANSCRIPTION_UNAVAILABLE",
        "TRANSCRIPTION_UNVERIFIED",
        "QUESTION_UNVERIFIED",
    }
)


def qualifies(confidence: float | None, *, floor: float = AUTO_ACCEPT_THRESHOLD) -> bool:
    """Whether a stored confidence clears the acceptance threshold.

    ``None``, a non-numeric value, ``NaN``, a value outside ``[0, 1]`` and the
    exact threshold all fail.  A caller may raise the floor (an operator who
    wants 0.95) but can never lower it below the acceptance threshold.
    """

    threshold = max(float(floor), AUTO_ACCEPT_THRESHOLD)
    value = numeric(confidence)
    if value is None:
        return False
    # NaN is not greater than anything, and an out-of-range score is not a
    # probability; both are treated as an absent score rather than a high one.
    if value != value or value < 0.0 or value > 1.0:
        return False
    return value > threshold


def numeric(confidence: Any) -> float | None:
    """The stored score as a number, or ``None`` when it is not one.

    A historical or hand-edited row may carry text in this column.  Reading it
    must not raise: an unreadable score is an absent score and a review item, and
    every reader of the decision describes the same absent score.
    """

    if confidence is None:
        return None
    try:
        return float(confidence)
    except (TypeError, ValueError):
        return None


def _concern_code(concern: Mapping[str, Any]) -> str:
    """The code a concern carries, including the ones wrapped as ``REVIEW``.

    Integrity, scheme and mathematical reasons are stored as one generic
    ``REVIEW`` concern whose message begins ``CODE: text``.  Reading the prefix
    keeps those reasons classifiable without rewriting historical rows.
    """

    raw = str(concern.get("code") or "").strip().upper()
    if raw and raw != "REVIEW":
        return raw
    message = str(concern.get("message") or "")
    head, separator, _ = message.partition(":")
    candidate = head.strip()
    if (
        separator
        and candidate
        and len(candidate) <= 40
        and candidate.replace("_", "").isalnum()
        and candidate == candidate.upper()
    ):
        return candidate
    return raw or "REVIEW"


@dataclass(frozen=True, slots=True)
class Decision:
    """One marking decision's acceptance outcome, with its reasons."""

    classification: str
    confidence: float | None
    threshold: float
    hard_stops: tuple[str, ...] = ()
    technical: tuple[str, ...] = ()
    other: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()

    @property
    def accepted(self) -> bool:
        return self.classification == ACCEPTED

    def describe(self) -> dict[str, Any]:
        return {
            "classification": self.classification,
            "confidence": self.confidence,
            "threshold": self.threshold,
            "hard_stops": list(self.hard_stops),
            "technical": list(self.technical),
            "other": list(self.other),
            "reasons": list(self.reasons)[:10],
        }


def evaluate(
    confidence: float | None,
    concerns: Iterable[Mapping[str, Any]] | None = None,
    *,
    floor: float = AUTO_ACCEPT_THRESHOLD,
) -> Decision:
    """Classify one decision from its confidence and the concerns on its row.

    The order is deliberate.  A technical gap is reported as one even when the
    mark is also contested, because the gap is what has to be repaired; but the
    decision stays in review either way, so the ordering never lets a mark
    through.
    """

    threshold = max(float(floor), AUTO_ACCEPT_THRESHOLD)
    items = [item for item in (concerns or []) if isinstance(item, Mapping)]
    codes = [_concern_code(item) for item in items]

    hard_stops = [code for code in codes if code in HARD_STOP_CODES]
    technical = [code for code in codes if code in TECHNICAL_CODES]
    other = [
        code for code in codes if code not in HARD_STOP_CODES and code not in TECHNICAL_CODES
    ]

    messages = [
        str(item.get("message") or "").strip()
        for item in items
        if str(item.get("message") or "").strip()
    ]

    reasons: list[str] = []
    if not qualifies(confidence, floor=threshold):
        reasons.append(_confidence_reason(confidence, threshold))
    reasons.extend(messages)

    # Any recorded reason keeps the decision in front of a person, whether it is
    # a statement about the work or about a check the engine owes.
    classification = (
        TECHNICAL_FAILURE if technical else HUMAN_REVIEW
    ) if reasons else ACCEPTED

    return Decision(
        classification=classification,
        confidence=numeric(confidence),
        threshold=threshold,
        hard_stops=tuple(dict.fromkeys(hard_stops)),
        technical=tuple(dict.fromkeys(technical)),
        other=tuple(dict.fromkeys(other)),
        reasons=tuple(dict.fromkeys(reasons)),
    )


def _confidence_reason(confidence: float | None, threshold: float) -> str:
    if confidence is None:
        return (
            "No confidence was recorded for this decision, so it cannot be "
            "accepted automatically."
        )
    value = numeric(confidence)
    if value is None:
        return "The recorded confidence is not a number, so a person must decide."
    if value != value or value < 0.0 or value > 1.0:
        return (
            f"The recorded confidence {value!r} is outside 0.0-1.0, so a person "
            "must decide."
        )
    return (
        f"Model confidence {value:.4f} does not exceed the {threshold:.2f} "
        "acceptance threshold, so a person must decide."
    )


def summarise(rows: Iterable[Any], *, floor: float = AUTO_ACCEPT_THRESHOLD) -> dict[str, Any]:
    """The acceptance outcome of every row in a job, as counts and labels.

    Read-only.  It reads the stored confidence and concerns, so it describes the
    rows the database holds rather than what the run intended to store.
    """

    counts = dict.fromkeys(CLASSIFICATIONS, 0)
    reviewed: list[dict[str, Any]] = []
    total = 0
    for row in rows:
        total += 1
        decision = evaluate(
            getattr(row, "confidence", None),
            getattr(row, "scheme_concerns", None) or (),
            floor=floor,
        )
        counts[decision.classification] += 1
        if decision.classification != ACCEPTED and len(reviewed) < 20:
            reviewed.append(
                {
                    "question_id": str(getattr(row, "question_id", "")),
                    "awarded_marks": int(getattr(row, "awarded_marks", 0) or 0),
                    **decision.describe(),
                }
            )
    return {
        "threshold": max(float(floor), AUTO_ACCEPT_THRESHOLD),
        "rule": "confidence > 0.90 and every required check passed",
        "questions": total,
        "accepted": counts[ACCEPTED],
        "human_review": counts[HUMAN_REVIEW],
        "technical_failure": counts[TECHNICAL_FAILURE],
        "reviewed": reviewed,
    }


__all__ = [
    "ACCEPTED",
    "AUTO_ACCEPT_THRESHOLD",
    "CLASSIFICATIONS",
    "HARD_STOP_CODES",
    "HUMAN_REVIEW",
    "NOT_PROCESSED",
    "ROW_CLASSIFICATIONS",
    "TECHNICAL_CODES",
    "TECHNICAL_FAILURE",
    "Decision",
    "evaluate",
    "qualifies",
    "summarise",
]
