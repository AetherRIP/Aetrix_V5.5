"""The batches of one scheme merge into one reading, or into a refusal.

Merging is deterministic application-side processing: no extra provider request
decides a duplicate, a page number or a conflict.  These tests pin the rules that
matter to marking — original page numbers survive, a question that continues
across a boundary is joined, and two different readings of the same printed mark
point are reported rather than silently resolved.
"""

from __future__ import annotations

from app.correction.page_images import FittedImages
from app.documents.batches import PlannedBatch, SourcePage
from app.documents.merging import merge_blueprints, merge_criteria


def _batch(number: int, indexes: list[int]) -> PlannedBatch:
    pages = tuple(SourcePage(index, None, b"image") for index in indexes)
    fitted = FittedImages(
        images=tuple(b"image" for _ in pages),
        mime="image/png",
        method="PNG",
        scale=1.0,
        quality=None,
        total_bytes=len(pages),
    )
    return PlannedBatch(number=number, pages=pages, fitted=fitted)


def _question(identifier: str, marks: int, **extra) -> dict:
    return {"question_id": identifier, "max_marks": marks, **extra}


def _criterion(code: str, marks: int, ordinal: int, **extra) -> dict:
    return {
        "code": code,
        "marks": marks,
        "ordinal": ordinal,
        "description": f"printed {code}",
        **extra,
    }


# -- blueprint merging -------------------------------------------------------
def test_batches_merge_in_page_order_with_a_computed_total() -> None:
    merged = merge_blueprints(
        [
            (_batch(1, [1, 2]), {"questions": [_question("1", 2)]}),
            (_batch(2, [3, 4]), {"questions": [_question("2", 3)]}),
        ]
    )

    assert merged.ok, merged.conflicts
    assert [q["question_id"] for q in merged.payload["questions"]] == ["1", "2"]
    # Computed from the merged questions, never a batch's partial sum.
    assert merged.payload["total_marks"] == 5
    assert any("batch 2" in note for note in merged.payload["notes"])


def test_an_identical_question_returned_by_two_batches_is_kept_once() -> None:
    merged = merge_blueprints(
        [
            (_batch(1, [1]), {"questions": [_question("1", 2)]}),
            (_batch(2, [2]), {"questions": [_question("1", 2)]}),
        ]
    )

    assert merged.ok, merged.conflicts
    assert len(merged.payload["questions"]) == 1
    assert merged.duplicates
    assert merged.payload["total_marks"] == 2


def test_a_question_continuing_across_a_boundary_keeps_its_parts() -> None:
    merged = merge_blueprints(
        [
            (
                _batch(1, [1]),
                {"questions": [_question("4", 5)]},
            ),
            (
                _batch(2, [2]),
                {
                    "questions": [
                        _question(
                            "4",
                            5,
                            subquestions=[
                                {"question_id": "4a", "max_marks": 2},
                                {"question_id": "4b", "max_marks": 3},
                            ],
                        )
                    ]
                },
            ),
        ]
    )

    assert merged.ok, merged.conflicts
    question = merged.payload["questions"][0]
    assert [sub["question_id"] for sub in question["subquestions"]] == ["4a", "4b"]
    assert question["max_marks"] == 5


def test_two_batches_that_disagree_about_marks_are_a_conflict() -> None:
    merged = merge_blueprints(
        [
            (_batch(1, [1]), {"questions": [_question("3", 2)]}),
            (_batch(2, [2]), {"questions": [_question("3", 4)]}),
        ]
    )

    assert not merged.ok
    assert any("maximum marks (2 and 4)" in problem for problem in merged.conflicts)


def test_one_batch_excluding_what_another_includes_is_a_conflict() -> None:
    merged = merge_blueprints(
        [
            (_batch(1, [1]), {"questions": [_question("5", 2)]}),
            (
                _batch(2, [2]),
                {
                    "questions": [
                        _question("5", 2, excluded=True, exclusion_reason="not assessed")
                    ]
                },
            ),
        ]
    )

    assert not merged.ok
    assert any("excludes" in problem for problem in merged.conflicts)


def test_a_question_without_an_identifier_is_refused() -> None:
    merged = merge_blueprints(
        [(_batch(1, [1]), {"questions": [{"max_marks": 1}]})]
    )

    assert not merged.ok
    assert any("no identifier" in problem for problem in merged.conflicts)


def test_a_batch_that_is_not_a_json_object_is_refused() -> None:
    merged = merge_blueprints([(_batch(1, [1]), ["not", "a", "document"])])

    assert not merged.ok
    assert any("did not return a JSON object" in problem for problem in merged.conflicts)


def test_no_question_from_any_batch_never_merges_to_a_blueprint() -> None:
    merged = merge_blueprints([(_batch(1, [1]), {"questions": []})])

    assert not merged.ok
    assert any("no batch returned a question" in problem for problem in merged.conflicts)


# -- criteria merging --------------------------------------------------------
def test_a_criterion_keeps_the_documents_own_page_number() -> None:
    merged = merge_criteria(
        [
            (
                _batch(2, [25, 26]),
                {
                    "questions": [
                        {
                            "question_id": "7",
                            "criteria": [_criterion("M1", 1, 0, source_page=26)],
                        }
                    ]
                },
            )
        ]
    )

    assert merged.ok, merged.conflicts
    assert merged.payload["questions"][0]["criteria"][0]["source_page"] == 26


def test_a_batch_local_page_number_is_refused() -> None:
    """Page 2 of batch 2 is original page 26; 2 is not in the batch at all."""

    merged = merge_criteria(
        [
            (
                _batch(2, [25, 26]),
                {
                    "questions": [
                        {
                            "question_id": "7",
                            "criteria": [_criterion("M1", 1, 0, source_page=2)],
                        }
                    ]
                },
            )
        ]
    )

    assert not merged.ok
    assert any("page 2" in problem for problem in merged.conflicts)
    assert any("must never replace" in problem for problem in merged.conflicts)


def test_a_missing_page_is_filled_only_when_the_batch_has_one_page() -> None:
    merged = merge_criteria(
        [
            (
                _batch(1, [9]),
                {
                    "questions": [
                        {"question_id": "2", "criteria": [_criterion("A1", 1, 0)]}
                    ]
                },
            )
        ]
    )

    assert merged.ok, merged.conflicts
    assert merged.payload["questions"][0]["criteria"][0]["source_page"] == 9
    assert merged.page_corrections == [
        {"question_id": "2", "code": "A1", "page": 9}
    ]


def test_a_missing_page_in_a_multi_page_batch_is_reported_not_invented() -> None:
    merged = merge_criteria(
        [
            (
                _batch(1, [3, 4]),
                {
                    "questions": [
                        {"question_id": "2", "criteria": [_criterion("A1", 1, 0)]}
                    ]
                },
            )
        ]
    )

    assert merged.ok, merged.conflicts
    assert "source_page" not in merged.payload["questions"][0]["criteria"][0]
    assert merged.warnings and "names no original page" in merged.warnings[0]


def test_a_question_continuing_across_batches_keeps_both_sets_of_points() -> None:
    merged = merge_criteria(
        [
            (
                _batch(1, [5]),
                {
                    "questions": [
                        {
                            "question_id": "5",
                            "criteria": [_criterion("M1", 1, 0, source_page=5)],
                        }
                    ]
                },
            ),
            (
                _batch(2, [6]),
                {
                    "questions": [
                        {
                            "question_id": "5",
                            "criteria": [_criterion("A1", 1, 1, source_page=6)],
                        }
                    ]
                },
            ),
        ]
    )

    assert merged.ok, merged.conflicts
    criteria = merged.payload["questions"][0]["criteria"]
    assert [criterion["code"] for criterion in criteria] == ["M1", "A1"]
    assert merged.payload["total_marks"] == 2


def test_the_same_mark_point_read_twice_is_stored_once() -> None:
    merged = merge_criteria(
        [
            (
                _batch(1, [5]),
                {
                    "questions": [
                        {
                            "question_id": "5",
                            "criteria": [_criterion("M1", 1, 0, source_page=5)],
                        }
                    ]
                },
            ),
            (
                _batch(2, [5]),
                {
                    "questions": [
                        {
                            "question_id": "5",
                            "criteria": [_criterion("M1", 1, 0, source_page=5)],
                        }
                    ]
                },
            ),
        ]
    )

    assert merged.ok, merged.conflicts
    assert len(merged.payload["questions"][0]["criteria"]) == 1
    assert merged.duplicates


def test_two_readings_of_one_mark_point_are_a_conflict() -> None:
    merged = merge_criteria(
        [
            (
                _batch(1, [5]),
                {
                    "questions": [
                        {
                            "question_id": "5",
                            "criteria": [_criterion("M1", 1, 0, source_page=5)],
                        }
                    ]
                },
            ),
            (
                _batch(2, [6]),
                {
                    "questions": [
                        {
                            "question_id": "5",
                            "criteria": [_criterion("M1", 2, 0, source_page=6)],
                        }
                    ]
                },
            ),
        ]
    )

    assert not merged.ok
    assert any("printed differently" in problem for problem in merged.conflicts)


def test_the_total_is_recomputed_from_the_merged_mark_points() -> None:
    merged = merge_criteria(
        [
            (
                _batch(1, [5]),
                {
                    "total_marks": 91,
                    "questions": [
                        {
                            "question_id": "5",
                            "criteria": [
                                _criterion("M1", 2, 0, source_page=5),
                                _criterion("A1", 3, 1, source_page=5),
                            ],
                        }
                    ],
                },
            )
        ]
    )

    assert merged.ok, merged.conflicts
    assert merged.payload["total_marks"] == 5


def test_a_question_without_criteria_is_a_conflict_not_a_quiet_skip() -> None:
    merged = merge_criteria(
        [(_batch(1, [1]), {"questions": [{"question_id": "1"}]})]
    )

    assert not merged.ok
    assert any("no criteria list" in problem for problem in merged.conflicts)
