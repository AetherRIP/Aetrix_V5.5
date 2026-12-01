"""OCR is optional, and its uncertainty must survive into the extraction path.

These tests never require an installed engine: the engine is injected, so the
contract is pinned regardless of what this machine happens to have.  The two
properties that matter are that nothing is invented (no text, confidence or
regions) and that low-confidence text cannot become a confirmed comparison.
"""

from __future__ import annotations

from app.correction import ocr, paper_extraction


class _Engine:
    name = "stub-ocr"
    version = "9.9"

    def __init__(self, *, result=None, error: Exception | None = None) -> None:
        self._result = result
        self._error = error
        self.calls: list[int] = []

    def transcribe(self, image: bytes, page_index: int) -> ocr.OcrResult:
        self.calls.append(page_index)
        if self._error is not None:
            raise self._error
        assert self._result is not None
        return self._result


def test_high_confidence_text_is_trusted_and_labelled_as_ocr() -> None:
    engine = _Engine(
        result=ocr.OcrResult(text="1. Solve 3x + 5 = 20.", confidence=0.94)
    )
    page = ocr.transcribe(b"image", 1, engine=engine)

    assert page.status == ocr.STATUS_TEXT
    assert page.trusted is True
    assert page.confidence == 0.94
    assert page.text_source == ocr.METHOD_OCR
    source = page.to_source_page(page_id="p1")
    assert source.text == "1. Solve 3x + 5 = 20."
    assert source.text_source == ocr.METHOD_OCR
    assert source.ocr_confidence == 0.94


def test_low_confidence_text_is_kept_for_a_reviewer_but_never_compared() -> None:
    engine = _Engine(result=ocr.OcrResult(text="1. Solve 3x + 5 = 2O.", confidence=0.31))
    page = ocr.transcribe(b"image", 1, engine=engine)

    assert page.status == ocr.STATUS_LOW_CONFIDENCE
    assert page.trusted is False
    # The reviewer can still read what the engine thought it saw.
    assert page.text == "1. Solve 3x + 5 = 2O."

    extraction = paper_extraction.extract(
        [page.to_source_page()], document_id="paper", content_hash="c" * 64
    )
    assert extraction.status == paper_extraction.STATUS_NO_TEXT_LAYER
    assert extraction.pages_without_text == (1,)
    assert extraction.questions == ()


def test_trusted_ocr_text_reaches_extraction_with_its_source() -> None:
    engine = _Engine(result=ocr.OcrResult(text="1. Solve 3x + 5 = 20.", confidence=0.9))
    page = ocr.transcribe(b"image", 1, engine=engine)
    extraction = paper_extraction.extract(
        [page.to_source_page()], document_id="paper", content_hash="c" * 64
    )

    assert extraction.status == paper_extraction.STATUS_EXTRACTED
    assert extraction.text_sources == {ocr.METHOD_OCR: 1}
    assert extraction.record()["text_sources"] == {ocr.METHOD_OCR: 1}


def test_an_engine_failure_is_reported_and_produces_no_text() -> None:
    page = ocr.transcribe(
        b"image", 2, engine=_Engine(error=RuntimeError("decoder crashed"))
    )

    assert page.status == ocr.STATUS_FAILED
    assert page.trusted is False
    assert page.text is None
    assert page.regions == ()
    assert any("RuntimeError" in warning for warning in page.warnings)


def test_an_empty_image_is_not_read_as_a_silent_page() -> None:
    engine = _Engine(result=ocr.OcrResult(text="", confidence=None))
    page = ocr.transcribe(b"image", 1, engine=engine)

    assert page.status == ocr.STATUS_EMPTY
    assert page.trusted is False
    assert page.to_source_page().text is None


def test_no_installed_engine_is_reported_with_the_exact_requirement(
    monkeypatch,
) -> None:
    monkeypatch.setattr(ocr, "default_engine", lambda: None)
    monkeypatch.setattr(
        ocr,
        "engine_status",
        lambda: ocr.OcrEngineStatus(
            available=False,
            engine=None,
            version=None,
            reason="the tesseract binary is not on PATH",
            requirement=ocr.INSTALL_REQUIREMENT,
        ),
    )

    page = ocr.transcribe(b"image", 1)

    assert page.status == ocr.STATUS_UNAVAILABLE
    assert page.trusted is False
    assert page.text is None
    assert page.regions == ()
    assert any("tesseract" in warning for warning in page.warnings)
    assert any("pytesseract" in warning for warning in page.warnings)


def test_regions_are_preserved_only_when_the_engine_supplies_them() -> None:
    without = ocr.transcribe(
        b"image", 1, engine=_Engine(result=ocr.OcrResult(text="x = 5", confidence=0.9))
    )
    assert without.regions == ()

    region = ocr.OcrRegion(text="x", confidence=0.8, left=3, top=4, width=5, height=6)
    with_region = ocr.transcribe(
        b"image",
        1,
        engine=_Engine(
            result=ocr.OcrResult(text="x", confidence=0.8, regions=(region,))
        ),
    )
    assert with_region.regions == (region,)
    assert with_region.record()["regions"] == 1


def test_boxes_are_rebuilt_into_the_lines_the_parser_expects() -> None:
    regions = [
        ocr.OcrRegion(text="1. Solve", confidence=0.9, left=10, top=10, width=60, height=18),
        ocr.OcrRegion(text="3x + 5 = 20.", confidence=0.9, left=80, top=11, width=80, height=18),
        ocr.OcrRegion(text="M1", confidence=0.9, left=10, top=40, width=20, height=18),
        ocr.OcrRegion(text="for a method", confidence=0.9, left=40, top=41, width=70, height=18),
    ]

    assert ocr._join_lines(regions) == "1. Solve 3x + 5 = 20.\nM1 for a method"

    # Without geometry the words are kept, but no line structure is invented.
    blind = [ocr.OcrRegion(text="a", confidence=0.9), ocr.OcrRegion(text="b", confidence=0.9)]
    assert ocr._join_lines(blind) == "a b"


def test_the_engine_status_is_self_consistent() -> None:
    status = ocr.engine_status()
    if status.available:
        assert status.engine and status.version
    else:
        assert status.reason and status.requirement == ocr.INSTALL_REQUIREMENT
        assert ocr.default_engine() is None


def test_an_oversized_image_is_refused_before_the_engine_runs(monkeypatch) -> None:
    monkeypatch.setattr(ocr, "MAX_IMAGE_BYTES", 10)
    engine = _Engine(result=ocr.OcrResult(text="never read", confidence=0.99))

    page = ocr.transcribe(b"x" * 11, 1, engine=engine)

    assert page.status == ocr.STATUS_FAILED
    assert "byte" in page.warnings[0]
    # Refusing locally must not cost an engine pass over the data.
    assert engine.calls == []


def test_an_image_beyond_the_pixel_limit_is_refused(monkeypatch) -> None:
    from io import BytesIO

    from PIL import Image

    buffer = BytesIO()
    Image.new("L", (60, 60), color=255).save(buffer, "PNG")
    monkeypatch.setattr(ocr, "MAX_IMAGE_PIXELS", 100)
    engine = _Engine(result=ocr.OcrResult(text="never read", confidence=0.99))

    page = ocr.transcribe(buffer.getvalue(), 1, engine=engine)

    assert page.status == ocr.STATUS_FAILED
    assert "60x60" in page.warnings[0]
    assert engine.calls == []
