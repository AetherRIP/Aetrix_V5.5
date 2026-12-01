"""Paper/scheme reconciliation keeps local discrepancies local."""

from __future__ import annotations

from app.correction import reconciliation as rec


def _paper(number: str, marks: int = 2, text: str = "Solve the equation.", **kwargs):
    return rec.PaperQuestion(number=number, marks=marks, text=text, **kwargs)


def _scheme(number: str, marks: int = 2, text: str = "Solve the equation.", **kwargs):
    return rec.SchemeQuestion(
        number=number,
        total=marks,
        text=text,
        criteria=(rec.SchemeCriterion("M1", 1), rec.SchemeCriterion("A1", 1)),
        **kwargs,
    )


def _codes(report: rec.ReconciliationReport) -> set[str]:
    return {finding.code for finding in report.findings}


def test_perfect_match_is_ready():
    report = rec.reconcile(
        paper_questions=[_paper("1"), _paper("2")],
        scheme_questions=[_scheme("1"), _scheme("2")],
    )
    assert report.readiness == rec.READINESS_READY
    assert report.findings == ()
    assert report.matched == ("1", "2")
    assert report.paper_total == 4
    assert report.scheme_total == 4
    assert not report.paper_hold


def test_missing_scheme_question_holds_only_that_question():
    report = rec.reconcile(
        paper_questions=[_paper("1"), _paper("2"), _paper("3")],
        scheme_questions=[_scheme("1"), _scheme("2")],
    )
    assert rec.CODE_MISSING_SCHEME_QUESTION in _codes(report)
    assert report.readiness == rec.READINESS_QUESTION_REVIEW
    assert report.held_questions == ("3",)
    assert not report.paper_hold
    assert report.matched == ("1", "2")


def test_extra_scheme_question_is_a_warning_not_a_hold():
    report = rec.reconcile(
        paper_questions=[_paper("1")],
        scheme_questions=[_scheme("1"), _scheme("9", text="A different question entirely.")],
    )
    assert rec.CODE_EXTRA_SCHEME_QUESTION in _codes(report)
    assert report.readiness == rec.READINESS_READY_WITH_WARNINGS
    assert not report.paper_hold


def test_numbering_mismatch_aligned_by_content():
    report = rec.reconcile(
        paper_questions=[
            _paper("1", text="Differentiate the function f of x equals x squared plus three"),
        ],
        scheme_questions=[
            _scheme(
                "7",
                text="Differentiate the function f of x equals x squared plus three",
            )
        ],
    )
    assert rec.CODE_QUESTION_NUMBER_MISMATCH in _codes(report)
    finding = next(
        item for item in report.findings if item.code == rec.CODE_QUESTION_NUMBER_MISMATCH
    )
    assert finding.scope == rec.SCOPE_QUESTION
    assert finding.question_ids == ("1",)
    assert report.readiness == rec.READINESS_QUESTION_REVIEW


def test_ambiguous_alignment_is_not_guessed():
    text = "Differentiate the function f of x equals x squared plus three"
    report = rec.reconcile(
        paper_questions=[_paper("5", text=text)],
        scheme_questions=[_scheme("6", text=text), _scheme("7", text=text)],
    )
    assert rec.CODE_AMBIGUOUS_ALIGNMENT in _codes(report)
    finding = next(
        item for item in report.findings if item.code == rec.CODE_AMBIGUOUS_ALIGNMENT
    )
    assert finding.severity == rec.SEVERITY_BLOCKING
    # Nothing aligned at all, so the pair of documents is unusable as a whole;
    # the finding still names the question whose correspondence is ambiguous.
    assert report.readiness == rec.READINESS_UNAVAILABLE


def test_mark_total_mismatch_holds_the_question():
    report = rec.reconcile(
        paper_questions=[_paper("1", marks=3)],
        scheme_questions=[_scheme("1", marks=2)],
    )
    assert rec.CODE_MARK_TOTAL_MISMATCH in _codes(report)
    assert report.held_questions == ("1",)


def test_criterion_capacity_above_maximum_blocks_question():
    scheme = rec.SchemeQuestion(
        number="1",
        total=2,
        text="Solve the equation.",
        criteria=(rec.SchemeCriterion("M1", 2), rec.SchemeCriterion("A1", 1)),
    )
    report = rec.reconcile(
        paper_questions=[_paper("1", marks=2)], scheme_questions=[scheme]
    )
    assert rec.CODE_CRITERION_CAPACITY_MISMATCH in _codes(report)
    assert report.held_questions == ("1",)


def test_criterion_total_below_maximum_is_a_warning():
    scheme = rec.SchemeQuestion(
        number="1",
        total=3,
        text="Solve the equation.",
        criteria=(rec.SchemeCriterion("M1", 1), rec.SchemeCriterion("A1", 1)),
    )
    report = rec.reconcile(
        paper_questions=[_paper("1", marks=3)], scheme_questions=[scheme]
    )
    assert rec.CODE_CRITERION_TOTAL_BELOW_MAX in _codes(report)
    finding = next(
        item for item in report.findings if item.code == rec.CODE_CRITERION_TOTAL_BELOW_MAX
    )
    assert finding.severity == rec.SEVERITY_WARNING
    assert report.readiness == rec.READINESS_READY_WITH_WARNINGS


def test_duplicate_criterion_is_reported():
    scheme = rec.SchemeQuestion(
        number="1",
        total=2,
        text="Solve the equation.",
        criteria=(rec.SchemeCriterion("M1", 1), rec.SchemeCriterion("M1", 1)),
    )
    report = rec.reconcile(
        paper_questions=[_paper("1", marks=2)], scheme_questions=[scheme]
    )
    assert rec.CODE_DUPLICATE_CRITERION in _codes(report)
    assert not report.paper_hold


def test_subquestion_mismatch():
    report = rec.reconcile(
        paper_questions=[_paper("1", marks=2, subparts=("a", "b"))],
        scheme_questions=[
            rec.SchemeQuestion(
                number="1",
                total=2,
                text="Solve the equation.",
                criteria=(rec.SchemeCriterion("M1", 1), rec.SchemeCriterion("A1", 1)),
                subparts=("a", "c"),
            )
        ],
    )
    assert rec.CODE_SUBQUESTION_MISMATCH in _codes(report)
    assert report.held_questions == ("1",)


def test_given_values_mismatch_is_a_warning():
    report = rec.reconcile(
        paper_questions=[_paper("1", text="Evaluate the expression from x = 4 to 7")],
        scheme_questions=[_scheme("1", text="Evaluate the expression from x = 5 to 7")],
    )
    assert rec.CODE_GIVEN_VALUES_MISMATCH in _codes(report)
    assert not report.paper_hold


def test_question_text_mismatch_holds_the_question():
    report = rec.reconcile(
        paper_questions=[_paper("1", marks=2, text="Explain why the reaction is exothermic")],
        scheme_questions=[_scheme("1", marks=2, text="Calculate the area of the circle")],
    )
    assert rec.CODE_QUESTION_TEXT_MISMATCH in _codes(report)
    assert report.held_questions == ("1",)


def test_document_identity_mismatch_holds_the_paper():
    report = rec.reconcile(
        paper_questions=[_paper("1")],
        scheme_questions=[_scheme("1")],
        paper_identity="AQA 8300 June 2024 Paper 1",
        scheme_identity="Edexcel 1MA1 June 2023 Paper 2",
    )
    assert rec.CODE_DOCUMENT_IDENTITY_MISMATCH in _codes(report)
    assert report.paper_hold
    assert report.readiness == rec.READINESS_PAPER_REVIEW


def test_unreadable_source_pages_hold_the_paper():
    report = rec.reconcile(
        paper_questions=[_paper("1")],
        scheme_questions=[_scheme("1")],
        unreadable_pages=(2, 5),
    )
    finding = next(
        item for item in report.findings if item.code == rec.CODE_SOURCE_UNREADABLE
    )
    assert finding.pages == (2, 5)
    assert report.paper_hold


def test_no_alignment_at_all_is_technically_unavailable():
    report = rec.reconcile(
        paper_questions=[_paper("9", text="Describe the water cycle")],
        scheme_questions=[_scheme("1", text="Calculate the area of the circle")],
    )
    assert report.matched == ()
    assert report.readiness == rec.READINESS_UNAVAILABLE


def test_audit_id_is_deterministic():
    report = rec.reconcile(
        paper_questions=[_paper("1"), _paper("2")],
        scheme_questions=[_scheme("1")],
    )
    again = rec.reconcile(
        paper_questions=[_paper("1"), _paper("2")],
        scheme_questions=[_scheme("1")],
    )
    assert [item.audit_id for item in report.findings] == [
        item.audit_id for item in again.findings
    ]


def test_record_is_json_shaped():
    report = rec.reconcile(
        paper_questions=[_paper("1"), _paper("2")],
        scheme_questions=[_scheme("1")],
    )
    record = report.record()
    assert record["readiness"] == report.readiness
    assert record["held_questions"] == ["2"]
    assert isinstance(record["findings"], list)
    assert record["findings"][0]["audit_id"]
    assert record["findings"][0]["scope"] in {
        rec.SCOPE_QUESTION,
        rec.SCOPE_PAPER,
        rec.SCOPE_DOCUMENT,
    }
