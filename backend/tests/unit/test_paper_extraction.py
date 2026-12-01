"""The question paper's own text, read conservatively and with its pages."""

from __future__ import annotations

from types import SimpleNamespace

from app.correction import paper_extraction
from app.correction.paper_extraction import SourcePage


def _criterion(question_id: str, code: str, *, answer: str | None = None, quote: str | None = None):
    return SimpleNamespace(
        question_id=question_id,
        code=code,
        marks=1,
        expected_answer=answer,
        source_quote=quote,
    )


def test_questions_are_segmented_with_their_marks_and_pages() -> None:
    extraction = paper_extraction.extract(
        [
            SourcePage(
                page_index=1,
                text=(
                    "1. Solve 3x + 5 = 20.  (2 marks)\n"
                    "\n"
                    "2. Solve the simultaneous equations\n"
                    "2x + y = 7 and x - y = 2.  (3 marks)\n"
                ),
            )
        ],
        document_id="doc-1",
        content_hash="a" * 64,
    )

    assert extraction.status == paper_extraction.STATUS_EXTRACTED
    assert [question.number for question in extraction.questions] == ["1", "2"]
    assert extraction.questions[0].marks == 2
    assert extraction.questions[0].pages == (1,)
    assert "3x + 5 = 20" in extraction.questions[0].text
    assert extraction.questions[1].marks == 3
    assert extraction.pages_with_text == (1,)
    assert extraction.trusted is True


def test_a_question_continued_on_the_next_page_keeps_both_pages() -> None:
    extraction = paper_extraction.extract(
        [
            SourcePage(page_index=1, text="1. A curve has equation y = x^2."),
            SourcePage(page_index=2, text="Show that the gradient is 2x.\n2. Solve x + 1 = 4."),
        ]
    )

    first = extraction.questions[0]
    assert first.number == "1"
    assert "Show that the gradient is 2x." in first.text
    assert first.pages == (1, 2)
    assert extraction.questions[1].pages == (2,)


def test_a_scanned_paper_is_reported_as_unreadable_not_empty() -> None:
    extraction = paper_extraction.extract(
        [SourcePage(page_index=1, text=None), SourcePage(page_index=2, text="   ")]
    )

    assert extraction.status == paper_extraction.STATUS_NO_TEXT_LAYER
    assert extraction.questions == ()
    assert extraction.pages_without_text == (1, 2)
    # A scan can never support "this question is missing from the paper".
    assert extraction.trusted is False
    assert extraction.warnings


def test_repeated_question_numbers_make_the_extraction_untrustworthy() -> None:
    extraction = paper_extraction.extract(
        [
            SourcePage(
                page_index=1,
                text="1. Solve x + 1 = 2.\n1. Solve x + 2 = 5.\n2. Expand (x + 1)^2.",
            )
        ]
    )

    assert extraction.ambiguous is True
    assert extraction.trusted is False
    assert any("appear more than once" in warning for warning in extraction.warnings)


def test_text_without_recognisable_numbering_is_not_guessed() -> None:
    extraction = paper_extraction.extract(
        [SourcePage(page_index=1, text="Instructions to candidates: answer all questions.")]
    )

    assert extraction.status == paper_extraction.STATUS_NO_QUESTIONS
    assert extraction.questions == ()
    assert extraction.trusted is False


def test_subparts_are_recorded_without_inventing_hierarchy() -> None:
    extraction = paper_extraction.extract(
        [
            SourcePage(
                page_index=1,
                text="1. Solve the following.  (4 marks)\n(a) 2x = 8\n(b) 3x = 9\n",
            )
        ]
    )

    assert extraction.questions[0].subparts == ("a", "b")


def test_the_blueprint_supplies_marks_the_paper_did_not_print() -> None:
    extraction = paper_extraction.extract([SourcePage(page_index=1, text="1. Solve x + 1 = 2.")])
    merged = extraction.paper_questions([("1", 4, None, "1"), ("2", 3, None, "2")])

    assert merged[0].number == "1"
    assert merged[0].marks == 4
    assert merged[0].text
    # A leaf the paper did not yield keeps its structural identity and no text.
    assert merged[1].number == "2"
    assert merged[1].text is None
    assert merged[1].marks == 3


def test_a_printed_mark_total_is_preferred_over_the_blueprint() -> None:
    extraction = paper_extraction.extract(
        [SourcePage(page_index=1, text="1. Solve x + 1 = 2.  (5 marks)")]
    )
    merged = extraction.paper_questions([("1", 2, None, "1")])

    assert merged[0].marks == 5


def test_scheme_rows_are_grounded_against_the_scheme_document() -> None:
    pages = [
        SourcePage(
            page_index=3,
            text="1(a) M1 x = 5\nA1  x=5\n(b) A1 y = 2",
        )
    ]
    grounding = paper_extraction.ground_scheme(
        pages,
        [
            _criterion("1", "A1", answer="x = 5", quote="x = 5"),
            _criterion("1", "M1", quote="x = 5"),
            # A transcribed sign that is not in the document must be visible.
            _criterion("1", "A2", quote="x = -5"),
        ],
    )

    assert grounding.available is True
    assert grounding.partial is False
    assert grounding.checked == 3
    assert [item.code for item in grounding.ungrounded] == ["A2"]


def test_a_truncated_scheme_page_cannot_disprove_a_transcription() -> None:
    grounding = paper_extraction.ground_scheme(
        [
            SourcePage(
                page_index=1,
                text="x = 5\n" + "q" * paper_extraction.TEXT_EXCERPT_LIMIT,
            )
        ],
        [_criterion("1", "A1", quote="x = 7")],
    )

    assert grounding.available is True
    assert grounding.partial is True
    # The quote was not found, but the page may be cut off: no claim is made.
    assert grounding.ungrounded == ()


def test_a_scheme_without_a_text_layer_cannot_be_grounded() -> None:
    grounding = paper_extraction.ground_scheme(
        [SourcePage(page_index=1, text=None)], [_criterion("1", "A1", quote="x = 5")]
    )

    assert grounding.available is False
    assert grounding.ungrounded == ()
    assert grounding.pages_without_text == (1,)


def test_a_page_at_the_storage_limit_is_reported_as_possibly_truncated() -> None:
    # Ingestion stores at most 4000 characters; a page at the limit cannot be
    # distinguished from a page whose trailing content was dropped.
    prefix = "1. Solve 3x + 5 = 20.  (2 marks)\n"
    at_limit = prefix + "x" * (paper_extraction.TEXT_EXCERPT_LIMIT - len(prefix))
    assert len(at_limit) == paper_extraction.TEXT_EXCERPT_LIMIT
    extraction = paper_extraction.extract([SourcePage(page_index=1, text=at_limit)])

    assert extraction.incomplete_pages == (1,)
    assert extraction.questions[0].complete is False
    assert extraction.trusted is False
    assert any("stored-text limit" in warning for warning in extraction.warnings)


def test_a_short_page_is_complete_and_a_truncated_page_does_not_hide_it() -> None:
    prefix = "2. Expand (x + 2)(x - 3).\n"
    at_limit = prefix + "y" * (paper_extraction.TEXT_EXCERPT_LIMIT - len(prefix))
    extraction = paper_extraction.extract(
        [
            SourcePage(page_index=1, text="1. Solve x + 1 = 2.  (2 marks)"),
            SourcePage(page_index=2, text=at_limit),
            SourcePage(page_index=3, text="3. Simplify 3x + 2x."),
        ]
    )

    # The complete pages still yield their questions; the cut-off page's own
    # question is the only one marked incomplete.
    assert [question.number for question in extraction.questions] == ["1", "2", "3"]
    assert [question.complete for question in extraction.questions] == [True, False, True]
    assert extraction.incomplete_pages == (2,)
    assert extraction.trusted is False


def test_a_mixed_document_keeps_the_scanned_page_visible() -> None:
    extraction = paper_extraction.extract(
        [
            SourcePage(page_index=1, text="1. Solve x + 1 = 2.  (2 marks)"),
            SourcePage(page_index=2, text=None),
        ]
    )

    assert [question.number for question in extraction.questions] == ["1"]
    assert extraction.pages_with_text == (1,)
    assert extraction.pages_without_text == (2,)
    # One readable page does not make the document fully readable.
    assert extraction.pages_without_text


def test_an_incomplete_question_withholds_its_text_from_comparison() -> None:
    extraction = paper_extraction.extract(
        [
            SourcePage(
                page_index=1,
                text="1. Solve 3x + 5 = 20.  " + "z" * paper_extraction.TEXT_EXCERPT_LIMIT,
            )
        ]
    )
    merged = extraction.paper_questions([("1", 2, None, "1")])

    assert merged[0].text is None
    assert merged[0].marks == 2


def test_extraction_record_carries_provenance_without_inventing_regions() -> None:
    extraction = paper_extraction.extract(
        [SourcePage(page_index=2, text="1. Solve x + 1 = 2.", page_id="page-2")],
        document_id="doc-9",
        content_hash="b" * 64,
    )
    record = extraction.record()

    assert record["document_id"] == "doc-9"
    assert record["content_hash"] == "b" * 64
    assert record["method"] == paper_extraction.METHOD_TEXT_LAYER
    assert record["pipeline_version"] == paper_extraction.PIPELINE_VERSION
    assert record["questions"][0]["pages"] == [2]
    # No bounding box is claimed: page text carries none.
    assert "bbox" not in str(record)
