"""The local OCR engine, on real images it has to read.

These tests are gated on an installed engine: they exercise the genuine reader,
not a stub, so they run where RapidOCR (or Tesseract) is present and are reported
as skipped where it is not.  Nothing here fabricates text: every page is drawn by
Pillow from known strings, so the expected words are known before the engine sees
them.

The block below also pins the uncertainty rules that make OCR safe to use at all:
blank, blurred and corrupted pages produce no text, and a page the engine could
not read cannot become a trusted source page.
"""

from __future__ import annotations

import io

import pytest
from app.correction import ocr, paper_extraction, scheme_extraction
from app.correction.paper_extraction import SourcePage
from PIL import Image, ImageDraw, ImageFilter, ImageFont

ENGINE = ocr.engine_status()
pytestmark = pytest.mark.skipif(
    not ENGINE.available, reason=f"no local OCR engine: {ENGINE.reason}"
)

LINES = [
    "1. Solve 3x + 5 = 20.  (2 marks)",
    "M1  for subtracting 5 from both sides",
    "A1  cao  x = 5",
    "2. Solve 2x + y = 7 and x - y = 2.  (2 marks)",
    "M1  for eliminating a variable",
    "A1  ft cao  x = 2, y = 3",
]


def _font(size: int = 30) -> ImageFont.ImageFont:
    for candidate in (
        "C:/Windows/Fonts/arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _page(
    lines: list[str],
    *,
    size: tuple[int, int] = (1500, 460),
    font_size: int = 30,
    fill: int = 0,
) -> Image.Image:
    image = Image.new("L", size, 255)
    draw = ImageDraw.Draw(image)
    font = _font(font_size)
    for index, line in enumerate(lines):
        draw.text((40, 30 + index * (font_size + 38)), line, font=font, fill=fill)
    return image


def _png(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def test_a_clean_scan_is_read_and_parsed_with_criteria() -> None:
    page = ocr.transcribe(_png(_page(LINES)), 1)

    assert page.status == ocr.STATUS_TEXT
    assert page.trusted is True
    assert page.confidence is not None and page.confidence >= 0.8
    assert page.engine == ENGINE.engine
    assert page.text is not None and "Solve" in page.text
    # Six printed lines stay six lines, so a criterion stays on its own line.
    assert len(page.text.splitlines()) == len(LINES)

    source = page.to_source_page(page_id="scan-1")
    assert source.text_source == ocr.METHOD_OCR
    assert source.ocr_status == ocr.STATUS_TEXT

    extraction = scheme_extraction.extract(
        [source], document_id="scan", content_hash="c" * 64
    )
    assert extraction.status == scheme_extraction.STATUS_EXTRACTED
    assert {item.question for item in extraction.criteria} == {"1", "2"}
    assert extraction.total_for("1") == 2
    assert extraction.total_for("2") == 2
    assert extraction.text_sources == {ocr.METHOD_OCR: 1}


def test_a_rotated_scan_keeps_its_lines() -> None:
    rotated = _page(LINES).rotate(90, expand=True)
    page = ocr.transcribe(_png(rotated), 1)

    assert page.text is not None
    assert len(page.text.splitlines()) == len(LINES)
    assert any("rotated" in warning for warning in page.warnings)

    extraction = scheme_extraction.extract(
        [page.to_source_page()], document_id="scan", content_hash="d" * 64
    )
    assert extraction.status == scheme_extraction.STATUS_EXTRACTED
    assert {item.question for item in extraction.criteria} == {"1", "2"}


def test_two_columns_are_read_down_each_column_and_flagged() -> None:
    image = Image.new("L", (1500, 400), 255)
    draw = ImageDraw.Draw(image)
    font = _font()
    left = ["3. Solve 3x = 12 (2 marks)", "M1 divide by 3", "A1 x = 4"]
    right = ["4. Solve 2y = 8 (2 marks)", "M1 divide by 2", "A1 y = 4"]
    for index, line in enumerate(left):
        draw.text((40, 30 + index * 68), line, font=font, fill=0)
    for index, line in enumerate(right):
        draw.text((820, 30 + index * 68), line, font=font, fill=0)

    page = ocr.transcribe(_png(image), 1)

    assert page.text is not None
    assert len(page.text.splitlines()) == 6
    assert any("multi-column" in warning for warning in page.warnings)


def test_a_blank_page_is_empty_not_silent() -> None:
    page = ocr.transcribe(_png(Image.new("L", (1200, 400), 255)), 1)

    assert page.status in {ocr.STATUS_EMPTY, ocr.STATUS_LOW_CONFIDENCE}
    assert page.trusted is False
    assert page.to_source_page().text is None

    extraction = paper_extraction.extract(
        [page.to_source_page()], document_id="paper", content_hash="e" * 64
    )
    assert extraction.status == paper_extraction.STATUS_NO_TEXT_LAYER


def test_an_unreadable_scan_never_becomes_text() -> None:
    blurred = _page(LINES).filter(ImageFilter.GaussianBlur(6))
    page = ocr.transcribe(_png(blurred), 1)

    assert page.trusted is False
    assert page.to_source_page().text is None


def test_corrupted_image_data_fails_safely() -> None:
    page = ocr.transcribe(b"\x89PNG definitely not an image", 1)

    assert page.status == ocr.STATUS_FAILED
    assert page.text is None
    assert page.regions == ()
    assert page.warnings


def test_a_mixed_document_keeps_both_text_sources() -> None:
    native = SourcePage(page_index=1, text=LINES[0] + "\n" + LINES[1])
    scanned = ocr.transcribe(_png(_page(LINES[2:])), 2).to_source_page()

    extraction = paper_extraction.extract(
        [native, scanned], document_id="mixed", content_hash="f" * 64
    )

    assert extraction.status == paper_extraction.STATUS_EXTRACTED
    assert extraction.text_sources == {
        paper_extraction.METHOD_TEXT_LAYER: 1,
        ocr.METHOD_OCR: 1,
    }


def test_page_identity_and_provenance_survive_the_reader() -> None:
    page = ocr.transcribe(_png(_page(LINES[:2])), 7)

    assert page.page_index == 7
    assert page.to_source_page(page_id="p7").page_index == 7
    record = page.record()
    assert record["page_index"] == 7
    assert record["text_source"] == ocr.METHOD_OCR
    assert record["engine"] == ENGINE.engine
    assert record["regions"] >= 1
