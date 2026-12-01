"""One realistic paper, from source text to the decision it produces.

This is the acceptance seam the individual modules are judged by.  A digital
question paper and a digital scheme are read independently, the scheme's printed
mark points are compared with the approved transcription, and the consequence is
attached to the question it concerns — not to the paper.  A scanned page and a
truncated page are present so the uncertainty path is exercised in the same
document rather than in a separate fixture.

No provider is involved and nothing is mocked: the same functions the pipeline
calls are called here.
"""

from __future__ import annotations

import uuid

from app.correction import (
    paper_extraction,
    paper_reconciliation,
    reconciliation,
    resolutions,
    scheme_extraction,
)
from app.correction.paper_extraction import SourcePage

PAPER_PAGE_1 = (
    "1. Solve 3x + 5 = 20.  (2 marks)\n"
    "2. Solve 2x + y = 7 and x - y = 2.  (2 marks)"
)
#: A scanned page: stored, but with no text layer.
PAPER_PAGE_2 = ""
#: A page whose stored text reaches the ingestion limit, so its tail is unknown.
PAPER_PAGE_3 = "3. Work out 4 + 5.\n" + ("M1 for a method\n" * 400)

SCHEME = (
    "1. Solve 3x + 5 = 20.  (2 marks)\n"
    "M1  for subtracting 5 from both sides\n"
    "A1  cao  x = 5\n"
    "2. Solve 2x + y = 7 and x - y = 2.  (2 marks)\n"
    "M1  for eliminating a variable\n"
    "A1  ft cao  x = 2, y = 3   (accept y = 3, x = 2)"
)

LEAVES = [("1", 2, None, "1"), ("2", 2, None, "2")]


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
    return type(
        "Criterion",
        (),
        {
            "id": uuid.uuid4(),
            "question_id": question_id,
            "code": code,
            "marks": marks,
            "description": description or f"{code} for a correct step",
            "expected_answer": answer,
            "alternatives": list(alternatives or []),
            "award_conditions": award,
            "withhold_conditions": None,
            "source_quote": None,
            "question_text": None,
        },
    )()


def _approved():
    return [
        _criterion("1", "M1"),
        _criterion("1", "A1", answer="x = 5", description="accuracy mark"),
        # A transcription error: the scheme prints one A1 for question 1.
        _criterion("1", "A1", answer="x = 5", description="accuracy mark"),
        _criterion("2", "M1"),
        _criterion(
            "2",
            "A1",
            answer="x = 2, y = 3",
            description="accuracy mark, follow-through allowed",
            alternatives=[{"answer": "y = 3, x = 2"}],
            award="accept either order",
        ),
    ]


def _report():
    extraction = paper_extraction.extract(
        [
            SourcePage(page_index=1, text=PAPER_PAGE_1),
            SourcePage(page_index=2, text=PAPER_PAGE_2),
            SourcePage(page_index=3, text=PAPER_PAGE_3),
        ],
        document_id="paper",
        content_hash="a" * 64,
    )
    scheme = scheme_extraction.extract(
        [SourcePage(page_index=1, text=SCHEME)],
        document_id="scheme",
        content_hash="b" * 64,
    )
    grounding = paper_extraction.ground_scheme(
        [SourcePage(page_index=1, text=SCHEME)], _approved()
    )
    report = paper_reconciliation.reconcile_with_sources(
        leaves=LEAVES,
        criteria=_approved(),
        extraction=extraction,
        grounding=grounding,
        scheme=scheme,
    )
    return extraction, scheme, report


def test_the_source_documents_are_read_with_their_limits_stated() -> None:
    extraction, scheme, _ = _report()

    assert extraction.status == paper_extraction.STATUS_EXTRACTED
    assert extraction.pages_without_text == (2,)
    assert extraction.incomplete_pages == (3,)
    assert extraction.text_sources == {paper_extraction.METHOD_TEXT_LAYER: 2}

    assert scheme.status == scheme_extraction.STATUS_EXTRACTED
    assert scheme.total_for("1") == 2
    assert scheme.total_for("2") == 2
    assert [item.code for item in scheme.by_question()["2"]] == ["M1", "A1"]


def test_the_transcription_error_blocks_only_its_question() -> None:
    _, _, report = _report()

    blocking = [item for item in report.blocking if item.scope == reconciliation.SCOPE_QUESTION]
    assert blocking, "the extra approved A1 must block question 1"
    assert {question for item in blocking for question in item.question_ids} == {"1"}
    assert reconciliation.CODE_PAPER_QUESTION_ABSENT not in {item.code for item in report.blocking}
    assert scheme_extraction.CODE_CRITERION_ABSENT in {item.code for item in blocking}
    assert scheme_extraction.CODE_QUESTION_TOTAL_MISMATCH in {item.code for item in blocking}

    # Question 2 agrees with the source: a defect in question 1 did not spread.
    assert all("2" not in item.question_ids for item in report.blocking)
    # A question-scoped defect is not a paper hold, and only question 1 is held.
    assert report.paper_hold is False
    assert report.held_questions == ("1",)


def test_the_scanned_and_truncated_pages_are_unverifiable_not_defects() -> None:
    _, _, report = _report()

    codes = {item.code for item in report.findings}
    assert reconciliation.CODE_PAPER_EXTRACTION_INCOMPLETE in codes
    incomplete = next(
        item
        for item in report.findings
        if item.code == reconciliation.CODE_PAPER_EXTRACTION_INCOMPLETE
    )
    assert incomplete.detail["outcome"] == paper_reconciliation.OUTCOME_UNVERIFIABLE
    assert incomplete.severity != reconciliation.SEVERITY_BLOCKING
    assert 3 in incomplete.pages

    # The scanned page is visible as unread, and no absence is claimed from it.
    assert all(
        item.detail.get("outcome") != paper_reconciliation.OUTCOME_CONFIRMED_DISCREPANCY
        for item in report.findings
        if 2 in item.pages
    )


def test_a_dismissal_belongs_to_the_exact_source_it_was_made_against() -> None:
    first = resolutions.source_identity(
        scheme_version_id=uuid.uuid4(),
        blueprint_version_id=uuid.uuid4(),
        scheme_content_hash="b" * 64,
        blueprint_content_hash="c" * 64,
        paper_content_hash="a" * 64,
        code=scheme_extraction.CODE_CRITERION_ABSENT,
        subject="1",
    )
    reingested = resolutions.source_identity(
        scheme_version_id=uuid.uuid4(),
        blueprint_version_id=uuid.uuid4(),
        scheme_content_hash="b" * 64,
        blueprint_content_hash="c" * 64,
        paper_content_hash="d" * 64,
        code=scheme_extraction.CODE_CRITERION_ABSENT,
        subject="1",
    )
    assert first != reingested
    # A corrected scheme produces its own identity too, so the old dismissal
    # cannot suppress the new finding.
    corrected = resolutions.source_identity(
        scheme_version_id=uuid.uuid4(),
        blueprint_version_id=uuid.uuid4(),
        scheme_content_hash="e" * 64,
        blueprint_content_hash="c" * 64,
        paper_content_hash="a" * 64,
        code=scheme_extraction.CODE_CRITERION_ABSENT,
        subject="1",
    )
    assert corrected != first
