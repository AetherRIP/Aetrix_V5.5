"""Source-level reconciliation: what the paper itself says against the scheme."""

from __future__ import annotations

from types import SimpleNamespace

from app.correction import paper_extraction, paper_reconciliation, reconciliation
from app.correction.paper_extraction import SourcePage

#: A two-question paper and a scheme that agrees with it, used by most cases.
PAPER_TWO = (
    "1. Solve 3x + 5 = 20.  (2 marks)\n"
    "2. Solve 2x + y = 7 and x - y = 2.  (3 marks)"
)
PAPER_SECOND_ONLY = "2. Solve 2x + y = 7 and x - y = 2. (3 marks)"
SCHEME_TEXT = "x = 5\nx = 2, y = 3"

LEAVES = [("1", 2, None, "1"), ("2", 3, None, "2")]


def _criterion(
    question_id: str,
    code: str,
    *,
    marks: int = 1,
    answer: str | None = None,
    quote: str | None = None,
):
    return SimpleNamespace(
        question_id=question_id,
        code=code,
        marks=marks,
        description=f"{code} for a correct step",
        expected_answer=answer,
        source_quote=quote,
    )


def _criteria():
    return [
        _criterion("1", "M1"),
        _criterion("1", "A1", answer="x = 5", quote="x = 5"),
        _criterion("2", "M1"),
        _criterion("2", "M2"),
        _criterion("2", "A1", answer="x = 2, y = 3", quote="x = 2, y = 3"),
    ]


def _report(*, paper_pages, scheme_pages=None, leaves=LEAVES, criteria=None):
    extraction = paper_extraction.extract(paper_pages, document_id="paper", content_hash="c" * 64)
    grounding = paper_extraction.ground_scheme(
        scheme_pages if scheme_pages is not None else [],
        criteria if criteria is not None else _criteria(),
    )
    return paper_reconciliation.reconcile_with_sources(
        leaves=leaves,
        criteria=criteria if criteria is not None else _criteria(),
        extraction=extraction,
        grounding=grounding,
    )


def _codes(report) -> list[str]:
    return [finding.code for finding in report.findings]


def test_a_readable_paper_that_matches_leaves_no_source_finding() -> None:
    report = _report(
        paper_pages=[SourcePage(page_index=1, text=PAPER_TWO)],
        scheme_pages=[SourcePage(page_index=1, text=SCHEME_TEXT)],
    )

    assert report.findings == ()
    assert report.paper_hold is False
    assert report.readiness == reconciliation.READINESS_READY


def test_a_scan_is_reported_as_an_unverified_check_not_a_match() -> None:
    report = _report(paper_pages=[SourcePage(page_index=1, text=None)])

    unavailable = [
        finding
        for finding in report.findings
        if finding.code == reconciliation.CODE_PAPER_TEXT_LAYER_UNAVAILABLE
    ]
    assert len(unavailable) == 1
    assert unavailable[0].severity == reconciliation.SEVERITY_INFO
    assert unavailable[0].detail["outcome"] == paper_reconciliation.OUTCOME_UNVERIFIABLE
    # A scan is a limitation of this check, not an error in the paper.
    assert report.paper_hold is False
    assert report.readiness != reconciliation.READINESS_READY


def test_a_question_absent_from_a_trusted_paper_holds_only_that_question() -> None:
    report = _report(
        paper_pages=[SourcePage(page_index=1, text=PAPER_SECOND_ONLY)],
        scheme_pages=[SourcePage(page_index=1, text=SCHEME_TEXT)],
    )

    absent = [
        finding
        for finding in report.findings
        if finding.code == reconciliation.CODE_PAPER_QUESTION_ABSENT
    ]
    assert len(absent) == 1
    assert absent[0].question_ids == ("1",)
    assert absent[0].severity == reconciliation.SEVERITY_BLOCKING
    assert report.held_questions == ("1",)
    # Question 2 is untouched: a local gap is not a paper hold.
    assert report.paper_hold is False
    assert report.readiness == reconciliation.READINESS_QUESTION_REVIEW


def test_an_untrustworthy_extraction_cannot_declare_a_question_missing() -> None:
    report = _report(paper_pages=[SourcePage(page_index=1, text="Instructions only.")])

    absent = [
        finding
        for finding in report.findings
        if finding.code == reconciliation.CODE_PAPER_QUESTION_ABSENT
    ]
    assert {finding.question_ids for finding in absent} == {("1",), ("2",)}
    assert all(finding.severity == reconciliation.SEVERITY_WARNING for finding in absent)
    assert all(finding.detail["trusted"] is False for finding in absent)
    assert report.held_questions == ()
    assert report.paper_hold is False


def test_a_printed_mark_that_differs_from_the_blueprint_is_visible() -> None:
    report = _report(
        paper_pages=[
            SourcePage(
                page_index=1,
                text="1. Solve 3x + 5 = 20.  (3 marks)\n2. Solve 2x + y = 7.  (3 marks)",
            )
        ],
        scheme_pages=[SourcePage(page_index=1, text=SCHEME_TEXT)],
    )

    drift = [
        finding
        for finding in report.findings
        if finding.code == reconciliation.CODE_PAPER_MARK_DRIFT
    ]
    assert len(drift) == 1
    assert drift[0].question_ids == ("1",)
    assert drift[0].detail["paper_marks"] == 3
    assert drift[0].detail["blueprint_marks"] == 2


def test_a_question_the_blueprint_does_not_list_is_not_marked() -> None:
    report = _report(
        paper_pages=[
            SourcePage(
                page_index=1,
                text=(
                    "1. Solve 3x + 5 = 20.  (2 marks)\n"
                    "2. Solve 2x + y = 7.  (3 marks)\n"
                    "3. Expand (x + 1)^2.  (1 mark)"
                ),
            )
        ],
        scheme_pages=[SourcePage(page_index=1, text=SCHEME_TEXT)],
    )

    extra = [
        finding
        for finding in report.findings
        if finding.code == reconciliation.CODE_PAPER_EXTRA_QUESTION
    ]
    assert len(extra) == 1
    assert "3" in extra[0].message
    assert report.paper_hold is False


def test_an_ungrounded_scheme_row_is_reported_against_its_question() -> None:
    criteria = _criteria()
    criteria[1] = _criterion("1", "A1", answer="x = 7", quote="x = 7")
    report = _report(
        paper_pages=[SourcePage(page_index=1, text=PAPER_TWO)],
        scheme_pages=[SourcePage(page_index=1, text=SCHEME_TEXT)],
        criteria=criteria,
    )

    ungrounded = [
        finding
        for finding in report.findings
        if finding.code == reconciliation.CODE_SCHEME_TRANSCRIPTION_UNGROUNDED
    ]
    assert len(ungrounded) == 1
    assert ungrounded[0].question_ids == ("1",)
    assert ungrounded[0].detail["claim"] == "x = 7"
    assert ungrounded[0].severity == reconciliation.SEVERITY_WARNING
    # The transcribed answer also disagrees with the paper's mathematics, which
    # the structural comparison already reports for that question only.
    assert set(report.held_questions) <= {"1"}


def test_a_truncated_page_prevents_a_confident_missing_question() -> None:
    truncated = "1. Solve 3x + 5 = 20.  (2 marks)\n" + "x" * (
        paper_extraction.TEXT_EXCERPT_LIMIT
    )
    report = _report(
        paper_pages=[
            SourcePage(page_index=1, text=truncated),
            SourcePage(page_index=2, text="2. Solve 2x + y = 7 and x - y = 2. (3 marks)"),
        ],
        leaves=[("1", 2, None, "1"), ("2", 3, None, "2"), ("3", 1, None, "3")],
        criteria=[*_criteria(), _criterion("3", "M1", marks=1)],
        scheme_pages=[SourcePage(page_index=1, text=SCHEME_TEXT)],
    )

    codes = _codes(report)
    assert reconciliation.CODE_PAPER_EXTRACTION_INCOMPLETE in codes
    absent = [
        finding
        for finding in report.findings
        if finding.code == reconciliation.CODE_PAPER_QUESTION_ABSENT
    ]
    assert [finding.question_ids for finding in absent] == [("3",)]
    assert absent[0].severity == reconciliation.SEVERITY_WARNING
    assert absent[0].detail["trusted"] is False
    assert report.held_questions == ()
    assert report.paper_hold is False


def test_a_truncated_scheme_page_is_unverifiable_not_a_discrepancy() -> None:
    report = _report(
        paper_pages=[SourcePage(page_index=1, text=PAPER_TWO)],
        scheme_pages=[
            SourcePage(
                page_index=1,
                text="x = 5\n" + "q" * paper_extraction.TEXT_EXCERPT_LIMIT,
            )
        ],
    )

    codes = _codes(report)
    assert reconciliation.CODE_SCHEME_TEXT_LAYER_PARTIAL in codes
    assert reconciliation.CODE_SCHEME_TRANSCRIPTION_UNGROUNDED not in codes


def test_a_scheme_without_text_makes_grounding_explicitly_unavailable() -> None:
    report = _report(
        paper_pages=[SourcePage(page_index=1, text=PAPER_TWO)],
        scheme_pages=[SourcePage(page_index=1, text=None)],
    )

    unavailable = [
        finding
        for finding in report.findings
        if finding.code == reconciliation.CODE_SCHEME_TEXT_LAYER_UNAVAILABLE
    ]
    assert len(unavailable) == 1
    assert unavailable[0].detail["outcome"] == paper_reconciliation.OUTCOME_UNVERIFIABLE
    assert unavailable[0].severity == reconciliation.SEVERITY_INFO
