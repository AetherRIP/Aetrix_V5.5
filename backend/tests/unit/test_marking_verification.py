"""Verification classifies an award; it never silently changes one."""

from __future__ import annotations

import pytest
from app.correction.aetrix.schema import MarkComponent, QuestionMark
from app.correction.aetrix.verification import equivalent, verify_question


def _mark(**overrides) -> QuestionMark:
    body = {
        "question_id": "1a",
        "student_answer": "x = 3",
        "awarded_marks": 2,
        "components": [
            MarkComponent(code="M1", marks=1, awarded=True, evidence="x = 3"),
            MarkComponent(code="A1", marks=1, awarded=True, evidence="x = 3"),
        ],
        "confidence": 0.94,
    }
    body.update(overrides)
    return QuestionMark.model_validate(body)


def test_a_consistent_award_passes_integrity() -> None:
    outcome = verify_question(_mark(), max_marks=2, min_confidence=0.6)

    assert outcome.review_required is False
    assert outcome.reasons == []
    assert [record.kind for record in outcome.records] == ["INTEGRITY"]
    assert outcome.records[0].status == "PASS"


def test_an_award_above_the_maximum_requires_review() -> None:
    outcome = verify_question(_mark(awarded_marks=3), max_marks=2, min_confidence=0.6)

    assert outcome.review_required is True
    assert any("exceeds the question maximum" in reason for reason in outcome.reasons)


def test_components_that_do_not_sum_to_the_award_require_review() -> None:
    mark = _mark(
        components=[
            MarkComponent(code="M1", marks=1, awarded=True, evidence="substituted"),
            MarkComponent(code="A1", marks=1, awarded=False),
        ]
    )

    outcome = verify_question(mark, max_marks=2, min_confidence=0.6)

    assert outcome.review_required is True
    assert any("do not equal the stated award" in reason for reason in outcome.reasons)


def test_low_confidence_requires_review_rather_than_a_mark() -> None:
    outcome = verify_question(_mark(confidence=0.41), max_marks=2, min_confidence=0.6)

    assert outcome.review_required is True
    assert any("below the review floor" in reason for reason in outcome.reasons)


def test_a_zero_needs_high_confidence() -> None:
    zero = _mark(
        awarded_marks=0,
        components=[MarkComponent(code="A1", marks=2, awarded=False)],
        confidence=0.7,
    )

    outcome = verify_question(zero, max_marks=2, min_confidence=0.4)

    assert outcome.review_required is True
    assert any("zero award" in reason for reason in outcome.reasons)


def test_unreadable_and_blank_pages_force_review() -> None:
    outcome = verify_question(
        _mark(), max_marks=2, min_confidence=0.6, page_quality=["UNREADABLE", "OK"]
    )
    assert outcome.review_required is True
    assert any("unreadable" in reason for reason in outcome.reasons)

    blank = verify_question(_mark(), max_marks=2, min_confidence=0.6, page_quality=["EMPTY"])
    assert any("blank" in reason for reason in blank.reasons)


def test_two_low_quality_pages_are_not_trusted() -> None:
    outcome = verify_question(
        _mark(),
        max_marks=2,
        min_confidence=0.6,
        page_quality=["LOW_QUALITY", "LOW_QUALITY"],
    )

    assert outcome.review_required is True


def test_equivalent_expressions_are_proven_and_recorded() -> None:
    mark = _mark(answer_check={"student_expression": "1/2", "expected_expression": "0.5"})

    outcome = verify_question(mark, max_marks=2, min_confidence=0.6)

    assert outcome.review_required is False
    mathematical = [record for record in outcome.records if record.kind == "MATHEMATICAL"]
    assert mathematical and mathematical[0].status == "EQUIVALENT"


def test_a_different_final_answer_requires_a_person() -> None:
    mark = _mark(answer_check={"student_expression": "4", "expected_expression": "1+2"})

    outcome = verify_question(mark, max_marks=2, min_confidence=0.6)

    assert outcome.review_required is True
    assert any("not mathematically equivalent" in reason for reason in outcome.reasons)


def test_an_undecidable_expression_is_unknown_not_zero() -> None:
    mark = _mark(
        answer_check={"student_expression": "not a formula", "expected_expression": "3"}
    )

    outcome = verify_question(mark, max_marks=2, min_confidence=0.6)

    assert outcome.review_required is True
    statuses = {record.kind: record.status for record in outcome.records}
    assert statuses["MATHEMATICAL"] == "UNKNOWN"
    assert any("could not be verified" in reason for reason in outcome.reasons)


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("2 + 2", "4", True),
        ("x + x", "2*x", True),
        ("3", "4", False),
        ("__import__('os')", "3", None),
        # A script states the result as an equation, not a bare value.
        ("x = 4", "4", True),
        ("gradient = 3", "3", True),
        ("x = 5", "4", False),
        # Implicit multiplication and typographic operators.
        ("(x - 3)(x + 3)", "x**2 - 9", True),
        ("2x + 1", "2*x + 1", True),
        ("3(x + 1)", "3x + 3", True),
        ("6 \u00f7 2", "3", True),
        ("5 \u2212 2", "3", True),
    ],
)
def test_equivalence_is_decided_or_admits_ignorance(left, right, expected) -> None:
    assert equivalent(left, right) is expected


def test_an_equation_form_answer_is_proven_and_clears_review() -> None:
    mark = _mark(answer_check={"student_expression": "x = 4", "expected_expression": "4"})

    outcome = verify_question(mark, max_marks=2, min_confidence=0.6)

    assert outcome.review_required is False
    mathematical = [record for record in outcome.records if record.kind == "MATHEMATICAL"]
    assert mathematical and mathematical[0].status == "EQUIVALENT"


def test_a_capitalised_variable_is_the_same_variable() -> None:
    """A script's capitals are a writing habit, not a different answer."""

    assert equivalent("24X-9", "24x-9") is True
    assert equivalent("4X^2+12X-(4X^2-12X+9)", "24x-9") is True

    mark = _mark(
        answer_check={"student_expression": "24X-9", "expected_expression": "24x-9"}
    )
    outcome = verify_question(mark, max_marks=2, min_confidence=0.6)

    assert outcome.review_required is False
    mathematical = [record for record in outcome.records if record.kind == "MATHEMATICAL"]
    assert mathematical and mathematical[0].status == "EQUIVALENT"


def test_case_folding_never_hides_a_real_difference() -> None:
    # Folding is a second chance at proving equivalence, never a way to make a
    # different answer look equal.
    assert equivalent("24X-9", "24x-10") is False
    assert equivalent("3X+1", "3y+1") is False
    assert equivalent("2X+3", "2x+3", ) is True


def test_a_variable_before_a_bracket_is_a_product_not_a_function() -> None:
    """``2x(x-5)`` reads as multiplication, not as a call to ``x``.

    SymPy's parser read ``x(x-5)`` as an application of an undefined function
    named ``x``, so a correct answer written with a variable in front of a
    bracket simplified to something unequal to the scheme and was reported as
    *different* — a false contradiction from the checker itself.  The four
    discrepancies that sent Q23 and Q27 to review were of this shape.
    """

    assert equivalent("2x(x - 5)(x - 3)", "2x^3 - 16x^2 + 30x") is True
    assert equivalent("(2x^2-10x)(x-3)", "2x(x - 5)(x - 3)") is True
    assert equivalent("4x(2x + 5)", "8x^2+20x") is True
    # Function names keep their names, and a real difference stays different.
    assert equivalent("sin(x)", "sin(x)") is True
    assert equivalent("2x(x - 5)(x - 3)", "2x^3 - 16x^2 - 30x") is False


def test_an_implicitly_multiplied_answer_is_proven() -> None:
    mark = _mark(
        answer_check={
            "student_expression": "(x - 3)(x + 3)",
            "expected_expression": "x^2 - 9",
        }
    )

    outcome = verify_question(mark, max_marks=2, min_confidence=0.6)

    assert outcome.review_required is False


def test_a_wrong_equation_answer_still_requires_a_person() -> None:
    mark = _mark(answer_check={"student_expression": "x = 5", "expected_expression": "4"})

    outcome = verify_question(mark, max_marks=2, min_confidence=0.6)

    assert outcome.review_required is True
    assert any("not mathematically equivalent" in reason for reason in outcome.reasons)


def _zero_mark(**overrides) -> QuestionMark:
    body = {
        "awarded_marks": 0,
        "components": [MarkComponent(code="A1", marks=2, awarded=False)],
        "confidence": 0.95,
    }
    body.update(overrides)
    return _mark(**body)


def test_a_zero_award_contradicted_by_its_own_equivalent_check_requires_review() -> None:
    """The reply proves the answer is right and awards nothing: that is a conflict."""

    mark = _zero_mark(
        answer_check={"student_expression": "3/4", "expected_expression": "0.75"}
    )

    outcome = verify_question(mark, max_marks=2, min_confidence=0.4)

    assert outcome.review_required is True
    assert any(
        "contradicts its own answer check" in reason for reason in outcome.reasons
    )
    assert outcome.records[0].kind == "INTEGRITY"
    assert outcome.records[0].status == "REVIEW_REQUIRED"


def test_a_zero_with_an_undecidable_check_is_unknown_not_a_contradiction() -> None:
    mark = _zero_mark(
        answer_check={"student_expression": "x^2 +", "expected_expression": "4"}
    )

    outcome = verify_question(mark, max_marks=2, min_confidence=0.4)

    assert any("could not be verified" in reason for reason in outcome.reasons)
    assert not any(
        "contradicts its own answer check" in reason for reason in outcome.reasons
    )


def test_an_award_with_a_proven_equivalent_answer_stays_clean() -> None:
    mark = _mark(
        answer_check={"student_expression": "0.75", "expected_expression": "3/4"}
    )

    outcome = verify_question(mark, max_marks=2, min_confidence=0.6)

    assert outcome.review_required is False
    assert [record.kind for record in outcome.records] == ["INTEGRITY", "MATHEMATICAL"]
    assert outcome.records[1].status == "EQUIVALENT"
