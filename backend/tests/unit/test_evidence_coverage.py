"""The readings the evidence promise requires, independent of a review mode.

The production failure this covers: the evidence gate refuses to present any
award as decided until a check has compared its quotations with the script, but
the only reading that buy that check was the review mode's risk sample — two
questions per paper in ``BALANCED``.  Every other award was left with
``EVIDENCE_NOT_CHECKED`` and sent to a person, on a paper whose marks were
otherwise agreed to the mark.

These tests pin the selection rule itself: an awarded, decided question with no
stored evidence check is read; a zero award is left to the risk policy; an
already-checked question is not paid for twice; and the operator's budget reads
the riskiest awards first.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from app.core.config import MarkingSettings
from app.correction.transcription import (
    SIGNAL_EVIDENCE_REQUIRED,
    TranscriptionTarget,
    evidence_coverage_targets,
)
from pydantic import ValidationError


def _row(
    question_id: str,
    awarded: int,
    *,
    state: str = "MARKED",
    max_marks: int = 4,
) -> SimpleNamespace:
    return SimpleNamespace(
        question_id=question_id,
        awarded_marks=awarded,
        max_marks=max_marks,
        processing_state=state,
    )


def _ranking(*question_ids: str) -> list[TranscriptionTarget]:
    return [
        TranscriptionTarget(
            question_id=question_id,
            score=1.0 / rank,
            reasons=("RISK",),
            signals=("SOME_RISK",),
            max_marks=4,
            rank=rank,
        )
        for rank, question_id in enumerate(question_ids, start=1)
    ]


def test_every_awarded_question_without_an_evidence_check_is_read() -> None:
    rows = [_row("1a", 2), _row("1b", 0, state="CONFIRMED_ZERO"), _row("2", 3)]

    targets = evidence_coverage_targets(rows, budget=10)

    assert [target.question_id for target in targets] == ["1a", "2"]


def test_a_zero_award_is_left_to_the_risk_policy() -> None:
    """A zero's concern is the zero; it is not an ungrounded award."""

    rows = [_row("1a", 0, state="CONFIRMED_ZERO")]

    assert evidence_coverage_targets(rows, budget=10) == []


def test_a_question_left_in_review_for_a_missing_check_is_still_read() -> None:
    """A resumed run must finish the rows it could not check, not skip them.

    An award whose evidence was never compared with the script is kept in
    ``NEEDS_REVIEW``.  Selecting only decided states would leave exactly those
    rows unread on every later attempt, so the award state is not a filter here.
    """

    rows = [
        _row("1a", 2, state="NEEDS_REVIEW"),
        _row("1b", 0, state="UNMARKED"),
    ]

    assert [target.question_id for target in evidence_coverage_targets(rows, budget=10)] == [
        "1a"
    ]


def test_an_already_checked_question_is_not_read_twice() -> None:
    rows = [_row("1a", 2), _row("2", 3)]

    targets = evidence_coverage_targets(rows, covered={"1a"}, budget=10)

    assert [target.question_id for target in targets] == ["2"]


def test_the_budget_reads_the_riskiest_awards_first() -> None:
    rows = [_row("1b", 1), _row("1a", 1), _row("2", 1)]

    targets = evidence_coverage_targets(
        rows, budget=2, ranking=_ranking("2", "1b", "1a")
    )

    assert [target.question_id for target in targets] == ["2", "1b"]


def test_a_zero_budget_requires_nothing() -> None:
    rows = [_row("1a", 2)]

    assert evidence_coverage_targets(rows, budget=0) == []


def test_the_reading_carries_the_promise_it_was_bought_for() -> None:
    targets = evidence_coverage_targets([_row("1a", 2)], budget=10)

    assert SIGNAL_EVIDENCE_REQUIRED in targets[0].signals
    assert SIGNAL_EVIDENCE_REQUIRED in targets[0].reasons[0]
    assert "2 mark(s)" in targets[0].reasons[0]


def test_the_coverage_budget_is_bounded_and_on_by_default() -> None:
    """The budget cannot be silently disabled by a typo, and a paper of 40 awards
    is covered by the default (60)."""

    assert MarkingSettings().evidence_check_max_questions == 60
    assert MarkingSettings(evidence_check_max_questions=0).evidence_check_max_questions == 0
    with pytest.raises(ValidationError):
        MarkingSettings(evidence_check_max_questions=201)
    with pytest.raises(ValidationError):
        MarkingSettings(evidence_check_max_questions=-1)
