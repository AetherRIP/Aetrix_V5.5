"""An IMAGE_BUDGET refusal is recorded at the scope it is actually true at."""

from __future__ import annotations

from app.correction import page_coverage


def test_question_scope_refusal_withholds_only_that_question():
    finding = page_coverage.image_budget_finding(
        question_ids=("4",),
        pages=(2,),
        budget_bytes=4_000_000,
        attempted_bytes=5_200_000,
    )
    assert finding.code == page_coverage.CODE_IMAGE_BUDGET_REFUSAL
    assert finding.scope == page_coverage.SCOPE_QUESTION
    assert finding.question_ids == ("4",)
    assert finding.pages == (2,)
    assert not finding.blocking
    assert finding.review
    assert "page(s) 2" in finding.message
    assert "4000000" in finding.message


def test_document_wide_refusal_holds_the_paper():
    finding = page_coverage.image_budget_finding(
        question_ids=("1", "2", "3"),
        pages=(1, 2, 3),
        budget_bytes=4_000_000,
        document_wide=True,
    )
    assert finding.blocking
    assert finding.scope == page_coverage.SCOPE_PAPER
    assert finding.question_ids == ()
    assert finding.pages == (1, 2, 3)
    assert "whole document is held" in finding.message


def test_refusal_detail_is_machine_readable():
    finding = page_coverage.image_budget_finding(
        question_ids=("7",),
        pages=(3, 1),
        budget_bytes=1000,
        attempted_bytes=1200,
    )
    assert finding.detail == {
        "budget_bytes": 1000,
        "attempted_bytes": 1200,
        "pages": [1, 3],
        "question_ids": ["7"],
        "document_wide": False,
    }


def test_refusal_without_question_ids_names_one_question():
    finding = page_coverage.image_budget_finding(pages=(1,), budget_bytes=10)
    assert finding.scope == page_coverage.SCOPE_QUESTION
    assert "one question" in finding.message
