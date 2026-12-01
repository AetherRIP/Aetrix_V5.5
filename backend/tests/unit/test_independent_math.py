"""The independent mathematical examiner solves before it sees the scheme."""

from __future__ import annotations

import inspect

import pytest
from app.correction import independent_math as maths


def _spec(operation: str, expression: str = "", **kwargs) -> maths.ProblemSpec:
    return maths.ProblemSpec(
        question_id=kwargs.pop("question_id", "1"),
        operation=operation,
        expression=expression,
        question_text=kwargs.pop("question_text", "Solve the question."),
        **kwargs,
    )


def _values(solution: maths.IndependentSolution) -> list[str]:
    return list(solution.values)


# ---------------------------------------------------------------------------
# Blindness
# ---------------------------------------------------------------------------


def test_solver_signature_has_no_scheme_answer():
    parameters = inspect.signature(maths.solve).parameters
    assert list(parameters) == ["spec"]
    assert not {"expected_answer", "scheme", "expected", "award"} & set(parameters)


def test_solution_record_contains_no_scheme_fields():
    solution = maths.solve(_spec("solve", "2x + 3 = 11"))
    record = solution.record()
    assert "expected_answer" not in record
    assert record["solver"] == maths.SOLVER_NAME
    assert record["solver_version"] == maths.SOLVER_VERSION


# ---------------------------------------------------------------------------
# Algebra
# ---------------------------------------------------------------------------


def test_linear_equation():
    solution = maths.solve(_spec("solve", "2x + 3 = 11"))
    assert solution.status == maths.STATUS_SOLVED
    assert solution.topic == "algebra"
    assert _values(solution) == ["4"]
    assert solution.final_answer == "x = 4"
    assert solution.validation == maths.VALIDATION_VALIDATED


def test_quadratic_has_two_roots():
    solution = maths.solve(_spec("quadratic", "x^2 - 5x + 6 = 0"))
    assert solution.status == maths.STATUS_SOLVED
    assert _values(solution) == ["2", "3"]
    assert solution.numeric_approximations == (2.0, 3.0)


def test_surd_roots_are_exact():
    solution = maths.solve(_spec("solve", "x^2 = 3"))
    assert solution.status == maths.STATUS_SOLVED
    assert set(_values(solution)) == {"-sqrt(3)", "sqrt(3)"}


def test_logarithm_equation():
    solution = maths.solve(_spec("solve", "log(x) = 1"))
    assert solution.status == maths.STATUS_SOLVED
    assert _values(solution) == ["E"]


def test_simultaneous_equations():
    spec = _spec(
        "simultaneous",
        equations=("x + y = 5", "x - y = 1"),
        variables=("x", "y"),
    )
    solution = maths.solve(spec)
    assert solution.status == maths.STATUS_SOLVED
    assert solution.final_answer == "x = 3, y = 2"
    assert solution.validation == maths.VALIDATION_VALIDATED


def test_domain_restriction_is_recorded():
    solution = maths.solve(_spec("solve", "1/(x - 2) = 1"))
    assert solution.status == maths.STATUS_SOLVED
    assert _values(solution) == ["3"]
    assert solution.domain_restrictions == ("x \u2260 2",)


def test_differentiation():
    solution = maths.solve(_spec("differentiate", "x^3 + 2x"))
    assert solution.status == maths.STATUS_SOLVED
    assert solution.topic == "calculus"
    assert _values(solution) == ["3*x**2 + 2"]


def test_indefinite_integration():
    solution = maths.solve(_spec("integrate", "x^2"))
    assert solution.status == maths.STATUS_SOLVED
    assert _values(solution) == ["x**3/3"]


def test_definite_integration():
    spec = _spec("integrate", "x^2", interval=("x", 0, 2))
    solution = maths.solve(spec)
    assert solution.status == maths.STATUS_SOLVED
    assert _values(solution) == ["8/3"]


# ---------------------------------------------------------------------------
# Trigonometry and numerical work
# ---------------------------------------------------------------------------


def test_trigonometric_equation_enumerates_every_solution():
    spec = _spec("trig_solve", "sin(x) = 0", interval=("x", 0, 7))
    solution = maths.solve(spec)
    assert solution.status == maths.STATUS_SOLVED
    assert solution.topic == "trigonometry"
    assert len(solution.values) == 3
    assert any("2*pi" in value for value in solution.values)


def test_trigonometric_equation_without_interval_is_unsupported():
    solution = maths.solve(_spec("trig_solve", "sin(x) = 0"))
    assert solution.status == maths.STATUS_UNSUPPORTED
    assert "interval" in (solution.reason or "")


def test_numeric_solve_reports_approximation():
    spec = _spec("numeric_solve", "x^2 - 2", guess=1.0)
    solution = maths.solve(spec)
    assert solution.status == maths.STATUS_SOLVED
    assert solution.topic == "numerical"
    assert solution.numeric_approximations
    assert abs(solution.numeric_approximations[0] - 2**0.5) < 1e-6


# ---------------------------------------------------------------------------
# Explicit unsupported outcomes
# ---------------------------------------------------------------------------


def test_unknown_operation_is_unsupported_not_guessed():
    solution = maths.solve(_spec("prove_conjecture", "something"))
    assert solution.status == maths.STATUS_UNSUPPORTED
    assert "capability registry" in (solution.reason or "")


def test_unreadable_expression_is_unsupported():
    solution = maths.solve(_spec("solve", "the answer is obvious"))
    assert solution.status == maths.STATUS_UNSUPPORTED


def test_evaluation_substitution():
    spec = _spec("evaluate", "x^2 + y", substitutions=(("x", "3"), ("y", "1")))
    solution = maths.solve(spec)
    assert solution.status == maths.STATUS_SOLVED
    assert _values(solution) == ["10"]


# ---------------------------------------------------------------------------
# Scheme audit
# ---------------------------------------------------------------------------


def test_scheme_agreement():
    solution = maths.solve(_spec("solve", "2x + 3 = 11"))
    audit = maths.audit_scheme_answer(solution, "x = 4", expected_criterion="A1")
    assert audit.status == maths.AUDIT_AGREES
    assert audit.findings == ()
    assert not audit.blocking


def test_scheme_missing_root_is_a_definite_finding():
    solution = maths.solve(_spec("quadratic", "x^2 - 5x + 6 = 0"))
    audit = maths.audit_scheme_answer(solution, "x = 2")
    assert audit.status == maths.AUDIT_DISAGREES
    codes = {finding.code for finding in audit.findings}
    assert maths.CODE_SCHEME_MISSING_ROOT in codes
    assert maths.CODE_SCHEME_ANSWER_INCORRECT in codes
    assert audit.blocking


def test_scheme_extra_root_is_a_definite_finding():
    solution = maths.solve(_spec("solve", "2x = 6"))
    audit = maths.audit_scheme_answer(solution, "3, -3")
    codes = {finding.code for finding in audit.findings}
    assert maths.CODE_SCHEME_EXTRA_ROOT in codes
    assert audit.status == maths.AUDIT_DISAGREES


def test_equivalent_form_is_not_a_disagreement():
    solution = maths.solve(_spec("solve", "2x = 8"))
    audit = maths.audit_scheme_answer(solution, "4.0")
    assert audit.status == maths.AUDIT_EQUIVALENT_FORM
    assert not audit.blocking
    assert all(finding.severity == "VERIFIED" for finding in audit.findings)


def test_surd_equivalence_accepted():
    solution = maths.solve(_spec("solve", "x^2 = 3"))
    audit = maths.audit_scheme_answer(solution, "sqrt(3), -sqrt(3)")
    assert audit.status == maths.AUDIT_EQUIVALENT_FORM
    assert not audit.blocking


def test_unreadable_scheme_answer_is_unverifiable():
    solution = maths.solve(_spec("solve", "2x + 3 = 11"))
    audit = maths.audit_scheme_answer(solution, "a correct answer with method")
    assert audit.status == maths.AUDIT_UNVERIFIABLE
    assert not audit.blocking
    assert audit.findings[0].code == maths.CODE_SCHEME_ANSWER_UNREADABLE


def test_unsolved_solution_cannot_audit_the_scheme():
    solution = maths.solve(_spec("prove_conjecture", "something"))
    audit = maths.audit_scheme_answer(solution, "4")
    assert audit.status == maths.AUDIT_UNVERIFIABLE
    assert not audit.blocking


@pytest.mark.parametrize(
    ("expression", "expected", "status"),
    [
        ("x^2 = 16", "-4, 4", maths.AUDIT_AGREES),
        ("x^2 = 16", "4", maths.AUDIT_DISAGREES),
        ("3x = 12", "4", maths.AUDIT_AGREES),
    ],
)
def test_audit_matrix(expression: str, expected: str, status: str):
    solution = maths.solve(_spec("solve", expression))
    assert maths.audit_scheme_answer(solution, expected).status == status
