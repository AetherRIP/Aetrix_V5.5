"""Marking semantics: units, rounding, exact form and follow-through."""

from __future__ import annotations

import pytest
from app.correction import marking_policy as policy


def _codes(check: policy.AnswerCheck) -> set[str]:
    return {finding.code for finding in check.findings}


def test_policy_reads_significant_figures():
    assert policy.policy_from_conditions("Answer to 3 s.f.").significant_figures == 3


def test_policy_reads_decimal_places():
    assert policy.policy_from_conditions("Give your answer to 2 d.p.").decimal_places == 2


def test_policy_reads_units():
    assert policy.policy_from_conditions("Give your answer in cm").required_units == "cm"


def test_policy_reads_cao():
    assert policy.policy_from_conditions("cao").correct_answer_only


def test_policy_reads_exact_requirement():
    assert policy.policy_from_conditions("Give the exact value").exact_form


def test_policy_reads_tolerance_range():
    assert policy.policy_from_conditions("Allow 3.1 to 3.2").tolerance == (3.1, 3.2)


def test_policy_ignores_absent_rules():
    assert not policy.policy_from_conditions("M1 for a correct method").stated


def test_answer_to_three_significant_figures_conforms():
    rules = policy.policy_from_conditions("to 3 s.f.")
    check = policy.check_written_answer("3.14", expected="3.14159", policy=rules)
    assert check.status == "CONFORMS"
    assert check.significant_figures == 3
    assert not check.findings


def test_wrong_significant_figures_violate():
    rules = policy.policy_from_conditions("to 3 s.f.")
    check = policy.check_written_answer("3.1", expected="3.14159", policy=rules)
    assert check.status == "VIOLATES"
    assert policy.CODE_SIG_FIG_MISMATCH in _codes(check)
    assert check.blocking


def test_significant_figure_reading_ignores_leading_zeros():
    assert policy._significant_figures("0.045") == 2
    assert policy._significant_figures("3.140") == 4
    assert policy._significant_figures("1200") == 2


def test_unit_required_but_missing():
    rules = policy.policy_from_conditions("in cm")
    check = policy.check_written_answer("5", expected="5", policy=rules)
    assert policy.CODE_UNIT_MISSING in _codes(check)
    assert check.status == "VIOLATES"


def test_unit_mismatch():
    rules = policy.policy_from_conditions("in cm")
    check = policy.check_written_answer("5 m", expected="5", policy=rules)
    assert policy.CODE_UNIT_MISMATCH in _codes(check)


def test_correct_unit_conforms():
    rules = policy.policy_from_conditions("in cm")
    check = policy.check_written_answer("5 cm", expected="5", policy=rules)
    assert check.status == "CONFORMS"
    assert check.units == "cm"


def test_decimal_places_violation():
    rules = policy.policy_from_conditions("to 2 d.p.")
    check = policy.check_written_answer("2.500", expected="2.5", policy=rules)
    assert policy.CODE_DECIMAL_PLACE_MISMATCH in _codes(check)


def test_tolerance_accepts_value_inside_range():
    rules = policy.policy_from_conditions("Allow 3.1 to 3.2")
    check = policy.check_written_answer("3.15", expected="3.14", policy=rules)
    assert check.status == "CONFORMS"
    assert not check.findings


def test_tolerance_rejects_value_outside_range():
    rules = policy.policy_from_conditions("Allow 3.1 to 3.2")
    check = policy.check_written_answer("3.5", expected="3.14", policy=rules)
    assert policy.CODE_OUTSIDE_TOLERANCE in _codes(check)
    assert check.status == "VIOLATES"


def test_different_number_without_tolerance_is_recorded_not_overwritten():
    rules = policy.policy_from_conditions("M1")
    check = policy.check_written_answer("7", expected="5", policy=rules)
    assert policy.CODE_OUTSIDE_TOLERANCE in _codes(check)
    assert check.status == "UNCERTAIN"


def test_unreadable_answer_is_not_a_verdict():
    check = policy.check_written_answer("several", expected="5")
    assert check.status == "UNREADABLE"
    assert policy.CODE_ANSWER_UNREADABLE in _codes(check)
    assert not check.blocking


def test_symbolic_answer_is_read_symbolically():
    check = policy.check_written_answer("2*sqrt(3)", expected="sqrt(12)")
    assert check.status == "SYMBOLIC"


def test_exact_form_violation():
    rules = policy.MarkingPolicy(exact_form=True)
    check = policy.check_written_answer("1.732", expected="sqrt(3)", policy=rules)
    assert policy.CODE_NOT_EXACT_FORM in _codes(check)
    assert check.blocking


def test_exact_form_satisfied():
    rules = policy.MarkingPolicy(exact_form=True)
    check = policy.check_written_answer("sqrt(3)", expected="sqrt(3)", policy=rules)
    assert policy.CODE_NOT_EXACT_FORM not in _codes(check)


@pytest.mark.parametrize(
    ("prior_expected", "prior_written", "later_written", "later_with_theirs", "outcome"),
    [
        ("10", "12", "24", "24", policy.FOLLOW_THROUGH_PERMITTED),
        ("10", "12", "20", "24", policy.FOLLOW_THROUGH_NOT_PERMITTED),
        ("10", "10", "24", "24", policy.FOLLOW_THROUGH_NOT_APPLICABLE),
        ("ten", "12", "24", "24", policy.FOLLOW_THROUGH_UNKNOWN),
    ],
)
def test_follow_through(
    prior_expected: str,
    prior_written: str,
    later_written: str,
    later_with_theirs: str,
    outcome: str,
):
    assert (
        policy.evaluate_follow_through(
            prior_expected=prior_expected,
            prior_written=prior_written,
            later_written=later_written,
            later_with_their_value=later_with_theirs,
        )
        == outcome
    )


def test_domain_requirement():
    rules = policy.MarkingPolicy(require_domain=True)
    check = policy.check_written_answer("4", expected="4", policy=rules)
    assert policy.CODE_DOMAIN_MISSING in _codes(check)
