"""The operator's acceptance rule: confidence > 0.90 and every check passed.

The boundary is the whole point of this file.  ``0.90`` is a review item, so the
comparison has to be strict and it has to be made on the stored score rather than
on anything rounded for display.  The cases below are the ones the policy names
explicitly, plus the shapes that have actually reached a teacher.
"""

from __future__ import annotations

import pytest
from app.correction import acceptance
from app.correction.processing import ProcessingState, state_for_mark


def _concern(code: str, message: str = "a reason") -> dict[str, str]:
    return {"code": code, "message": message}


def _review() -> dict[str, str]:
    return {
        "code": "REVIEW",
        "message": "The final answer is not mathematically equivalent to the expected answer.",
    }


# -- the threshold itself -------------------------------------------------


@pytest.mark.parametrize(
    "confidence", [0.99, 0.95, 0.910001, 0.900001, 1.0]
)
def test_a_confident_decision_with_no_concerns_is_accepted(confidence: float) -> None:
    decision = acceptance.evaluate(confidence, [])

    assert decision.classification == acceptance.ACCEPTED
    assert decision.accepted is True
    assert decision.reasons == ()
    assert decision.threshold == 0.90


@pytest.mark.parametrize("confidence", [0.90, 0.8999, 0.85, 0.6, 0.0])
def test_the_threshold_and_everything_below_it_needs_a_person(confidence: float) -> None:
    decision = acceptance.evaluate(confidence, [])

    assert decision.classification == acceptance.HUMAN_REVIEW
    assert decision.accepted is False
    assert "does not exceed" in decision.reasons[0]


def test_exactly_ninety_hundredths_is_not_accepted() -> None:
    """The rule is strictly greater than, not greater than or equal to."""

    assert acceptance.qualifies(0.9000001) is True
    assert acceptance.qualifies(0.90) is False


@pytest.mark.parametrize("confidence", [None, 1.5, -0.1, float("nan")])
def test_a_missing_or_invalid_confidence_is_never_high(confidence: float | None) -> None:
    decision = acceptance.evaluate(confidence, [])

    assert decision.accepted is False
    assert decision.classification == acceptance.HUMAN_REVIEW


def test_an_operator_may_raise_the_floor_but_not_lower_it() -> None:
    assert acceptance.qualifies(0.94, floor=0.95) is False
    assert acceptance.qualifies(0.96, floor=0.95) is True
    # A configured 0.60 is the legacy marking floor, not an acceptance rule.
    assert acceptance.qualifies(0.60, floor=0.6) is False
    assert acceptance.qualifies(0.91, floor=0.6) is True


# -- hard stops override confidence --------------------------------------


def test_a_confident_decision_with_an_evidence_contradiction_is_reviewed() -> None:
    decision = acceptance.evaluate(
        0.99, [_concern("EVIDENCE_WRONG_QUESTION"), _concern("TRANSCRIPTION_DIFFERS")]
    )

    assert decision.classification == acceptance.HUMAN_REVIEW
    assert set(decision.hard_stops) == {"EVIDENCE_WRONG_QUESTION", "TRANSCRIPTION_DIFFERS"}


def test_an_integrity_failure_is_a_hard_stop() -> None:
    decision = acceptance.evaluate(0.99, [_concern("COMPONENT_TOTAL_MISMATCH")])

    assert decision.classification == acceptance.HUMAN_REVIEW
    assert decision.hard_stops == ("COMPONENT_TOTAL_MISMATCH",)


def test_a_wrapped_review_reason_is_classified_by_its_code_prefix() -> None:
    """Integrity reasons are stored as one ``REVIEW`` concern: ``CODE: text``."""

    decision = acceptance.evaluate(
        0.99, [_concern("REVIEW", "COMPONENT_TOTAL_MISMATCH: The components total 3, not 2.")]
    )

    assert decision.classification == acceptance.HUMAN_REVIEW
    assert decision.hard_stops == ("COMPONENT_TOTAL_MISMATCH",)


def test_a_wrapped_mathematical_disagreement_is_a_hard_stop() -> None:
    decision = acceptance.evaluate(0.99, [_review()])

    assert decision.classification == acceptance.HUMAN_REVIEW
    assert decision.reasons == (
        "The final answer is not mathematically equivalent to the expected answer.",
    )


# -- technical failures are reported as such ------------------------------


def test_a_check_that_was_never_bought_is_a_technical_failure() -> None:
    decision = acceptance.evaluate(0.99, [_concern("EVIDENCE_NOT_CHECKED")])

    assert decision.classification == acceptance.TECHNICAL_FAILURE
    assert decision.technical == ("EVIDENCE_NOT_CHECKED",)
    assert decision.accepted is False


def test_an_unusable_reply_is_a_technical_failure_not_a_marking_decision() -> None:
    decision = acceptance.evaluate(None, [_concern("MODEL_RESPONSE_INVALID")])

    assert decision.classification == acceptance.TECHNICAL_FAILURE
    assert decision.accepted is False


# -- per-decision routing -------------------------------------------------


def test_one_uncertain_question_does_not_change_another() -> None:
    """The policy is per decision: rows are never averaged into a paper score."""

    rows = [
        _Row("1", 0.98),
        _Row("2", 0.84),
        _Row("3", 0.95, [_concern("EVIDENCE_WRONG_QUESTION")]),
        _Row("4", 0.91),
    ]

    summary = acceptance.summarise(rows)

    assert summary["questions"] == 4
    assert summary["accepted"] == 2
    assert summary["human_review"] == 2
    assert summary["threshold"] == 0.90
    reviewed = {item["question_id"] for item in summary["reviewed"]}
    assert reviewed == {"2", "3"}


def test_summarise_counts_a_technical_gap_separately() -> None:
    summary = acceptance.summarise(
        [_Row("1", 0.97, [_concern("TRANSCRIPTION_UNAVAILABLE")]), _Row("2", 0.97)]
    )

    assert summary["accepted"] == 1
    assert summary["technical_failure"] == 1
    assert summary["human_review"] == 0


class _Row:
    """The stored shape the summary reads: confidence and its concerns."""

    def __init__(self, question_id: str, confidence: float | None, concerns=None) -> None:
        self.question_id = question_id
        self.confidence = confidence
        self.scheme_concerns = concerns or ()
        self.awarded_marks = 2


# -- the same rule on the stored state ------------------------------------


@pytest.mark.parametrize("confidence", [0.99, 0.910001, 0.900001])
def test_state_for_mark_accepts_only_above_the_threshold(confidence: float) -> None:
    assert (
        state_for_mark(
            awarded=2,
            review_required=False,
            integrity_failed=False,
            confidence=confidence,
            min_confidence=0.6,
        )
        is ProcessingState.MARKED
    )


@pytest.mark.parametrize("confidence", [0.90, 0.8999, None])
def test_state_for_mark_reviews_at_or_below_the_threshold(
    confidence: float | None,
) -> None:
    assert (
        state_for_mark(
            awarded=2,
            review_required=False,
            integrity_failed=False,
            confidence=confidence,
            min_confidence=0.6,
        )
        is ProcessingState.NEEDS_REVIEW
    )


def test_a_concern_wins_over_a_confident_award() -> None:
    assert (
        state_for_mark(
            awarded=2,
            review_required=True,
            integrity_failed=False,
            confidence=0.99,
            min_confidence=0.6,
        )
        is ProcessingState.NEEDS_REVIEW
    )


# -- the examination stage's definite findings are hard stops ----------------


@pytest.mark.parametrize(
    "code",
    [
        "MARKING_POLICY_VIOLATION",
        "SCHEME_MATHEMATICAL_DISCREPANCY",
        "SCHEME_RECONCILIATION_BLOCKED",
    ],
)
def test_an_examination_finding_is_a_hard_stop_at_high_confidence(code: str) -> None:
    decision = acceptance.evaluate(0.99, [_concern(code)])

    assert decision.classification == acceptance.HUMAN_REVIEW
    assert decision.accepted is False
    assert decision.hard_stops == (code,)
