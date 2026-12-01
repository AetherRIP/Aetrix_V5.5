"""One stored decision's acceptance outcome, and nothing else's.

Two rules are pinned here.

*Write time.*  ``processing.state_for_mark`` decides whether a reply may become a
decision at all: a confidence that does not strictly exceed 0.90, or any flag,
stores ``NEEDS_REVIEW`` instead of an award.  So a stored ``MARKED`` row is a
decision that already cleared the threshold, and a below-threshold row is stored
as the review item it is.

*Read time.*  ``decision.classify`` says what the stored row means to a reader —
the results API, the student report and the review queue all call it — and it
never invents a fourth answer for the same row.  A row a person has decided stays
decided on every surface.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from app.correction import acceptance
from app.correction.decision import classify
from app.correction.processing import (
    ProcessingState,
    state_for_mark,
)


def _row(
    *,
    status: str = "AWARDED",
    state: str | None = "MARKED",
    review_required: bool = False,
    confidence: float | None = 0.98,
    concerns: list[dict] | None = None,
    awarded: int = 2,
) -> SimpleNamespace:
    return SimpleNamespace(
        question_id="1",
        status=status,
        processing_state=state,
        review_required=review_required,
        confidence=confidence,
        scheme_concerns=concerns or [],
        awarded_marks=awarded,
        max_marks=2,
    )


def _flagged(
    *,
    confidence: object = 0.98,
    concerns: list[dict] | None = None,
    awarded: int = 2,
) -> SimpleNamespace:
    return _row(
        status="REVIEW_REQUIRED",
        state="NEEDS_REVIEW",
        review_required=True,
        confidence=confidence,
        concerns=concerns,
        awarded=awarded,
    )


def _concern(code: str, message: str | None = None) -> dict:
    return {"code": code, "message": message or f"{code}: recorded by the engine."}


# -- write time: which replies are allowed to become decisions -----------------


def test_a_reply_above_the_threshold_with_no_flag_becomes_a_decision() -> None:
    assert state_for_mark(
        awarded=2,
        review_required=False,
        integrity_failed=False,
        confidence=0.9001,
        min_confidence=0.90,
    ) is ProcessingState.MARKED


@pytest.mark.parametrize("confidence", [0.90, 0.89, 0.0, None])
def test_the_threshold_itself_and_below_are_stored_for_a_person(confidence) -> None:
    assert state_for_mark(
        awarded=2,
        review_required=False,
        integrity_failed=False,
        confidence=confidence,
        min_confidence=0.90,
    ) is ProcessingState.NEEDS_REVIEW


def test_a_flag_keeps_a_confident_reply_in_review() -> None:
    assert state_for_mark(
        awarded=2,
        review_required=True,
        integrity_failed=False,
        confidence=0.99,
        min_confidence=0.90,
    ) is ProcessingState.NEEDS_REVIEW
    assert state_for_mark(
        awarded=2,
        review_required=False,
        integrity_failed=True,
        confidence=0.99,
        min_confidence=0.90,
    ) is ProcessingState.NEEDS_REVIEW


def test_an_accepted_zero_is_a_confirmed_zero_not_an_absent_mark() -> None:
    assert state_for_mark(
        awarded=0,
        review_required=False,
        integrity_failed=False,
        confidence=0.98,
        min_confidence=0.90,
    ) is ProcessingState.CONFIRMED_ZERO


def test_raising_the_floor_raises_the_bar_and_a_caller_cannot_lower_it() -> None:
    assert not acceptance.qualifies(0.96, floor=0.97)
    assert acceptance.qualifies(0.96, floor=0.95)
    # The operator's rule is the floor: 0.85 > 0.5 is still not acceptable.
    assert not acceptance.qualifies(0.85, floor=0.5)
    assert not acceptance.qualifies(0.90)


# -- read time: what the stored row means -------------------------------------


def test_a_decided_question_is_accepted() -> None:
    decision = classify(_row(confidence=0.98))

    assert decision["classification"] == acceptance.ACCEPTED
    assert decision["reasons"] == []
    assert decision["threshold"] == acceptance.AUTO_ACCEPT_THRESHOLD


def test_a_confirmed_zero_is_an_assessed_decision() -> None:
    decision = classify(
        _row(status="ZERO", state="CONFIRMED_ZERO", confidence=0.98, awarded=0)
    )

    assert decision["classification"] == acceptance.ACCEPTED
    assert decision["reasons"] == []


@pytest.mark.parametrize("confidence", [0.90, 0.89, 0.0, None, "high", float("nan"), 1.4])
def test_a_question_stored_for_review_stays_with_a_person(confidence) -> None:
    decision = classify(_flagged(confidence=confidence))

    assert decision["classification"] == acceptance.HUMAN_REVIEW
    assert decision["reasons"], "a withheld decision must state why"


@pytest.mark.parametrize(
    "code",
    [
        "EVIDENCE_NOT_FOUND",  # missing evidence
        "EVIDENCE_UNSUPPORTED",  # contradictory evidence
        "EVIDENCE_WRONG_QUESTION",  # wrong-question mapping
        "QUESTION_MISMATCH",
        "OVER_MAX_AWARD",
        "AWARD_EXCEEDS_COMPONENT_CAPACITY",
        "COMPONENT_TOTAL_MISMATCH",
        "DOUBLE_CHECK_DISAGREEMENT",
        "PAGE_COVERAGE",
        "ANSWER_NOT_IN_EVIDENCE",
    ],
)
def test_a_hard_stop_keeps_the_decision_in_review_whatever_the_confidence(code: str) -> None:
    decision = classify(_flagged(confidence=0.99, concerns=[_concern(code)]))

    assert decision["classification"] == acceptance.HUMAN_REVIEW
    assert code in decision["hard_stops"]
    assert decision["reasons"]


def test_a_hard_stop_wrapped_as_a_review_concern_is_still_read() -> None:
    # Integrity, scheme and mathematical reasons are stored as one generic
    # REVIEW concern whose message begins with the code; reading the prefix
    # keeps historical rows classifiable without rewriting them.
    decision = classify(
        _flagged(concerns=[{"code": "REVIEW", "message": "QUESTION_MISMATCH: another answer."}])
    )

    assert decision["classification"] == acceptance.HUMAN_REVIEW
    assert "QUESTION_MISMATCH" in decision["hard_stops"]


@pytest.mark.parametrize(
    "code",
    ["MODEL_RESPONSE_INVALID", "INDEPENDENT_CHECK_UNAVAILABLE", "QUESTION_UNVERIFIED"],
)
def test_a_technical_gap_is_reported_as_technical_not_as_human_review(code: str) -> None:
    decision = classify(_flagged(confidence=None, concerns=[_concern(code)]))

    assert decision["classification"] == acceptance.TECHNICAL_FAILURE
    assert code in decision["technical"]
    assert acceptance.TECHNICAL_FAILURE != acceptance.HUMAN_REVIEW


def test_a_flag_without_a_recorded_reason_keeps_the_decision_in_review() -> None:
    decision = classify(_flagged(confidence=0.99))

    assert decision["classification"] == acceptance.HUMAN_REVIEW
    assert decision["reasons"] == [
        "This question is flagged for review, so a person must decide it."
    ]


def test_a_question_that_was_never_marked_is_not_a_zero_and_not_a_review_item() -> None:
    decision = classify(
        _row(status="UNMARKED", state="UNMARKED", review_required=False, confidence=None)
    )

    assert decision["classification"] == acceptance.NOT_PROCESSED
    assert decision["classification"] not in acceptance.CLASSIFICATIONS
    assert decision["reasons"] == []


def test_a_decision_a_person_made_stays_decided_and_keeps_its_history() -> None:
    # An override keeps the concern that brought the question to a person, and
    # keeps the model's original confidence; the person's decision is the
    # accepted one, so a reader must not re-open it on the score.
    decision = classify(
        _row(
            state="MARKED",
            status="AWARDED",
            review_required=False,
            confidence=0.60,
            concerns=[_concern("EVIDENCE_UNSUPPORTED")],
        )
    )

    assert decision["classification"] == acceptance.ACCEPTED
    assert decision["reasons"] == []
