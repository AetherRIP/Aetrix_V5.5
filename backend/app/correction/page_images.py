"""Fit the pages of one blind reading into the request's image budget.

A rendered page is a lossless PNG, and a scanned A4 page is several megabytes, so
two pages routinely exceed the per-request image budget even though the transport
could carry them.  Treating such a question as "unavailable" loses the only
independent reading it could have had, and sending fewer pages than the selector
chose would read a partial script as a partial answer — a missing page looks like
a missing answer.

This module re-encodes the whole page set instead: every page, at its original
pixel size first, then progressively smaller and more compressed, until the set
fits.  It never drops a page.  A set that cannot be made to fit above the
legibility floor raises, and the caller records the question as unavailable
exactly as it did before, so a refusal is still a refusal and never a silent
thinning.
"""

from __future__ import annotations

import io
from collections.abc import Sequence
from dataclasses import dataclass

from PIL import Image, UnidentifiedImageError

#: The smallest scale worth sending to a reader of handwriting.  Below this the
#: digits stop being legible, and an illegible page is worse than a refused one:
#: it produces a reading that looks independent but is noise.
MIN_SCALE = 0.5

#: Tried in order, cheapest degradation first: full size loses only colour
#: fidelity, and any scaling is a last resort.
_SCALES = (1.0, 0.85, 0.7, 0.6, MIN_SCALE)
_QUALITIES = (88, 80, 70)


class ImageBudgetError(ValueError):
    """The page set cannot be sent within the budget without losing a page."""


@dataclass(frozen=True, slots=True)
class FittedImages:
    """The encoded pages of one request, and what was done to them."""

    images: tuple[bytes, ...]
    mime: str
    method: str
    scale: float
    quality: int | None
    total_bytes: int

    def describe(self) -> dict[str, object]:
        return {
            "method": self.method,
            "mime": self.mime,
            "scale": round(self.scale, 2),
            "quality": self.quality,
            "pages": len(self.images),
            "total_bytes": self.total_bytes,
        }


def _total(images: Sequence[bytes]) -> int:
    return sum(len(item) for item in images)


class EncodedPageCache:
    """Memoises one page's encoded form for the life of one execution.

    The same rendered page is read for several questions, and re-encoding it is
    pure work: the same bytes, at the same target size and quality, are the same
    JPEG every time.  A paper of forty readings over seven pages encoded the same
    page six times over and transmitted six identical copies, and the encoding was
    charged to the run's wall clock, not to the provider's.  A hit and a miss
    therefore produce byte-identical output; the cache only decides whether the
    work happened twice.

    Keys are the storage key and the encode parameters, never the image content,
    so two different pages can never share an entry.
    """

    def __init__(self) -> None:
        self._entries: dict[tuple[str, int, int, int], bytes] = {}
        self.hits = 0
        self.encodes = 0

    def encode(
        self, key: str, data: bytes, *, size: tuple[int, int], quality: int
    ) -> bytes:
        entry = (str(key), int(size[0]), int(size[1]), int(quality))
        cached = self._entries.get(entry)
        if cached is not None:
            self.hits += 1
            return cached
        encoded = _jpeg(data, size, quality)
        self._entries[entry] = encoded
        self.encodes += 1
        return encoded

    def describe(self) -> dict[str, int]:
        """What the cache saved and what it cost, for the stage's own record."""

        return {"encodes": self.encodes, "hits": self.hits, "pages": len(self._entries)}


def _jpeg(data: bytes, size: tuple[int, int], quality: int) -> bytes:
    with Image.open(io.BytesIO(data)) as source:
        image = source.convert("RGB")
        if image.size != size:
            image = image.resize(size, Image.LANCZOS)
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=quality, optimize=True)
        return buffer.getvalue()


def _encode_page(
    data: bytes,
    size: tuple[int, int],
    quality: int,
    *,
    key: str | None,
    cache: EncodedPageCache | None,
) -> bytes:
    if cache is None or key is None:
        return _jpeg(data, size, quality)
    return cache.encode(key, data, size=size, quality=quality)


def fit_page_images(
    images: Sequence[bytes],
    *,
    budget_bytes: int,
    keys: Sequence[str] | None = None,
    cache: EncodedPageCache | None = None,
) -> FittedImages:
    """Encode ``images`` so that all of them fit in ``budget_bytes``, or raise.

    A set already within budget is returned byte-for-byte: the reader keeps
    seeing exactly the rendered page the other checks saw, and only a set that
    would otherwise be refused is re-encoded.  The count is always preserved.

    ``keys`` names each page's stable identity and ``cache`` is the execution's
    encode cache; together they mean a page set that needs re-encoding is encoded
    once per page rather than once per question.  Both are optional so a caller
    without a cache gets the previous behaviour exactly.
    """

    pages = tuple(images)
    if not pages:
        raise ImageBudgetError("no page images were supplied")
    page_keys = tuple(keys) if keys is not None else ()
    if page_keys and len(page_keys) != len(pages):
        raise ValueError("each page image needs one cache key")
    budget = int(budget_bytes)
    total = _total(pages)
    if total <= budget:
        return FittedImages(pages, "image/png", "PNG", 1.0, None, total)

    # A page that cannot be decoded is refused here, as a fact about the pages.
    # Letting PIL's own error escape aborted the whole run for one unreadable
    # page, instead of recording that question as unavailable and sending it to a
    # person the way every other unreadable page is handled.
    try:
        with Image.open(io.BytesIO(pages[0])) as probe:
            width, height = probe.size
    except (UnidentifiedImageError, OSError, ValueError) as error:
        raise ImageBudgetError(
            "a page image could not be decoded, so no page could be dropped to "
            f"fit the budget ({error})"
        ) from error
    for scale in _SCALES:
        size = (max(1, int(width * scale)), max(1, int(height * scale)))
        for quality in _QUALITIES:
            try:
                encoded = tuple(
                    _encode_page(
                        page,
                        size,
                        quality,
                        key=page_keys[index] if page_keys else None,
                        cache=cache,
                    )
                    for index, page in enumerate(pages)
                )
            except (UnidentifiedImageError, OSError, ValueError) as error:
                raise ImageBudgetError(
                    "a page image could not be decoded, so no page could be "
                    f"dropped to fit the budget ({error})"
                ) from error
            encoded_total = _total(encoded)
            if encoded_total <= budget:
                return FittedImages(
                    encoded, "image/jpeg", "JPEG", scale, quality, encoded_total
                )

    raise ImageBudgetError(
        f"{len(pages)} page(s) could not be encoded within {budget} bytes "
        f"(smallest attempt at scale {MIN_SCALE} was still too large); "
        "no page was dropped."
    )


__all__ = [
    "MIN_SCALE",
    "EncodedPageCache",
    "FittedImages",
    "ImageBudgetError",
    "fit_page_images",
]
