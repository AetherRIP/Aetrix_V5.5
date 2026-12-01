"""A scanned page reaches the comparison only through the local OCR engine.

A page whose PDF carried no text layer was previously compared as textless, so a
scan could never contribute evidence.  These tests pin the wiring that makes it
contribute *and* the two properties that must survive: the provenance travels
with the page, and text the engine does not trust is withheld rather than
compared as if the page had said it.

No engine is required — ``transcribe`` is replaced — so the contract holds on a
machine with no OCR installed.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from app.correction import ocr, paper_extraction
from app.correction.aetrix.pipeline import AetrixPipeline
from app.storage.base import StorageError


class _Storage:
    def __init__(self, data: bytes = b"png", *, error: Exception | None = None) -> None:
        self.data = data
        self.error = error
        self.read_keys: list[str] = []

    def read(self, key: str) -> bytes:
        self.read_keys.append(key)
        if self.error is not None:
            raise self.error
        return self.data


def _page(*, text: str | None, index: int = 1) -> SimpleNamespace:
    return SimpleNamespace(
        page_index=index,
        text_excerpt=text,
        storage_key=f"page-{index}.png",
        id=uuid.uuid4(),
        printed_page_number=None,
        document_id=uuid.uuid4(),
    )


@pytest.fixture
def pipeline() -> AetrixPipeline:
    return AetrixPipeline()


def test_embedded_text_is_used_without_reading_the_image(
    pipeline: AetrixPipeline, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = _Storage()
    calls: list[int] = []
    monkeypatch.setattr(
        ocr,
        "transcribe",
        lambda image, index, engine=None: calls.append(index),  # type: ignore[arg-type]
    )

    page = _page(text="2x + 3 = 7")

    source = pipeline._source_page(page, storage)

    assert source.text == "2x + 3 = 7"
    assert source.text_source == paper_extraction.METHOD_TEXT_LAYER
    assert source.ocr_confidence is None
    assert storage.read_keys == []
    assert calls == []


def test_a_scan_is_read_by_ocr_and_keeps_its_provenance(
    pipeline: AetrixPipeline, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = _Storage(b"page-image")
    reading = ocr.OcrPage(
        page_index=3,
        status=ocr.STATUS_TEXT,
        text="Expand 6(4-3y)\n24 - 18y",
        confidence=0.93,
        engine="stub",
    )
    monkeypatch.setattr(ocr, "transcribe", lambda image, index, engine=None: reading)

    source = pipeline._source_page(_page(text=None, index=3), storage)

    assert storage.read_keys == ["page-3.png"]
    assert source.text == "Expand 6(4-3y)\n24 - 18y"
    assert source.text_source == ocr.METHOD_OCR
    assert source.ocr_status == ocr.STATUS_TEXT
    assert source.ocr_confidence == pytest.approx(0.93)


def test_untrusted_ocr_text_is_withheld_not_compared(
    pipeline: AetrixPipeline, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = _Storage()
    reading = ocr.OcrPage(
        page_index=1,
        status=ocr.STATUS_LOW_CONFIDENCE,
        text="y°-2y+1oy-20",
        confidence=0.31,
        engine="stub",
    )
    monkeypatch.setattr(ocr, "transcribe", lambda image, index, engine=None: reading)

    source = pipeline._source_page(_page(text=None), storage)

    # The reading is recorded, but it is not offered as the page's text, so the
    # comparison reports NO_TEXT_LAYER / UNVERIFIABLE instead of comparing it.
    assert source.text is None
    assert source.ocr_status == ocr.STATUS_LOW_CONFIDENCE
    assert source.has_text is False


def test_a_page_missing_from_storage_stays_textless_instead_of_failing(
    pipeline: AetrixPipeline,
) -> None:
    storage = _Storage(error=StorageError("purged"))

    source = pipeline._source_page(_page(text=None), storage)

    assert source.text is None
    assert source.text_source == paper_extraction.METHOD_TEXT_LAYER
    assert storage.read_keys == ["page-1.png"]
