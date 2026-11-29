"""A transcribed scheme must not be rejected for how it spells its questions.

The blueprint and the criteria are two independent readings of the same scanned
pages, and they do not agree on identifier decoration: one run writes ``1(a)``,
another ``1a``.  The coverage check is about the rules — every leaf, exactly the
paper's marks — so only the spelling is reconciled before it runs.  These tests
use the structure of the Ch2L3 "Simplifying Expressions" scheme the production
attempt used (items with parts ``(a)``/``(d)`` and ``37a``/``37b``), and they pin
the things that must still be refused: a missing question, a wrong mark sum, a
parent standing in for its parts, an identifier that could mean two leaves, and
a scheme page that would be sent as nothing.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from app.core.config import get_settings
from app.core.errors import AppError, ErrorCode
from app.correction.scheme_criteria import (
    canonical_question_id,
    iter_criteria,
    resolve_question_ids,
    validate,
    with_resolved_question_ids,
)
from app.services.scheme_criteria import MAX_IMAGE_PAGES, SchemeCriteriaService


def _structure() -> dict:
    """The paper's scoreable leaves, in the shape the blueprint stores."""

    def question(question_id: str, marks: int, subquestions: list[tuple[str, int]]) -> dict:
        return {
            "question_id": question_id,
            "max_marks": marks,
            "excluded": False,
            "subquestions": [
                {"question_id": sub, "max_marks": sub_marks, "excluded": False}
                for sub, sub_marks in subquestions
            ],
        }

    return {
        "paper_code": "CH2L3",
        "questions": [
            question("1", 3, [("1a", 1), ("1d", 2)]),
            question("2", 1, []),
            question("3", 2, []),
            question("16", 3, [("16b", 1), ("16d", 2)]),
            question("37", 6, [("37a", 3), ("37b", 3)]),
        ],
        "total_marks": 15,
    }


#: One printed mark point per leaf, with the marks the paper carries.
_LEAF_MARKS = {"1a": 1, "1d": 2, "2": 1, "3": 2, "16b": 1, "16d": 2, "37a": 3, "37b": 3}


def _reply(spelling: dict[str, str], *, marks: dict[str, int] | None = None) -> dict:
    """The model's document, with ``spelling`` replacing the blueprint ids."""

    override = marks or {}
    questions = []
    for leaf, leaf_marks in _LEAF_MARKS.items():
        questions.append(
            {
                "question_id": spelling.get(leaf, leaf),
                "criteria": [
                    {
                        "code": "M1",
                        "marks": override.get(leaf, leaf_marks),
                        "ordinal": 0,
                        "description": f"printed point for {leaf}",
                    }
                ],
            }
        )
    return {"questions": questions, "total_marks": sum(_LEAF_MARKS.values())}


def _bracketed() -> dict[str, str]:
    """Every identifier spelled the way the second transcription spelled it."""

    return {
        "1a": "1(a)",
        "1d": "1(d)",
        "16b": "16(b)",
        "16d": "16(d)",
        "37a": "37(a)",
        "37b": "37(b)",
    }


def _resolved(document: dict) -> tuple[dict, object]:
    resolution = resolve_question_ids(document, _structure())
    return with_resolved_question_ids(document, resolution), resolution


# -- spelling is decoration, not identity -------------------------------------
def test_identifier_decoration_is_not_identity() -> None:
    assert canonical_question_id("1(a)") == canonical_question_id("1a")
    assert canonical_question_id(" 37 (b) ") == canonical_question_id("37b")
    # A different letter or number is a different question, whatever the
    # decoration around it.
    assert canonical_question_id("1(a)") != canonical_question_id("1(b)")


def test_a_reply_spelled_with_brackets_covers_the_paper() -> None:
    document, resolution = _resolved(_reply(_bracketed()))

    report = validate(document, _structure())

    assert report.complete, report.problems
    assert len(report.lines) == len(_LEAF_MARKS)
    assert report.total_criteria == 15
    assert resolution.ambiguous == ()
    assert resolution.unknown == ()
    # The reconciliation is recorded rather than silent.
    assert resolution.renamed["1(a)"] == "1a"


def test_the_stored_rows_carry_the_blueprint_identifier() -> None:
    document, _ = _resolved(_reply(_bracketed()))

    stored = {row["question_id"] for row in iter_criteria(document)}

    assert stored == set(_LEAF_MARKS)


# -- what the check must keep refusing ---------------------------------------
def test_a_question_with_no_criteria_is_still_refused() -> None:
    reply = _reply(_bracketed())
    reply["questions"] = [
        entry for entry in reply["questions"] if entry["question_id"] != "16(b)"
    ]
    document, _ = _resolved(reply)

    report = validate(document, _structure())

    assert not report.complete
    assert any("'16b' has no criteria" in problem for problem in report.problems)


def test_a_mark_sum_that_disagrees_with_the_paper_is_still_refused() -> None:
    document, _ = _resolved(_reply(_bracketed(), marks={"37a": 2}))

    report = validate(document, _structure())

    assert not report.complete
    assert any(
        "'37a' carries 2 mark(s) in its criteria but 3" in problem
        for problem in report.problems
    )


def test_a_parent_entry_does_not_stand_in_for_its_parts() -> None:
    reply = _reply(_bracketed(), marks={"1a": 2, "1d": 1})
    reply["questions"] = [
        entry
        for entry in reply["questions"]
        if entry["question_id"] not in {"1(a)", "1(d)"}
    ]
    reply["questions"].append(
        {
            "question_id": "1",
            "criteria": [{"code": "M1", "marks": 3, "ordinal": 0, "description": "item"}],
        }
    )
    document, _ = _resolved(reply)

    report = validate(document, _structure())

    assert not report.complete
    assert any("'1' is not a scoreable leaf" in problem for problem in report.problems)
    assert any("'1a' has no criteria" in problem for problem in report.problems)


def test_a_question_the_paper_does_not_have_is_still_refused() -> None:
    reply = _reply(_bracketed())
    reply["questions"].append(
        {
            "question_id": "9",
            "criteria": [{"code": "B1", "marks": 1, "ordinal": 0, "description": "x"}],
        }
    )
    document, resolution = _resolved(reply)

    report = validate(document, _structure())

    assert not report.complete
    assert any("'9' is not a scoreable leaf" in problem for problem in report.problems)
    assert resolution.unknown == ("9",)


def test_an_identifier_that_spells_two_leaves_is_reported_not_guessed() -> None:
    structure = {
        "questions": [
            {"question_id": "1.2", "max_marks": 1, "excluded": False, "subquestions": []},
            {"question_id": "12", "max_marks": 1, "excluded": False, "subquestions": []},
        ],
        "total_marks": 2,
    }
    reply = {
        "questions": [
            {
                "question_id": "1-2",
                "criteria": [
                    {"code": "B1", "marks": 1, "ordinal": 0, "description": "x"}
                ],
            }
        ],
        "total_marks": 2,
    }

    resolution = resolve_question_ids(reply, structure)
    document = with_resolved_question_ids(reply, resolution)

    assert resolution.ambiguous == ("1-2",)
    assert "1-2" not in resolution.mapping
    # Neither leaf is guessed at, and neither is considered covered.
    assert document["questions"][0]["question_id"] == "1-2"
    report = validate(document, structure)
    assert not report.complete


def test_a_miscounted_declared_total_does_not_discard_exact_criteria() -> None:
    """The reply's own total is arithmetic, not coverage.

    Every leaf still has to carry exactly the paper's marks, so a declared total
    that disagrees cannot hide a hole; it is recorded instead of used as a veto.
    A wrong per-question sum is still refused by the test above.
    """

    reply = _reply(_bracketed())
    reply["total_marks"] = 12
    document, _ = _resolved(reply)

    report = validate(document, _structure())

    assert report.complete, report.problems
    assert report.declared_total == 12
    assert report.describe()["declared_total"] == 12


def test_the_refusal_names_the_question_a_person_has_to_fix() -> None:
    reply = _reply(_bracketed())
    reply["questions"] = [
        entry for entry in reply["questions"] if entry["question_id"] != "16(b)"
    ]
    document, _ = _resolved(reply)

    message = SchemeCriteriaService._coverage_refusal(validate(document, _structure()))

    assert message.startswith(
        "The transcribed criteria do not cover this paper exactly, so nothing was stored."
    )
    assert "'16b' has no criteria" in message


# -- no scheme page is silently dropped --------------------------------------
def _page(index: int, text: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(page_index=index, text_excerpt=text)


def _service(pages: list[tuple[SimpleNamespace, bytes]]) -> SchemeCriteriaService:
    service = SchemeCriteriaService.__new__(SchemeCriteriaService)
    service.documents = SimpleNamespace(  # type: ignore[assignment]
        page_images=lambda _tenant, _document: pages
    )
    service.settings = get_settings()
    return service


def _document() -> SimpleNamespace:
    return SimpleNamespace(id="document")


def _blueprint() -> SimpleNamespace:
    return SimpleNamespace(
        id="blueprint", tenant_id="tenant", structure=_structure()
    )


def test_pages_beyond_the_image_limit_are_planned_into_a_second_batch() -> None:
    """The reported failure: 24 pages, then image-only pages that were refused."""

    total = MAX_IMAGE_PAGES + 2
    pages = [(_page(index), b"png") for index in range(1, total + 1)]
    service = _service(pages)

    plan = service._plan(_document(), "tenant")

    assert [len(batch.pages) for batch in plan.batches] == [MAX_IMAGE_PAGES, 2]
    assert plan.batches[1].page_indexes == (
        MAX_IMAGE_PAGES + 1,
        MAX_IMAGE_PAGES + 2,
    )
    # No text layer, so every page of the second batch is read as an image.
    assert plan.batches[1].image_only_pages == plan.batches[1].page_indexes
    inputs = service._batch_inputs(plan, plan.batches[1], _blueprint())
    assert sum(1 for part in inputs if part.image is not None) == 2


def test_a_text_page_beyond_the_limit_is_read_as_an_image_in_its_batch() -> None:
    total = MAX_IMAGE_PAGES + 1
    pages = [(_page(index), b"png") for index in range(1, total)]
    pages.append((_page(total, "M1 for the printed method"), b"png"))

    service = _service(pages)
    plan = service._plan(_document(), "tenant")

    assert [len(batch.pages) for batch in plan.batches] == [MAX_IMAGE_PAGES, 1]
    inputs = service._batch_inputs(plan, plan.batches[1], _blueprint())
    # The page is an image now, not a text substitute: its printed mark point is
    # read the same way page 1's is.
    assert sum(1 for part in inputs if part.image is not None) == 1
    assert any(part.text and f"scheme page {total}" in part.text for part in inputs)


def test_a_scheme_with_no_pages_is_refused_before_a_request() -> None:
    with pytest.raises(AppError) as raised:
        _service([])._plan(_document(), "tenant")

    assert raised.value.code is ErrorCode.DOCUMENT_REJECTED
    assert "no pages" in raised.value.message
