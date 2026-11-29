"""Plan the extraction requests a long mark scheme needs.

A rendered page is several megabytes, and one request cannot carry an entire
long scheme: the provider refuses the payload, or the request carries so many
pages that one bad page fails the whole reading.  This module answers a narrower
question than "how big may a document be": which **original** pages go into which
request.

The ceiling of :data:`BATCH_MAX_PAGES` is per request and never a ceiling on the
document.  A schedule of 70 pages becomes three requests (24 + 24 + 22), and a
document of any length is accepted as long as its pages can be planned.  Every
page is assigned exactly once, in order, and keeps its own PDF page number: a
batch-local position never replaces it.

Planning also fits each batch to the request's image budget with
:func:`app.correction.page_images.fit_page_images`.  A batch that cannot be sent
whole is subdivided until it fits, never thinned: a page is either sent at a
quality above the legibility floor or the plan refuses the document and says
which page it could not represent.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from ..correction.page_images import (
    EncodedPageCache,
    FittedImages,
    ImageBudgetError,
    fit_page_images,
)

#: The most original PDF pages one extraction request may carry.  It is a limit
#: on a request, not on a scheme: a longer scheme is read in more requests.
BATCH_MAX_PAGES = 24


class PagePlanError(ValueError):
    """The document cannot be turned into a complete, valid plan of batches."""


@dataclass(frozen=True, slots=True)
class SourcePage:
    """One rendered page of the original PDF, identified by its own page number."""

    page_index: int
    text_excerpt: str | None
    image: bytes

    @property
    def has_text(self) -> bool:
        return bool((self.text_excerpt or "").strip())

    @property
    def image_required(self) -> bool:
        """A scanned page has no text layer, so only an image can carry it."""

        return not self.has_text


@dataclass(frozen=True, slots=True)
class PlannedBatch:
    """One extraction request: its original pages and the images it will send."""

    number: int
    pages: tuple[SourcePage, ...]
    fitted: FittedImages

    @property
    def page_indexes(self) -> tuple[int, ...]:
        return tuple(page.page_index for page in self.pages)

    @property
    def first_page(self) -> int:
        return self.pages[0].page_index

    @property
    def last_page(self) -> int:
        return self.pages[-1].page_index

    @property
    def page_label(self) -> str:
        if self.first_page == self.last_page:
            return f"page {self.first_page}"
        return f"pages {self.first_page}-{self.last_page}"

    @property
    def image_only_pages(self) -> tuple[int, ...]:
        return tuple(page.page_index for page in self.pages if page.image_required)

    def describe(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "pages": list(self.page_indexes),
            "image_only_pages": list(self.image_only_pages),
            **self.fitted.describe(),
        }


@dataclass(frozen=True, slots=True)
class PagePlan:
    """The document's pages, in order, and the batches that cover them."""

    source_pages: tuple[SourcePage, ...]
    max_pages_per_batch: int
    batches: tuple[PlannedBatch, ...]

    @property
    def total_pages(self) -> int:
        return len(self.source_pages)

    @property
    def image_only_pages(self) -> tuple[int, ...]:
        return tuple(page.page_index for page in self.source_pages if page.image_required)

    def validate(self) -> None:
        """Refuse a plan that could lose, duplicate or reorder a page.

        This runs before the first provider request: a plan that does not
        account for every page exactly once must cost nothing to discover.
        """

        if not self.batches:
            raise PagePlanError("the page plan contains no batches")
        if not 1 <= self.max_pages_per_batch <= BATCH_MAX_PAGES:
            raise PagePlanError(
                f"a batch may carry 1-{BATCH_MAX_PAGES} pages, not "
                f"{self.max_pages_per_batch}"
            )
        if not self.source_pages:
            raise PagePlanError("a document with no pages cannot be extracted")
        assigned: list[int] = []
        for expected_number, batch in enumerate(self.batches, start=1):
            if batch.number != expected_number:
                raise PagePlanError(
                    f"batch {expected_number} is numbered {batch.number}"
                )
            if not batch.pages:
                raise PagePlanError(f"batch {batch.number} carries no pages")
            if len(batch.pages) > self.max_pages_per_batch:
                raise PagePlanError(
                    f"batch {batch.number} carries {len(batch.pages)} pages, more "
                    f"than the {self.max_pages_per_batch}-page request limit"
                )
            if len(batch.fitted.images) != len(batch.pages):
                raise PagePlanError(
                    f"batch {batch.number} carries {len(batch.pages)} pages but "
                    f"{len(batch.fitted.images)} images"
                )
            for page in batch.pages:
                if page.page_index < 1:
                    raise PagePlanError(
                        f"page {page.page_index} is not a valid original page number"
                    )
                if assigned and page.page_index <= assigned[-1]:
                    raise PagePlanError(
                        f"page {page.page_index} is assigned twice or out of order"
                    )
                assigned.append(page.page_index)
        expected = [page.page_index for page in self.source_pages]
        if assigned != expected:
            missing = [index for index in expected if index not in assigned]
            repeated = sorted({index for index in assigned if assigned.count(index) > 1})
            problem = "the page plan does not cover every original page exactly once, in order"
            if missing:
                problem += f"; unassigned page(s): {missing}"
            if repeated:
                problem += f"; repeated page(s): {repeated}"
            raise PagePlanError(problem)

    def describe(self) -> dict[str, Any]:
        return {
            "total_pages": self.total_pages,
            "batches": len(self.batches),
            "max_pages_per_batch": self.max_pages_per_batch,
            "pages_per_batch": [len(batch.pages) for batch in self.batches],
            "image_only_pages": list(self.image_only_pages),
            "batch_pages": [list(batch.page_indexes) for batch in self.batches],
        }


def _fit(
    pages: Sequence[SourcePage],
    *,
    budget_bytes: int,
    cache: EncodedPageCache | None,
) -> FittedImages:
    return fit_page_images(
        [page.image for page in pages],
        budget_bytes=budget_bytes,
        keys=[str(page.page_index) for page in pages],
        cache=cache,
    )


def _largest_fitting_batch(
    pages: Sequence[SourcePage],
    start: int,
    stop: int,
    *,
    budget_bytes: int,
    cache: EncodedPageCache | None,
) -> tuple[FittedImages, int]:
    """The largest prefix of ``pages[start:stop]`` that fits the image budget.

    The batch's image total only grows with each page added, so the fit is
    monotonic and a binary search finds the largest fitting count.  A batch that
    is too large for the budget is therefore subdivided rather than thinned, and
    a single page that cannot be represented at all refuses the plan.
    """

    candidate = pages[start:stop]
    try:
        return _fit(candidate, budget_bytes=budget_bytes, cache=cache), len(candidate)
    except ImageBudgetError:
        if len(candidate) == 1:
            raise PagePlanError(
                f"page {candidate[0].page_index} cannot be sent within the "
                f"{budget_bytes}-byte image budget even at the smallest legible "
                "quality; no page was dropped, so the scheme cannot be extracted "
                "until that page is replaced"
            ) from None
    low, high = 1, len(candidate) - 1
    best: tuple[FittedImages, int] | None = None
    while low <= high:
        middle = (low + high) // 2
        try:
            fitted = _fit(candidate[:middle], budget_bytes=budget_bytes, cache=cache)
        except ImageBudgetError:
            high = middle - 1
        else:
            best = (fitted, middle)
            low = middle + 1
    if best is None:
        raise PagePlanError(
            f"page {candidate[0].page_index} cannot be sent within the "
            f"{budget_bytes}-byte image budget even at the smallest legible "
            "quality; no page was dropped"
        )
    return best


def plan_page_batches(
    pages: Sequence[SourcePage],
    *,
    max_pages_per_batch: int = BATCH_MAX_PAGES,
    image_budget_bytes: int,
    cache: EncodedPageCache | None = None,
) -> PagePlan:
    """Assign every original page to exactly one extraction request.

    Batches are filled greedily in page order: the first batch takes as many
    pages as both limits allow, and the next begins on the page after it.
    ``max_pages_per_batch`` may be lowered for testing or a tighter provider
    configuration, never raised above :data:`BATCH_MAX_PAGES`.
    """

    source = tuple(pages)
    if not source:
        raise PagePlanError("a document with no pages cannot be extracted")
    if not 1 <= max_pages_per_batch <= BATCH_MAX_PAGES:
        raise PagePlanError(
            f"a batch may carry 1-{BATCH_MAX_PAGES} pages, not {max_pages_per_batch}"
        )
    if image_budget_bytes < 1:
        raise PagePlanError("the image budget must be positive")
    batches: list[PlannedBatch] = []
    cursor = 0
    while cursor < len(source):
        limit = min(len(source), cursor + max_pages_per_batch)
        fitted, count = _largest_fitting_batch(
            source,
            cursor,
            limit,
            budget_bytes=image_budget_bytes,
            cache=cache,
        )
        batches.append(
            PlannedBatch(
                number=len(batches) + 1,
                pages=source[cursor : cursor + count],
                fitted=fitted,
            )
        )
        cursor += count
    plan = PagePlan(
        source_pages=source,
        max_pages_per_batch=max_pages_per_batch,
        batches=tuple(batches),
    )
    plan.validate()
    return plan


def batch_prompt_preamble(plan: PagePlan, batch: PlannedBatch) -> str:
    """What this request must know about the document it is only part of.

    Page captions keep the document's own numbers, so a criterion's provenance
    survives the merge.  The continuation rule is stated explicitly rather than
    left to the model to infer: it may transcribe only what these pages print,
    and must not invent the rest of a question that continues beyond them.
    """

    if len(plan.batches) == 1:
        header = (
            f"This mark scheme has {plan.total_pages} page(s), sent in one request "
            f"as {batch.page_label}."
        )
    else:
        header = (
            f"This is batch {batch.number} of {len(plan.batches)} of a "
            f"{plan.total_pages}-page mark scheme; it carries original "
            f"{batch.page_label}."
        )
    return (
        header
        + " The page captions keep the document's own PDF page numbers: never"
        " renumber a page and never refer to a page by its position inside this"
        " request. A question or mark point may begin before these pages or"
        " continue after them; transcribe only what these pages print, do not"
        " invent a continuation, and do not repeat a question whose marks are not"
        " on these pages.\n"
    )
