"""What makes a run unpresentable, and what only makes a question unpresentable.

Live evidence: a re-marked paper was decided question by question — 21 of its 40
questions had every check pass — and the result guard still refused the run,
because any *transcription disagreement* was folded into run-level validation.
One disputed reading therefore suppressed every decided question in the paper.

A disagreement is a question-level result: that question keeps its review and the
rest of the paper stands.  A run is unpresentable only when its own output is
invalid — an integrity finding or a reply that could not be parsed.
"""

from __future__ import annotations

import uuid

from app.correction.guard import (
    ACTION_KEEP_EXISTING,
    ACTION_UPDATE,
    CONFIDENCE_VALIDATION_FAILED,
    PriorResult,
    evaluate_overwrite,
)


def _prior(earned: int = 80, available: int = 91) -> PriorResult:
    return PriorResult(
        job_id=uuid.uuid4(),
        earned=earned,
        available=available,
        approved=False,
        teacher_override=False,
    )


def test_a_question_level_disagreement_does_not_refuse_the_whole_run() -> None:
    """77/91 against a stored 80/91 is a small change, not an invalid run."""

    decision = evaluate_overwrite(prior=_prior(), earned=77, available=91)

    assert decision.action == ACTION_UPDATE
    assert decision.review_required is False


def test_a_run_that_failed_its_own_validation_still_keeps_the_stored_result() -> None:
    decision = evaluate_overwrite(
        prior=_prior(), earned=77, available=91, validation_failed=True
    )

    assert decision.action == ACTION_KEEP_EXISTING
    assert decision.confidence == CONFIDENCE_VALIDATION_FAILED
