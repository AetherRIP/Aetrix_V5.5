"""A scheme of any length is planned into complete 24-page extraction batches.

The reported failure was a 34-page scheme: pages 1-24 read as images, pages 25-34
carried no text layer, and extraction refused instead of reading them.  These
tests pin the replacement rule — 24 is a request ceiling, not a document ceiling
— and the things a plan must never do: lose a page, repeat one, reorder one, or
pretend an unrepresentable page was sent.
"""

from __future__ import annotations

import pytest
from app.correction.page_images import FittedImages, ImageBudgetError
from app.documents.batches import (
    BATCH_MAX_PAGES,
    PagePlan,
    PagePlanError,
    PlannedBatch,
    SourcePage,
    batch_prompt_preamble,
    plan_page_batches,
)
from tests.support import make_png

#: Above any single request's inline limit: planning is not what bounds this.
ROOMY_BUDGET = 18 * 1024 * 1024


def page(index: int, *, text: str | None = None) -> SourcePage:
    return SourcePage(page_index=index, text_excerpt=text, image=make_png())


def fitted_for(pages: tuple[SourcePage, ...]) -> FittedImages:
    return FittedImages(
        images=tuple(b"image" for _ in pages),
        mime="image/png",
        method="PNG",
        scale=1.0,
        quality=None,
        total_bytes=len(pages),
    )


def planned_batch(number: int, indexes: list[int]) -> PlannedBatch:
    pages = tuple(SourcePage(index, None, b"image") for index in indexes)
    return PlannedBatch(number=number, pages=pages, fitted=fitted_for(pages))


# -- the batch schedule ------------------------------------------------------
@pytest.mark.parametrize(
    ("count", "expected"),
    [
        (1, [1]),
        (23, [23]),
        (24, [24]),
        (25, [24, 1]),
        (34, [24, 10]),
        (48, [24, 24]),
        (49, [24, 24, 1]),
        (70, [24, 24, 22]),
        (100, [24, 24, 24, 24, 4]),
    ],
)
def test_a_scheme_is_batched_at_the_request_ceiling(
    count: int, expected: list[int]
) -> None:
    plan = plan_page_batches(
        [page(index) for index in range(1, count + 1)],
        image_budget_bytes=ROOMY_BUDGET,
    )

    assert [len(batch.pages) for batch in plan.batches] == expected
    assert plan.total_pages == count
    # Every original page, once, in its own order.
    assert [
        index for batch in plan.batches for index in batch.page_indexes
    ] == list(range(1, count + 1))
    plan.validate()


def test_the_reported_failure_pattern_is_covered() -> None:
    """Pages 1-24 with text, pages 25-34 without: the exact reported scheme."""

    pages = [page(index, text=f"printed text {index}") for index in range(1, 25)]
    pages += [page(index) for index in range(25, 35)]

    plan = plan_page_batches(pages, image_budget_bytes=ROOMY_BUDGET)

    assert [len(batch.pages) for batch in plan.batches] == [24, 10]
    assert plan.batches[1].page_indexes == tuple(range(25, 35))
    # The pages with no text layer are the ones that must be read as images, and
    # they are all in the second batch, which sends every page it carries.
    assert plan.batches[0].image_only_pages == ()
    assert plan.batches[1].image_only_pages == tuple(range(25, 35))
    assert len(plan.batches[1].fitted.images) == 10


def test_every_page_is_sent_as_an_image_in_its_batch() -> None:
    plan = plan_page_batches(
        [page(index) for index in range(1, 35)], image_budget_bytes=ROOMY_BUDGET
    )

    for batch in plan.batches:
        assert len(batch.fitted.images) == len(batch.pages)
        assert all(image for image in batch.fitted.images)


def test_a_batch_that_cannot_be_sent_whole_is_subdivided(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The page count is not the only limit: the image budget subdivides too."""

    def fake_fit(images, *, budget_bytes, keys=None, cache=None):
        if len(images) > budget_bytes // 1000:
            raise ImageBudgetError("too large for one request")
        return FittedImages(
            images=tuple(images),
            mime="image/png",
            method="PNG",
            scale=1.0,
            quality=None,
            total_bytes=len(images) * 1000,
        )

    monkeypatch.setattr("app.documents.batches.fit_page_images", fake_fit)

    plan = plan_page_batches(
        [page(index) for index in range(1, 8)], image_budget_bytes=3000
    )

    assert [len(batch.pages) for batch in plan.batches] == [3, 3, 1]
    assert [
        index for batch in plan.batches for index in batch.page_indexes
    ] == list(range(1, 8))
    assert all(
        batch.fitted.total_bytes <= 3000 for batch in plan.batches
    ), "a saved plan must fit the budget it was planned against"


def test_a_page_that_cannot_be_sent_is_refused_not_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refusing_fit(images, *, budget_bytes, keys=None, cache=None):
        raise ImageBudgetError("smallest legible encoding is still too large")

    monkeypatch.setattr("app.documents.batches.fit_page_images", refusing_fit)

    with pytest.raises(PagePlanError) as raised:
        plan_page_batches(
            [page(1), page(2)], image_budget_bytes=10 * 1024 * 1024
        )

    assert "page 1" in str(raised.value)
    assert "no page was dropped" in str(raised.value)


# -- what a plan must never say ---------------------------------------------
def test_a_page_count_above_the_request_ceiling_is_refused() -> None:
    with pytest.raises(PagePlanError):
        plan_page_batches(
            [page(index) for index in range(1, 26)],
            max_pages_per_batch=BATCH_MAX_PAGES + 1,
            image_budget_bytes=ROOMY_BUDGET,
        )


def test_a_plan_that_repeats_or_reorders_a_page_is_refused() -> None:
    source = (page(1), page(2))

    repeated = PagePlan(
        source_pages=source,
        max_pages_per_batch=BATCH_MAX_PAGES,
        batches=(planned_batch(1, [1, 1]),),
    )
    with pytest.raises(PagePlanError, match="twice or out of order"):
        repeated.validate()

    reordered = PagePlan(
        source_pages=source,
        max_pages_per_batch=BATCH_MAX_PAGES,
        batches=(planned_batch(1, [2]), planned_batch(2, [1])),
    )
    with pytest.raises(PagePlanError, match="twice or out of order"):
        reordered.validate()


def test_a_plan_that_leaves_a_page_out_is_refused() -> None:
    plan = PagePlan(
        source_pages=(page(1), page(2), page(3)),
        max_pages_per_batch=BATCH_MAX_PAGES,
        batches=(planned_batch(1, [1]), planned_batch(2, [3])),
    )

    with pytest.raises(PagePlanError) as raised:
        plan.validate()

    assert "does not cover every original page" in str(raised.value)
    assert "unassigned page(s): [2]" in str(raised.value)


def test_a_batch_with_fewer_images_than_pages_is_refused() -> None:
    pages = (page(1), page(2))
    plan = PagePlan(
        source_pages=pages,
        max_pages_per_batch=BATCH_MAX_PAGES,
        batches=(PlannedBatch(number=1, pages=pages, fitted=fitted_for((pages[0],))),),
    )

    with pytest.raises(PagePlanError, match="carries 2 pages but 1 images"):
        plan.validate()


def test_an_empty_document_is_refused_before_a_request() -> None:
    with pytest.raises(PagePlanError):
        plan_page_batches([], image_budget_bytes=ROOMY_BUDGET)


# -- what the model is told about its batch ---------------------------------
def test_a_batch_is_told_which_original_pages_it_carries() -> None:
    plan = plan_page_batches(
        [page(index) for index in range(1, 71)], image_budget_bytes=ROOMY_BUDGET
    )

    preamble = batch_prompt_preamble(plan, plan.batches[1])

    assert "batch 2 of 3" in preamble
    assert "original pages 25-48" in preamble
    assert "never renumber" in preamble
    assert "continue after them" in preamble


def test_a_single_batch_document_says_it_is_one_request() -> None:
    plan = plan_page_batches(
        [page(index) for index in range(1, 11)], image_budget_bytes=ROOMY_BUDGET
    )

    preamble = batch_prompt_preamble(plan, plan.batches[0])

    assert "one request" in preamble
    assert "10 page(s)" in preamble
