"""The examination stage: solve blind, audit afterwards, apply stated policy.

These tests exercise the deterministic engine directly.  Nothing here calls a
provider, and nothing here asserts a production result: they show what the
stage does with a given question, scheme answer and written answer.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

from app.correction import examination, independent_math, reconciliation


def _criterion(
    code: str = "A1",
    *,
    marks: int = 1,
    expected: str | None = None,
    award: str | None = None,
    withhold: str | None = None,
    awarded: bool = True,
    question_text: str | None = None,
) -> examination.ExaminedCriterion:
    return examination.ExaminedCriterion(
        criterion_id=f"id-{code}",
        code=code,
        marks=marks,
        description=f"{code} for the correct answer",
        expected_answer=expected,
        award_conditions=award,
        withhold_conditions=withhold,
        awarded=awarded,
    )


# -- reading the printed question ------------------------------------------


def test_problem_spec_is_built_from_the_printed_question():
    spec, reason = examination.derive_problem(
        question_id="1", question_text="Solve 3x + 5 = 20"
    )
    assert reason is None
    assert spec is not None
    assert spec.operation == "solve"
    assert spec.variable == "x"
    assert spec.expression.replace(" ", "") == "3x+5=20"
    assert spec.question_id == "1"


def test_question_without_wording_is_unsupported_not_guessed():
    spec, reason = examination.derive_problem(question_id="1", question_text=None)
    assert spec is None
    assert "no printed wording" in reason


def test_a_prose_question_is_unsupported():
    spec, reason = examination.derive_problem(
        question_id="1", question_text="Explain why the sky is blue."
    )
    assert spec is None
    assert "does not state an operation" in reason


def test_two_unknowns_are_read_as_a_simultaneous_system():
    spec, reason = examination.derive_problem(
        question_id="1", question_text="Solve 2x + y = 7 and x - y = 2"
    )
    assert reason is None
    assert spec is not None
    assert spec.operation == "simultaneous"
    assert spec.variables == ("x", "y")
    assert len(spec.equations) == 2
    solution = independent_math.solve(spec)
    assert solution.solved
    assert "x = 3" in solution.final_answer and "y = 1" in solution.final_answer


def test_differentiation_is_read_from_the_command_word():
    spec, reason = examination.derive_problem(
        question_id="1", question_text="Differentiate 3x^2 + 2x with respect to x"
    )
    assert reason is None
    assert spec is not None
    assert spec.operation == "differentiate"
    assert spec.expression.replace(" ", "") == "3x^2+2x"


# -- the solution stays blind ----------------------------------------------


def test_solution_does_not_depend_on_the_scheme_answer():
    criteria = [
        _criterion(expected="x = 5"),
        _criterion(code="A2", expected="x = 99"),
    ]
    first = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=criteria[:1],
        student_answer="x = 5",
    )
    second = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=criteria,
        student_answer="x = 5",
    )
    assert first.solution is not None and second.solution is not None
    assert first.solution.values == second.solution.values == ("5",)
    assert first.solution.solver == independent_math.SOLVER_NAME
    assert first.solution.solver_version == independent_math.SOLVER_VERSION


def test_a_correct_scheme_answer_produces_no_concern():
    exam = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 5")],
        student_answer="x = 5",
    )
    assert exam.audit is not None
    assert exam.audit.status == independent_math.AUDIT_AGREES
    assert exam.concerns == ()
    assert exam.solution_status == examination.STATUS_PASS


def test_a_wrong_scheme_answer_is_a_definite_finding():
    exam = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 7")],
        student_answer="x = 7",
    )
    assert exam.audit is not None
    assert exam.audit.status == independent_math.AUDIT_DISAGREES
    codes = {concern.code for concern in exam.concerns}
    assert examination.CODE_SCHEME_DISCREPANCY in codes
    discrepancy = next(
        concern
        for concern in exam.concerns
        if concern.code == examination.CODE_SCHEME_DISCREPANCY
    )
    assert discrepancy.severity == examination.SEVERITY_DEFINITE


def test_an_unreadable_question_records_unavailable_not_a_discrepancy():
    exam = examination.examine(
        question_id="1",
        question_text="Discuss the significance of the result.",
        criteria=[_criterion(expected="x = 5")],
        student_answer="something",
    )
    assert exam.solution is None
    assert exam.audit is None
    assert exam.solution_status == examination.STATUS_SKIPPED
    assert exam.concerns == ()


def test_a_missing_root_in_the_scheme_is_caught():
    exam = examination.examine(
        question_id="1",
        question_text="Solve x^2 - 5x + 6 = 0",
        criteria=[_criterion(expected="x = 2")],
        student_answer="x = 2",
    )
    assert exam.audit is not None
    assert exam.audit.status == independent_math.AUDIT_DISAGREES
    assert any(
        concern.code == examination.CODE_SCHEME_DISCREPANCY
        for concern in exam.concerns
    )


# -- identity: the scheme answer is not part of the problem -----------------


def test_a_changed_scheme_answer_does_not_invalidate_the_solution():
    """Correcting a defective scheme answer must not discard the mathematics."""

    correct = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 5")],
        student_answer="x = 5",
    )
    defective = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 7")],
        student_answer="x = 5",
    )
    assert correct.solution is not None and defective.solution is not None
    assert correct.solution.values == defective.solution.values == ("5",)
    assert correct.solution_identity == defective.solution_identity
    assert correct.audit_identity != defective.audit_identity


def test_a_changed_question_source_invalidates_the_solution():
    first = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 5")],
        student_answer="x = 5",
    )
    changed = examination.examine(
        question_id="1",
        question_text="Solve 3x + 6 = 20",
        criteria=[_criterion(expected="x = 5")],
        student_answer="x = 5",
    )
    assert first.solution is not None and changed.solution is not None
    assert first.solution_identity != changed.solution_identity
    assert first.solution.values != changed.solution.values


def test_a_changed_written_answer_changes_only_the_policy_identity():
    first = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 5")],
        student_answer="5",
    )
    rewritten = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 5")],
        student_answer="6",
    )
    assert first.solution_identity == rewritten.solution_identity
    assert first.audit_identity == rewritten.audit_identity
    assert first.policy_identity != rewritten.policy_identity


def test_each_record_carries_its_own_identity():
    exam = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 5", award="Answer to 3 s.f.")],
        student_answer="5.00",
    )
    solution = exam.solution_record()
    audit = exam.audit_record()
    policy = exam.policy_record()
    assert solution["identity"] == exam.solution_identity
    assert audit["identity"] == exam.audit_identity
    assert audit["solution_identity"] == exam.solution_identity
    assert policy["identity"] == exam.policy_identity
    assert len({solution["identity"], audit["identity"], policy["identity"]}) == 3


def test_the_paper_statement_drives_the_solution_not_a_transcription() -> None:
    # Two statements of the same question number with different givens: the
    # solved answer follows the text it was given, and the identities differ.
    blueprint = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 5")],
        student_answer="x = 5",
    )
    paper = examination.examine(
        question_id="1",
        question_text="Solve 3x + 6 = 20",
        criteria=[_criterion(expected="x = 5")],
        student_answer="x = 5",
        # The wording came from the paper document, not a transcription.
        source_hash="a" * 64,
    )

    assert blueprint.solution is not None and paper.solution is not None
    assert blueprint.solution.values == ("5",)
    assert paper.solution.values == ("14/3",)
    assert blueprint.solution_identity != paper.solution_identity
    # The audit compares the paper's mathematics with the scheme's answer, and
    # finds the disagreement rather than trusting the transcription.
    assert paper.audit is not None
    assert paper.audit.status == independent_math.AUDIT_DISAGREES


def test_a_paper_hash_changes_the_solution_and_audit_identity() -> None:
    first = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 5")],
        student_answer="x = 5",
        source_hash="a" * 64,
    )
    reingested = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 5")],
        student_answer="x = 5",
        source_hash="b" * 64,
    )

    assert first.solution_identity != reingested.solution_identity
    assert first.audit_identity != reingested.audit_identity
    # A scheme correction alone leaves the solution identity untouched.
    corrected = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 7")],
        student_answer="x = 5",
        source_hash="a" * 64,
    )
    assert corrected.solution_identity == first.solution_identity
    assert corrected.audit_identity != first.audit_identity


# -- identity-keyed reuse ---------------------------------------------------


def _cached(
    exam: examination.QuestionExamination,
    *,
    solution: dict | None = None,
    audit: dict | None = None,
    policy: dict | None = None,
) -> examination.StoredExamination:
    """The records an earlier execution would have persisted for ``exam``."""

    return examination.StoredExamination(
        solution_identity=exam.solution_identity,
        solution=exam.solution_record()["solution"] if solution is None else solution,
        audit_identity=exam.audit_identity,
        audit=exam.audit_record() if audit is None else audit,
        policy_identity=exam.policy_identity,
        policy=exam.policy_record() if policy is None else policy,
    )


def test_a_matching_identity_reuses_the_stored_solution():
    first = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 5")],
        student_answer="x = 5",
    )
    # A stored solution with no working shows the cache was used: a fresh solve
    # always records its steps.
    payload = {**first.solution_record()["solution"], "steps": []}

    second = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 5")],
        student_answer="x = 5",
        cached=_cached(first, solution=payload),
    )

    assert second.reused_solution is True
    assert second.solution is not None
    assert second.solution.steps == ()
    assert second.solution.values == ("5",)


def test_a_changed_scheme_answer_reuses_the_solution_but_not_the_audit():
    first = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 5")],
        student_answer="x = 5",
    )
    corrected = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 7")],
        student_answer="x = 5",
        cached=_cached(first),
    )

    assert "solution" in corrected.reused
    assert "audit" not in corrected.reused
    assert corrected.audit is not None
    assert corrected.audit.status == independent_math.AUDIT_DISAGREES


def test_a_changed_written_answer_reuses_the_solution_and_audit_only():
    rule = _criterion(expected="x = 5", award="Answer to 3 s.f.")
    first = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[rule],
        student_answer="5.00",
    )
    rewritten = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[rule],
        student_answer="5",
        cached=_cached(first),
    )

    assert {"solution", "audit"} <= set(rewritten.reused)
    assert "policy" not in rewritten.reused


def test_a_changed_question_source_ignores_the_stored_solution():
    first = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 5")],
        student_answer="x = 5",
    )
    changed = examination.examine(
        question_id="1",
        question_text="Solve 3x + 6 = 20",
        criteria=[_criterion(expected="x = 5")],
        student_answer="x = 5",
        cached=_cached(first),
    )

    assert "solution" not in changed.reused
    assert changed.solution is not None
    assert changed.solution.values == ("14/3",)


def test_a_technical_failure_is_never_reused_as_a_solution():
    first = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 5")],
        student_answer="x = 5",
    )
    failed = {**first.solution_record()["solution"], "status": independent_math.STATUS_FAILED}

    retried = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 5")],
        student_answer="x = 5",
        cached=_cached(first, solution=failed),
    )

    assert retried.reused_solution is False
    assert retried.solution is not None
    assert retried.solution.status == independent_math.STATUS_SOLVED


def test_a_stored_solution_from_another_solver_version_is_not_reused():
    first = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 5")],
        student_answer="x = 5",
    )
    older = {**first.solution_record()["solution"], "solver_version": "0.0.0"}

    examined = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 5")],
        student_answer="x = 5",
        cached=_cached(first, solution=older),
    )

    assert examined.reused_solution is False


def test_a_cached_policy_verdict_raises_the_same_review_reason():
    criterion = _criterion(expected="x = 5", award="Answer to 3 s.f.")
    first = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[criterion],
        student_answer="5",
    )
    repeated = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[criterion],
        student_answer="5",
        cached=_cached(first),
    )

    assert "policy" in repeated.reused
    assert repeated.policy_status == examination.STATUS_FAILED
    assert any(
        concern.code == examination.CODE_POLICY_VIOLATION
        for concern in repeated.concerns
    )


# -- explicit examination states -------------------------------------------


def test_agreement_is_reported_as_agrees():
    exam = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 5")],
        student_answer="x = 5",
    )
    assert exam.examination_state == examination.STATE_AGREES


def test_disagreement_is_reported_as_disagrees():
    exam = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 4")],
        student_answer="x = 4",
    )
    assert exam.examination_state == examination.STATE_DISAGREES


def test_an_unsupported_question_is_not_reported_as_agreement():
    exam = examination.examine(
        question_id="1",
        question_text="Discuss the significance of the result.",
        criteria=[_criterion(expected="x = 5")],
        student_answer="something",
    )
    assert exam.examination_state == examination.STATE_UNSUPPORTED
    assert exam.examination_state not in {
        examination.STATE_AGREES,
        examination.STATE_DISAGREES,
    }


def test_an_unreadable_scheme_answer_is_unavailable_not_agreement():
    exam = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="banana")],
        student_answer="x = 5",
    )
    assert exam.solution is not None and exam.solution.solved
    assert exam.audit is not None
    assert exam.audit.status == independent_math.AUDIT_UNVERIFIABLE
    assert exam.examination_state == examination.STATE_UNAVAILABLE


def test_a_solver_failure_is_a_technical_failure_not_agreement():
    spec = independent_math.ProblemSpec(
        question_id="1", operation="solve", expression="3x + 5 = 20", variable="x"
    )
    failed = replace(
        independent_math.solve(spec),
        status=independent_math.STATUS_FAILED,
        reason="injected solver failure",
    )
    exam = examination.QuestionExamination(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        expected_answer="x = 5",
        spec=spec,
        unsupported_reason=None,
        solution=failed,
        audit=None,
        policies=(),
        concerns=(),
        solution_identity="solution",
        audit_identity="audit",
        policy_identity="policy",
    )
    assert exam.examination_state == examination.STATE_TECHNICAL_FAILURE


# -- mathematical equivalence ---------------------------------------------


def test_two_different_roots_are_never_equivalent():
    exam = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 4")],
        student_answer="x = 4",
    )
    assert exam.audit is not None
    assert exam.audit.status == independent_math.AUDIT_DISAGREES


def test_a_reversed_equation_states_the_same_answer():
    exam = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="5 = x")],
        student_answer="x = 5",
    )
    assert exam.audit is not None
    assert exam.audit.status in {
        independent_math.AUDIT_AGREES,
        independent_math.AUDIT_EQUIVALENT_FORM,
    }


def test_a_decimal_scheme_answer_matches_the_exact_fraction():
    exam = examination.examine(
        question_id="1",
        question_text="Solve 2x = 1",
        criteria=[_criterion(expected="x = 0.5")],
        student_answer="x = 1/2",
    )
    assert exam.audit is not None
    assert exam.audit.status in {
        independent_math.AUDIT_AGREES,
        independent_math.AUDIT_EQUIVALENT_FORM,
    }


def test_a_complete_scheme_solution_set_agrees():
    exam = examination.examine(
        question_id="1",
        question_text="Solve x^2 - 5x + 6 = 0",
        criteria=[_criterion(expected="x = 2, x = 3")],
        student_answer="x = 2 or x = 3",
    )
    assert exam.audit is not None
    assert exam.audit.status in {
        independent_math.AUDIT_AGREES,
        independent_math.AUDIT_EQUIVALENT_FORM,
    }
    assert exam.concerns == ()


# -- policy is applied only where the scheme states it ---------------------


def test_awarded_answer_that_breaks_a_stated_rule_is_a_violation():
    exam = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 5", award="Answer to 3 s.f.", awarded=True)],
        student_answer="5",
    )
    assert exam.policy_status == examination.STATUS_FAILED
    codes = {concern.code for concern in exam.concerns}
    assert examination.CODE_POLICY_VIOLATION in codes


def test_a_rule_cannot_break_an_award_that_was_not_made():
    exam = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 5", award="Answer to 3 s.f.", awarded=False)],
        student_answer="5",
    )
    assert exam.policy_status == examination.STATUS_SKIPPED
    assert not any(
        concern.code.startswith("MARKING_POLICY") for concern in exam.concerns
    )


def test_missing_unit_is_a_violation_when_the_scheme_states_one():
    exam = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 5", award="Give your answer in cm")],
        student_answer="5",
    )
    assert exam.policy_status == examination.STATUS_FAILED
    assert any(
        concern.code == examination.CODE_POLICY_VIOLATION for concern in exam.concerns
    )


def test_no_stated_rule_means_no_policy_evaluation():
    exam = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion(expected="x = 5")],
        student_answer="5",
    )
    assert exam.policies == ()
    assert exam.policy_status == examination.STATUS_SKIPPED


# -- reconciliation reads the stored rows, not a rewritten document --------


def _row(question_id: str, code: str, marks: int) -> SimpleNamespace:
    return SimpleNamespace(
        question_id=question_id,
        code=code,
        ordinal=0,
        marks=marks,
        description=f"{code} for a correct step",
        expected_answer=None,
        question_text=None,
        source_page=1,
    )


def test_scheme_questions_group_the_approved_criteria():
    blocks = examination.scheme_questions(
        [_row("1a", "M1", 1), _row("1a", "A1", 1), _row("1b", "B1", 2)]
    )
    assert [block.number for block in blocks] == ["1a", "1b"]
    assert blocks[0].total == 2
    assert blocks[1].criterion_total == 2


LEAVES = [("1", 2, None, "1"), ("2", 2, None, "2")]


def test_a_local_shortfall_withholds_only_that_question():
    report = examination.reconcile_scheme(
        leaves=LEAVES,
        criteria=[_row("1", "M1", 1), _row("1", "A1", 1), _row("2", "A1", 1)],
    )
    assert report.paper_hold is False
    assert report.held_questions == ("2",)
    assert report.readiness == reconciliation.READINESS_QUESTION_REVIEW
    assert all(
        finding.scope != reconciliation.SCOPE_PAPER for finding in report.blocking
    )


def test_a_consistent_scheme_is_ready():
    report = examination.reconcile_scheme(
        leaves=LEAVES,
        criteria=[
            _row("1", "M1", 1),
            _row("1", "A1", 1),
            _row("2", "M1", 1),
            _row("2", "A1", 1),
        ],
    )
    assert report.blocking == ()
    assert report.readiness == reconciliation.READINESS_READY
    assert report.matched == ("1", "2")
    assert report.paper_total == report.scheme_total == 4


def test_a_missing_scheme_block_is_question_scoped_and_never_a_paper_hold():
    report = examination.reconcile_scheme(
        leaves=LEAVES,
        criteria=[_row("1", "M1", 1), _row("1", "A1", 1)],
    )
    assert report.paper_hold is False
    assert report.held_questions == ("2",)
    assert any(
        finding.code == reconciliation.CODE_MISSING_SCHEME_QUESTION
        for finding in report.findings
    )


def test_an_extra_scheme_block_is_a_warning_not_a_hold():
    report = examination.reconcile_scheme(
        leaves=LEAVES,
        criteria=[
            _row("1", "M1", 1),
            _row("1", "A1", 1),
            _row("2", "M1", 1),
            _row("2", "A1", 1),
            _row("3", "A1", 1),
        ],
    )
    extra = [
        finding
        for finding in report.findings
        if finding.code == reconciliation.CODE_EXTRA_SCHEME_QUESTION
    ]
    assert extra and not extra[0].blocking
    assert report.paper_hold is False
    assert report.readiness == reconciliation.READINESS_READY_WITH_WARNINGS
