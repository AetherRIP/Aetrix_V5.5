"""The scope of the independent reading comparison.

The production regression this module pins: the marking pass recorded
``3x = 12  (subtract 3 from both sides)`` and the blind reader returned the whole
page as one line — ``3x + 3 = 15 3x = 12 (subtract 3 from both sides) x = 4
Answer: x = 4``.  The comparator only accepted a match whose previous token was
an operator, so a recorded expression that follows another expression on the same
line was reported as a ``TERM`` difference and two correct answers were withheld.

The correction is a scope change, not a relaxation: the recorded text must still
appear, character for character after the same normalisation the tokeniser uses,
and a match may not start or end inside a number, a name, an exponent or a
decimal.  The negative fixtures below are the reason that distinction matters.
"""

from __future__ import annotations

import pytest
from app.correction.transcription_compare import (
    KIND_SIGN,
    STATUS_ABSENT,
    STATUS_AGREES,
    STATUS_DIFFERS,
    compare_readings,
)

#: The persisted production trace, verbatim: what the marking pass said it read
#: and what the independent reader returned for the same page.
PRODUCTION_Q1_RECORDED = ["x = 4", "3x = 12  (subtract 3 from both sides)", "Answer: x = 4"]
PRODUCTION_Q2_RECORDED = ["7/8", "= 7/8  (common denominator of 8)", "Answer: 7/8"]
PRODUCTION_Q1_TRANSCRIPT = (
    "3x + 3 = 15 3x = 12 (subtract 3 from both sides) x = 4 Answer: x = 4"
)
PRODUCTION_Q2_TRANSCRIPT = "3/8 + 4/8 = 7/8 (common denominator of 8) Answer: 7/8"


def _verdict(recorded, transcript) -> str:
    return compare_readings(recorded, transcript).status


# ------------------------------------------------------------------- positives


@pytest.mark.parametrize(
    ("recorded", "transcript"),
    [
        (PRODUCTION_Q1_RECORDED, PRODUCTION_Q1_TRANSCRIPT),
        (PRODUCTION_Q2_RECORDED, PRODUCTION_Q2_TRANSCRIPT),
    ],
)
def test_the_production_trace_agrees(recorded, transcript):
    """Two correct answers read the same way are an agreement, not a difference."""

    assert _verdict(recorded, transcript) == STATUS_AGREES


def test_whitespace_differences_are_not_differences():
    assert _verdict(["3x=12"], "working: 3x   =   12") == STATUS_AGREES


def test_equivalent_notation_is_not_a_difference():
    assert _verdict(["x^2 + 2x"], "x\u00b2 + 2x") == STATUS_AGREES
    assert _verdict(["\\frac{7}{8}"], "7/8") == STATUS_AGREES


def test_an_answer_inside_a_longer_response_agrees():
    assert (
        _verdict(["x = 4"], "Q1 (a) 3x + 3 = 15 so 3x = 12 and therefore x = 4")
        == STATUS_AGREES
    )


def test_unrelated_page_text_does_not_create_a_difference():
    transcript = "Aetrix probe B\nPage 1 of 2\n1. Solve 3x + 3 = 15\nx = 4\n2. 7/8"
    assert _verdict(["x = 4"], transcript) == STATUS_AGREES


def test_a_quoted_term_after_another_expression_agrees():
    # The exact shape of the defect: a value immediately before the match used
    # to be read as "inside a term".
    assert _verdict(["3x = 12"], "3x + 3 = 15 3x = 12 x = 4") == STATUS_AGREES


# ------------------------------------------------------------------- negatives


@pytest.mark.parametrize(
    ("recorded", "transcript"),
    [
        # A different answer.
        (["x = 5"], "3x = 12 x = 4"),
        # A different sign of the same term.
        (["3x = -12"], "3x + 3 = 15 3x = 12 x = 4"),
        # A different variable.
        (["y = 4"], "3x = 12 x = 4"),
        # A different denominator.
        (["7/8"], "3/8 + 4/8 = 7/9"),
        # Superficially similar expressions.
        (["x^2 + 2x"], "x^2 + 2"),
        # A term found only as part of a larger term.
        (["x"], "2x = 8"),
        (["60x"], "60x^2 + 1"),
    ],
)
def test_genuine_disagreements_stay_disagreements(recorded, transcript):
    assert _verdict(recorded, transcript) == STATUS_DIFFERS


def test_a_wrong_sign_is_reported_as_a_sign_difference():
    comparison = compare_readings(["3x = -12"], "3x = 12")

    assert comparison.status == STATUS_DIFFERS
    assert KIND_SIGN in comparison.kinds


def test_an_empty_independent_reading_is_not_an_agreement():
    assert _verdict(["x = 4"], "") == STATUS_DIFFERS


def test_nothing_recorded_and_nothing_read_is_absent():
    assert compare_readings([], "").status == STATUS_ABSENT
