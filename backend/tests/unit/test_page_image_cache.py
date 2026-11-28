"""Encoding each rendered page once per execution, not once per question.

The production run read 40 questions over 7 pages and re-encoded the same page
for every question that read it, paying the encode in wall-clock time that no
provider request accounted for.  The cache removes the repetition; these tests
pin that it cannot change what is sent, cannot serve one page's bytes for
another's, and cannot become a way to drop a page.
"""

from __future__ import annotations

import io

import pytest
from app.correction.page_images import (
    EncodedPageCache,
    ImageBudgetError,
    fit_page_images,
)
from PIL import Image, ImageFilter


def _page(seed: int, size: tuple[int, int] = (512, 512)) -> bytes:
    """A page-like image whose PNG is far larger than its JPEG.

    Noise stands in for handwriting: it is the case where the lossless render
    exceeds the request budget, which is exactly when re-encoding happens.
    """

    image = Image.effect_noise(size, 90 + seed).convert("RGB")
    image = image.filter(ImageFilter.GaussianBlur(0.5))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _budget(pages: list[bytes]) -> int:
    """Half the rendered size, so every page set has to be re-encoded."""

    return max(1024, sum(len(page) for page in pages) // 2)


def test_the_same_page_is_encoded_once_across_two_readings() -> None:
    page = _page(1)
    budget = _budget([page])
    cache = EncodedPageCache()

    first = fit_page_images([page], budget_bytes=budget, keys=["p1"], cache=cache)
    second = fit_page_images([page], budget_bytes=budget, keys=["p1"], cache=cache)

    assert first.method == "JPEG"
    assert first.images == second.images, "a cache hit must send identical bytes"
    assert cache.encodes == 1
    assert cache.hits >= 1


def test_two_pages_are_encoded_once_each_and_both_are_kept() -> None:
    pages = [_page(1), _page(2)]
    budget = _budget(pages)
    cache = EncodedPageCache()

    first = fit_page_images(pages, budget_bytes=budget, keys=["p1", "p2"], cache=cache)
    second = fit_page_images(pages, budget_bytes=budget, keys=["p1", "p2"], cache=cache)

    assert len(first.images) == 2, "no page may be dropped"
    assert first.images == second.images
    assert cache.encodes == 2
    assert cache.hits >= 2


def test_one_pages_bytes_are_never_served_for_another() -> None:
    first, second = _page(3), _page(4)
    cache = EncodedPageCache()

    encoded = fit_page_images(
        [first, second], budget_bytes=_budget([first, second]), keys=["p1", "p2"], cache=cache
    )

    assert encoded.images[0] != encoded.images[1]
    assert cache.describe()["pages"] == 2


def test_without_a_cache_the_encoding_is_unchanged() -> None:
    page = _page(5)
    budget = _budget([page])

    uncached = fit_page_images([page], budget_bytes=budget)
    cached = fit_page_images(
        [page], budget_bytes=budget, keys=["p1"], cache=EncodedPageCache()
    )

    assert uncached.images == cached.images
    assert uncached.method == cached.method
    assert uncached.scale == cached.scale
    assert uncached.quality == cached.quality


def test_a_page_set_inside_the_budget_is_sent_as_the_rendered_page() -> None:
    page = _page(6)

    fitted = fit_page_images(
        [page], budget_bytes=len(page) + 1, keys=["p1"], cache=EncodedPageCache()
    )

    assert fitted.method == "PNG"
    assert fitted.images == (page,)


def test_a_key_list_that_does_not_match_the_pages_is_refused() -> None:
    page = _page(7)

    with pytest.raises(ValueError):
        fit_page_images(
            [page, page], budget_bytes=1024, keys=["only-one"], cache=EncodedPageCache()
        )


def test_a_page_that_cannot_fit_is_refused_rather_than_dropped() -> None:
    page = _page(8)

    with pytest.raises(ImageBudgetError) as refused:
        fit_page_images([page], budget_bytes=64, keys=["p1"], cache=EncodedPageCache())

    assert "no page was dropped" in str(refused.value)
