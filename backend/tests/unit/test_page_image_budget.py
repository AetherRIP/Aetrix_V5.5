"""A page set is fitted to the request budget, never thinned.

The production failure this covers: two pages of a scanned script were
26 MB of PNG, the request budget was 8 MB, and the reading was recorded as
``IMAGE_PAYLOAD_EXCEEDED`` — so the question lost the only independent reading it
could have had, and the evidence gate sent it to a person.  Re-encoding the whole
set is what makes the selector's page choice survive the transport; dropping a
page would be worse, because a missing page reads as a missing answer.
"""

from __future__ import annotations

import io
import random

import pytest
from app.correction.page_images import (
    MIN_SCALE,
    ImageBudgetError,
    fit_page_images,
)
from PIL import Image

SIZE = (900, 1200)


def _page(seed: int, size: tuple[int, int] = SIZE) -> bytes:
    """An incompressible page: noise, so a PNG is large like a real scan."""

    width, height = size
    data = random.Random(seed).randbytes(width * height * 3)
    buffer = io.BytesIO()
    Image.frombytes("RGB", size, data).save(buffer, format="PNG")
    return buffer.getvalue()


def _size_of(data: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(data)) as image:
        return image.size


def test_a_set_within_budget_is_sent_unchanged() -> None:
    pages = [_page(1, (60, 60)), _page(2, (60, 60))]

    fitted = fit_page_images(pages, budget_bytes=1_000_000)

    assert fitted.method == "PNG"
    assert fitted.images == tuple(pages)
    assert fitted.total_bytes == sum(len(page) for page in pages)


def test_an_oversized_set_is_re_encoded_with_every_page() -> None:
    pages = [_page(seed) for seed in (1, 2, 3)]
    assert sum(len(page) for page in pages) > 900_000

    fitted = fit_page_images(pages, budget_bytes=900_000)

    assert len(fitted.images) == len(pages)
    assert fitted.mime == "image/jpeg"
    assert fitted.total_bytes <= 900_000
    assert MIN_SCALE <= fitted.scale <= 1.0
    for image in fitted.images:
        # Decodable, and never larger than the page it came from.
        width, height = _size_of(image)
        assert width <= SIZE[0] and height <= SIZE[1]


def test_a_set_that_cannot_fit_is_refused_rather_than_thinned() -> None:
    with pytest.raises(ImageBudgetError) as caught:
        fit_page_images([_page(1)], budget_bytes=2_000)

    assert "no page was dropped" in str(caught.value)


def test_an_empty_set_is_refused() -> None:
    with pytest.raises(ImageBudgetError):
        fit_page_images([], budget_bytes=1_000_000)
