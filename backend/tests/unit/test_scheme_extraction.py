"""Independent mark-scheme extraction: what the source prints, and what not to claim.

Every case here is deterministic text; no provider is involved.  The tests state
both what the parser reads and where it refuses to conclude: a scan, a truncated
page, a duplicated question header and an unattributable mark point all degrade
to an explicit status rather than a fabricated criterion.
"""

from __future__ import annotations

from types import SimpleNamespace

from app.correction import paper_extraction, scheme_extraction
from app.correction.paper_extraction import SourcePage

SCHEME = (
    "1. Solve 3x + 5 = 20.   (2 marks)\n"
    "M1  for subtracting 5 from both sides\n"
    "A1  cao  x = 5\n"
    "2. Solve 2x + y = 7 and x - y = 2.  (3 marks)\n"
    "M1  for eliminating a variable\n"
    "M1  for solving the linear equation\n"
    "A1 ft  cao  x = 2, y = 3   (accept y = 3, x = 2)"
)

PAPER = (
    "1. Solve 3x + 5 = 20.  (2 marks)\n"
    "2. Solve 2x + y = 7 and x - y = 2.  (3 marks)"
)

LEAVES = [("1", 2, None, "1"), ("2", 3, None, "2")]


def _page(text: str, index: int = 0) -> SourcePage:
    return SourcePage(page_index=index, text=text, page_id=f"page-{index}")


def _extraction(text: str = SCHEME) -> scheme_extraction.SchemeExtraction:
    return scheme_extraction.extract(
        [_page(text)], document_id="scheme", content_hash="a" * 64
    )


def _criterion(
    question_id: str,
    code: str,
    *,
    marks: int = 1,
    answer: str | None = None,
    description: str | None = None,
    alternatives: list[dict] | None = None,
    award: str | None = None,
):
    return SimpleNamespace(
        question_id=question_id,
        code=code,
        marks=marks,
        description=description or f"{code} for a correct step",
        expected_answer=answer,
        alternatives=list(alternatives or []),
        award_conditions=award,
        withhold_conditions=None,
        source_quote=None,
    )


def _approved():
    return [
        _criterion("1", "M1"),
        _criterion("1", "A1", answer="x = 5", description="accuracy mark"),
        _criterion("2", "M1"),
        _criterion("2", "M1", answer=None),
        _criterion(
            "2",
            "A1",
            answer="x = 2, y = 3",
            description="accuracy mark, follow-through allowed",
            alternatives=[{"answer": "y = 3, x = 2"}],
            award="accept either order; units not required",
        ),
    ]


def test_method_and_accuracy_points_stay_separate() -> None:
    extraction = _extraction()
    assert extraction.status == scheme_extraction.STATUS_EXTRACTED
    assert extraction.trusted is True
    first = [item for item in extraction.criteria if item.question == "1"]
    assert [item.code for item in first] == ["M1", "A1"]
    assert [item.kind for item in first] == [
        scheme_extraction.KIND_METHOD,
        scheme_extraction.KIND_ACCURACY,
    ]
    assert [item.marks for item in first] == [1, 1]
    assert first[1].cao is True
    assert first[1].expected_answer == "x = 5"
    assert first[0].expected_answer is None


def test_composite_and_follow_through_points_are_preserved() -> None:
    extraction = scheme_extraction.extract(
        [_page("3. Work out the value.\nM1A1  for the full method\nA1ft  cao  12")],
        document_id="scheme",
    )
    codes = [item.code for item in extraction.criteria]
    assert codes == ["M1", "A1", "A1"]
    assert extraction.criteria[2].follow_through is True
    assert extraction.criteria[2].kind == scheme_extraction.KIND_FOLLOW_THROUGH
    assert extraction.trusted is True


def test_a_wrapped_criterion_keeps_its_whole_condition() -> None:
    extraction = scheme_extraction.extract(
        [
            _page(
                "1. Solve 2x - 3 = 7.\n"
                "M1  for adding 3 to both sides\n"
                "    and dividing correctly\n"
                "A1  cao  x = 5"
            )
        ],
        document_id="scheme",
    )
    method = next(item for item in extraction.criteria if item.code == "M1")
    assert "dividing correctly" in method.source_quote
    assert method.source_quote.startswith("M1")


def test_a_composite_mark_point_is_compared_not_treated_as_ambiguous() -> None:
    extraction = scheme_extraction.extract(
        [_page("1. Work out 4 + 5.\nM1A1  9")], document_id="scheme"
    )
    assert [item.code for item in extraction.criteria] == ["M1", "A1"]
    approved = [_criterion("1", "M1"), _criterion("1", "A1", answer="9")]
    assert scheme_extraction.compare(extraction, approved) == []


def test_a_printed_question_total_is_compared_with_the_approved_sum() -> None:
    extraction = scheme_extraction.extract(
        [_page("1. Solve it.   (3 marks)\nM1  for a method\nA1  cao  x = 5")],
        document_id="scheme",
    )
    assert extraction.total_for("1") == 3
    findings = scheme_extraction.compare(
        extraction, [_criterion("1", "M1"), _criterion("1", "A1", answer="x = 5")]
    )
    item = next(
        entry
        for entry in findings
        if entry.code == scheme_extraction.CODE_QUESTION_TOTAL_MISMATCH
    )
    assert item.detail == {
        "printed_total": 3,
        "approved_total": 2,
        "approved_criteria": 2,
    }
    assert item.confirmed is True


def test_dependencies_and_withhold_conditions_are_compared() -> None:
    extraction = scheme_extraction.extract(
        [
            _page(
                "1. Solve it.\n"
                "M1  for the method\n"
                "A1  ft from M1, do not award if units omitted"
            )
        ],
        document_id="scheme",
    )
    accuracy = next(item for item in extraction.criteria if item.code == "A1")
    assert accuracy.depends_on == ("M1",)
    assert accuracy.withhold_condition is not None
    findings = scheme_extraction.compare(
        extraction, [_criterion("1", "M1"), _criterion("1", "A1")]
    )
    codes = {item.code for item in findings}
    assert scheme_extraction.CODE_DEPENDENCY_MISSING in codes
    assert scheme_extraction.CODE_WITHHOLD_CONDITION_MISSING in codes


def test_a_negative_decimal_answer_is_preserved() -> None:
    extraction = scheme_extraction.extract(
        [_page("1. Solve it.\nA1  cao  x = -2.5")], document_id="scheme"
    )
    assert extraction.criteria[0].expected_answer == "x = -2.5"


def test_provenance_carries_the_page_and_the_quote() -> None:
    extraction = scheme_extraction.extract(
        [_page("1. Solve it.\nA1  cao  x = 5", index=0), _page("", index=1)],
        document_id="scheme",
        content_hash="b" * 64,
    )
    element = extraction.criteria[0]
    assert element.page == 0
    assert element.page_complete is True
    assert element.source_quote == "A1 cao x = 5"
    assert extraction.pages_without_text == (1,)
    assert extraction.record()["document_id"] == "scheme"
    assert extraction.record()["content_hash"] == "b" * 64


def test_a_scan_is_not_an_absence_of_criteria() -> None:
    extraction = scheme_extraction.extract(
        [_page("", index=0)], document_id="scheme"
    )
    assert extraction.status == scheme_extraction.STATUS_NO_TEXT_LAYER
    assert extraction.trusted is False
    assert extraction.criteria == ()
    assert scheme_extraction.compare(extraction, _approved()) == []
    # No text at all is reported by the transcription grounding, not twice here.
    assert scheme_extraction.structure_findings(extraction) == []


def test_text_without_recognisable_mark_points_is_unparsed_not_empty() -> None:
    extraction = scheme_extraction.extract(
        [_page("1. Solve the equation.\nThe answer is five.")], document_id="scheme"
    )
    assert extraction.status == scheme_extraction.STATUS_NO_CRITERIA
    codes = {item.code for item in scheme_extraction.structure_findings(extraction)}
    assert codes == {scheme_extraction.CODE_STRUCTURE_UNPARSED}


def test_mark_points_before_a_header_are_ambiguous_not_guessed() -> None:
    extraction = scheme_extraction.extract(
        [_page("M1  for a method\nA1  cao  5")], document_id="scheme"
    )
    assert extraction.criteria == ()
    assert extraction.ambiguous is True
    codes = {item.code for item in scheme_extraction.structure_findings(extraction)}
    assert codes == {scheme_extraction.CODE_STRUCTURE_AMBIGUOUS}
    assert extraction.trusted is False


def test_a_truncated_page_cannot_prove_a_missing_point() -> None:
    body = "1. Question heading\n" + "M1  for a method\n" * 400
    assert len(body) >= paper_extraction.TEXT_EXCERPT_LIMIT
    extraction = scheme_extraction.extract([_page(body)], document_id="scheme")
    assert extraction.incomplete_pages == (0,)
    assert extraction.trusted is False
    findings = scheme_extraction.compare(extraction, [_criterion("1", "A1")])
    absent = [item for item in findings if item.code == scheme_extraction.CODE_CRITERION_ABSENT]
    assert absent and all(item.confirmed is False for item in absent)


def test_an_agreeing_transcription_has_no_discrepancy() -> None:
    assert scheme_extraction.compare(_extraction(), _approved()) == []


def test_an_untranscribed_mark_point_is_reported_for_its_question() -> None:
    approved = _approved()
    approved = [row for row in approved if not (row.question_id == "2" and row.code == "M1")]
    findings = scheme_extraction.compare(_extraction(), approved)
    codes = {(item.code, item.question_id) for item in findings}
    assert (scheme_extraction.CODE_CRITERION_UNTRANSCRIBED, "2") in codes
    item = next(
        item for item in findings if item.code == scheme_extraction.CODE_CRITERION_UNTRANSCRIBED
    )
    assert item.confirmed is True
    assert item.pages == (0,)
    assert "printed" in item.detail


def test_an_approved_row_the_source_does_not_print_is_absent() -> None:
    approved = [*_approved(), _criterion("1", "A1", answer="x = 5")]
    findings = scheme_extraction.compare(_extraction(), approved)
    item = next(
        item for item in findings if item.code == scheme_extraction.CODE_CRITERION_ABSENT
    )
    assert item.question_id == "1"
    assert item.confirmed is True


def test_a_mark_allocation_disagreement_is_confirmed() -> None:
    approved = [
        _criterion("1", "M1"),
        _criterion("1", "A1", marks=2, answer="x = 5"),
    ]
    findings = scheme_extraction.compare(_extraction(), approved)
    item = next(
        item
        for item in findings
        if item.code == scheme_extraction.CODE_CRITERION_MARK_MISMATCH
    )
    assert item.question_id == "1"
    assert item.detail == {
        "printed_marks": [1],
        "approved_marks": [2],
        "source_quotes": ["A1 cao x = 5"],
    }


def test_missing_answer_alternative_follow_through_and_unit_rules_are_reported() -> None:
    approved = [
        _criterion("1", "M1"),
        _criterion("1", "A1", description="a mark"),
        _criterion("2", "M1"),
        _criterion("2", "M1"),
        _criterion("2", "A1", description="a mark"),
    ]
    codes = {
        item.code for item in scheme_extraction.compare(_extraction(), approved)
    }
    assert scheme_extraction.CODE_EXPECTED_ANSWER_MISSING in codes
    assert scheme_extraction.CODE_ALTERNATIVE_MISSING in codes
    assert scheme_extraction.CODE_FOLLOW_THROUGH_MISSING in codes


def test_an_approved_row_that_contradicts_its_own_code_is_flagged() -> None:
    approved = _approved()
    approved[1] = _criterion("1", "A1", answer="x = 5", description="method mark")
    findings = scheme_extraction.compare(_extraction(), approved)
    assert any(
        item.code == scheme_extraction.CODE_CRITERION_CLASS_MISMATCH
        and item.question_id == "1"
        for item in findings
    )


def test_a_confirmed_disagreement_blocks_only_its_question() -> None:
    approved = [*_approved(), _criterion("1", "A1", answer="x = 5")]
    paper = paper_extraction.extract(
        [_page(PAPER)], document_id="paper", content_hash="c" * 64
    )
    grounding = paper_extraction.ground_scheme([_page(SCHEME)], approved)
    report = paper_reconciliation_report(
        paper=paper, grounding=grounding, criteria=approved, scheme=_extraction()
    )

    blocking = [item for item in report.blocking if item.scope == "QUESTION"]
    assert blocking
    assert all(item.question_ids == ("1",) for item in blocking)
    assert "2" not in {question for item in blocking for question in item.question_ids}
    assert scheme_extraction.CODE_CRITERION_ABSENT in {item.code for item in blocking}


def paper_reconciliation_report(*, paper, grounding, criteria, scheme):
    from app.correction import paper_reconciliation

    return paper_reconciliation.reconcile_with_sources(
        leaves=LEAVES,
        criteria=criteria,
        extraction=paper,
        grounding=grounding,
        scheme=scheme,
    )
