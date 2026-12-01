"""Optional local OCR for pages with no text layer.

A scanned page has no embedded text, so the engine currently reports
``NO_TEXT_LAYER`` and treats the comparison as unverifiable.  That is honest, and
this module does not change it unless a real local OCR engine is installed.

The design rules follow the rest of the extraction path:

* **No fabrication.**  Text, confidence and regions come from the engine or not
  at all.  A page the engine could not read stays unreadable; it is never given
  an empty string that later looks like "the page said nothing".
* **Uncertainty is explicit.**  Text below ``MIN_CONFIDENCE`` is kept for a
  reviewer but is *not* trusted for comparison, so a faint scan cannot become a
  confirmed discrepancy.
* **Local only.**  No provider is called; OCR never spends primary examiner
  quota.  The engine is a swappable protocol so a different local reader can be
  added without touching reconciliation.

No OCR engine is bundled.  ``engine_status()`` reports exactly what is missing,
and ``transcribe`` returns ``UNAVAILABLE`` rather than pretending to read.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from typing import Any, Protocol

from .paper_extraction import SourcePage

#: Minimum mean word confidence for OCR text to be used in a comparison.  Below
#: it the text is retained for a human and nothing is concluded from it.
MIN_CONFIDENCE = 0.60

STATUS_TEXT = "OCR_TEXT"
STATUS_LOW_CONFIDENCE = "OCR_LOW_CONFIDENCE"
STATUS_EMPTY = "OCR_EMPTY"
STATUS_UNAVAILABLE = "OCR_UNAVAILABLE"
STATUS_FAILED = "OCR_FAILED"

#: A page is refused before the engine sees it when its encoded image or decoded
#: pixel count is beyond what one mark-scheme page can legitimately be.  These
#: bound memory and time; they are not a quality judgement.
MAX_IMAGE_BYTES = 25_000_000
MAX_IMAGE_PIXELS = 40_000_000

METHOD_OCR = "OCR_LOCAL"

#: What installing OCR would take.  Stated once, used by the API and reports.
INSTALL_REQUIREMENT = (
    "A local OCR engine is not installed. Install the Tesseract binary "
    "(tesseract-ocr) with the `pytesseract` package, or the `rapidocr-onnxruntime` "
    "package (bundled models, no system binary); no cloud OCR or provider "
    "request is used."
)


@dataclass(frozen=True, slots=True)
class OcrRegion:
    """One recognised region, only when the engine actually reported one."""

    text: str
    confidence: float | None
    left: int | None = None
    top: int | None = None
    width: int | None = None
    height: int | None = None


@dataclass(frozen=True, slots=True)
class OcrResult:
    """What an engine returned for one page image."""

    text: str
    confidence: float | None
    regions: tuple[OcrRegion, ...] = ()


class OcrEngine(Protocol):
    name: str
    version: str

    def transcribe(self, image: bytes, page_index: int) -> OcrResult: ...


@dataclass(frozen=True, slots=True)
class OcrPage:
    """One page's OCR outcome, with its provenance and what may be trusted."""

    page_index: int
    status: str
    text: str | None = None
    confidence: float | None = None
    engine: str | None = None
    version: str | None = None
    regions: tuple[OcrRegion, ...] = ()
    warnings: tuple[str, ...] = ()
    text_source: str = METHOD_OCR

    @property
    def trusted(self) -> bool:
        """Whether this text may be compared as if the page had said it.

        Empty text, a failed read and a low-confidence read are all untrusted;
        the caller then reports the page as unverifiable instead of concluding
        that the source was silent.
        """

        return (
            self.status == STATUS_TEXT
            and bool((self.text or "").strip())
            and (self.confidence is None or self.confidence >= MIN_CONFIDENCE)
        )

    def to_source_page(
        self,
        *,
        page_id: str | None = None,
        printed_page_number: int | None = None,
    ) -> SourcePage:
        """The page as the extraction readers see it.

        Untrusted text is withheld, so ``paper_extraction`` reports
        ``NO_TEXT_LAYER`` and reconciliation says ``UNVERIFIABLE`` rather than
        comparing a guess.
        """

        return SourcePage(
            page_index=self.page_index,
            text=self.text if self.trusted else None,
            page_id=page_id,
            printed_page_number=printed_page_number,
            text_source=self.text_source,
            ocr_confidence=self.confidence,
            ocr_status=self.status,
        )

    def record(self) -> dict[str, Any]:
        return {
            "page_index": self.page_index,
            "status": self.status,
            "trusted": self.trusted,
            "confidence": self.confidence,
            "engine": self.engine,
            "version": self.version,
            "text_source": self.text_source,
            "regions": len(self.regions),
            "chars": len(self.text or ""),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True, slots=True)
class OcrEngineStatus:
    available: bool
    engine: str | None
    version: str | None
    reason: str | None = None
    requirement: str | None = None

    def record(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "engine": self.engine,
            "version": self.version,
            "reason": self.reason,
            "requirement": self.requirement,
        }


class TesseractEngine:
    """A local Tesseract reader, used only when both parts are installed."""

    name = "tesseract"

    def __init__(self, module: Any) -> None:
        self._pytesseract = module
        version = getattr(module, "get_tesseract_version", None)
        try:
            self.version = str(version()) if callable(version) else "unknown"
        except Exception:
            self.version = "unknown"

    def transcribe(self, image: bytes, page_index: int) -> OcrResult:
        from io import BytesIO

        from PIL import Image

        picture = Image.open(BytesIO(image))
        data = self._pytesseract.image_to_data(
            picture, output_type=self._pytesseract.Output.DICT
        )
        words: list[str] = []
        confidences: list[float] = []
        regions: list[OcrRegion] = []
        for index, raw in enumerate(data.get("text") or []):
            text = str(raw or "").strip()
            if not text:
                continue
            try:
                confidence = float(data["conf"][index])
            except (KeyError, IndexError, TypeError, ValueError):
                confidence = -1.0
            normalised = confidence / 100.0 if confidence >= 0 else None
            words.append(text)
            if normalised is not None:
                confidences.append(normalised)
            regions.append(
                OcrRegion(
                    text=text,
                    confidence=normalised,
                    left=_int(data.get("left"), index),
                    top=_int(data.get("top"), index),
                    width=_int(data.get("width"), index),
                    height=_int(data.get("height"), index),
                )
            )
        mean = sum(confidences) / len(confidences) if confidences else None
        return OcrResult(
            text=_join_lines(regions),
            confidence=mean,
            regions=tuple(regions),
        )


class RapidOcrEngine:
    """A local ONNX OCR reader with models bundled in the wheel.

    It needs no system binary and no elevation, which makes it the engine that
    works on a machine where installing Tesseract is not permitted.  The models
    are the package's own; nothing is downloaded at request time.
    """

    name = "rapidocr-onnxruntime"

    def __init__(self, module: Any) -> None:
        self._module = module
        try:
            from importlib.metadata import version

            self.version = version("rapidocr-onnxruntime")
        except Exception:
            self.version = "unknown"
        self._reader = module.RapidOCR()

    def transcribe(self, image: bytes, page_index: int) -> OcrResult:
        result, _elapse = self._reader(image)
        words: list[str] = []
        confidences: list[float] = []
        regions: list[OcrRegion] = []
        for item in result or []:
            try:
                box, text, score = item
            except (TypeError, ValueError):
                continue
            text = str(text or "").strip()
            if not text:
                continue
            confidence = float(score) if score is not None else None
            words.append(text)
            if confidence is not None:
                confidences.append(confidence)
            regions.append(_region_from_box(text, confidence, box))
        mean = sum(confidences) / len(confidences) if confidences else None
        return OcrResult(
            text=_join_lines(regions), confidence=mean, regions=tuple(regions)
        )


def _join_lines(regions: list[OcrRegion]) -> str:
    """Rebuild printed lines from the engine's boxes.

    The mark-scheme grammar is line-oriented: a criterion is recognised on its
    own line, and a wrapped criterion continues the previous one.  A single
    space-joined run destroys that structure, so a scan whose boxes are known is
    reassembled by geometry:

    * upright text: one line per horizontal band;
    * side-by-side columns: each column is read down, not across the gutter;
    * a rotated page: boxes are transposed, so lines are the vertical strips.

    Boxes the engine did not supply are never invented; such text is returned as
    a single run and the page carries a warning.
    """

    if not regions:
        return ""
    if any(
        region.top is None or region.left is None or region.height is None
        or region.width is None
        for region in regions
    ):
        return " ".join(region.text for region in regions)

    median_height = _median([region.height or 0 for region in regions])
    median_width = _median([region.width or 0 for region in regions])
    if median_height > median_width * 1.5:
        return _join_rotated(regions)

    columns = _x_bands(regions, gap=max(median_height * 4, 40))
    if len(columns) > 1 and all(_rows(column) and len(_rows(column)) >= 2 for column in columns):
        return "\n".join(
            _join_rows(column)
            for column in sorted(columns, key=lambda band: min(r.left or 0 for r in band))
        )
    return _join_rows(regions)


def _median(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return float(ordered[len(ordered) // 2])


def _rows(regions: list[OcrRegion]) -> list[list[OcrRegion]]:
    lines: list[list[OcrRegion]] = []
    for region in sorted(regions, key=lambda item: (item.top or 0, item.left or 0)):
        centre = (region.top or 0) + (region.height or 0) / 2
        for line in lines:
            reference = line[0]
            reference_centre = (reference.top or 0) + (reference.height or 0) / 2
            tolerance = max(reference.height or 0, region.height or 0) * 0.6
            if abs(centre - reference_centre) <= tolerance:
                line.append(region)
                break
        else:
            lines.append([region])
    return lines


def _join_rows(regions: list[OcrRegion]) -> str:
    return "\n".join(
        " ".join(item.text for item in sorted(line, key=lambda entry: entry.left or 0))
        for line in _rows(regions)
    )


def _x_bands(regions: list[OcrRegion], *, gap: float) -> list[list[OcrRegion]]:
    """Split regions into horizontal bands separated by a wide gutter."""

    bands: list[list[OcrRegion]] = []
    right = -1.0
    for region in sorted(regions, key=lambda item: item.left or 0):
        left = region.left or 0
        if not bands or left - right > gap:
            bands.append([region])
            right = left + (region.width or 0)
            continue
        bands[-1].append(region)
        right = max(right, left + (region.width or 0))
    return bands


def _join_rotated(regions: list[OcrRegion]) -> str:
    """Read rotated text: each original line became a vertical strip.

    Lines are grouped by horizontal position and ordered by it; within a strip the
    original text runs top-to-bottom, so that is the order kept.  A page rotated
    the other way may have its lines reversed, which is why the page is flagged
    and the text stays reviewable rather than silently trusted.
    """

    tolerance = max(_median([region.width or 0 for region in regions]) * 1.5, 8)
    strips: list[list[OcrRegion]] = []
    for region in sorted(regions, key=lambda item: item.left or 0):
        if not strips or (region.left or 0) - (strips[-1][0].left or 0) > tolerance:
            strips.append([region])
        else:
            strips[-1].append(region)
    return "\n".join(
        " ".join(item.text for item in sorted(strip, key=lambda entry: entry.top or 0))
        for strip in strips
    )


def _looks_rotated(regions: tuple[OcrRegion, ...] | list[OcrRegion]) -> bool:
    """Whether the boxes are taller than wide, which means the page is sideways."""

    located = [
        region
        for region in regions
        if region.height is not None and region.width is not None
    ]
    if len(located) < 2:
        return False
    return _median([region.height or 0 for region in located]) > (
        _median([region.width or 0 for region in located]) * 1.5
    )


def _image_problem(image: bytes) -> str | None:
    """Why this image is too large to process, or ``None`` when it fits."""

    if len(image) > MAX_IMAGE_BYTES:
        return (
            f"the page image is {len(image)} bytes, above the "
            f"{MAX_IMAGE_BYTES}-byte limit for one page"
        )
    try:
        from io import BytesIO

        from PIL import Image

        with Image.open(BytesIO(image)) as picture:
            width, height = picture.size
    except Exception:
        # An undecodable image is the engine's failure to report, in its own
        # words; it is not a size problem.
        return None
    if width * height > MAX_IMAGE_PIXELS:
        return (
            f"the page image is {width}x{height} pixels, above the "
            f"{MAX_IMAGE_PIXELS}-pixel limit for one page"
        )
    return None


def _rotate_bytes(image: bytes, degrees: int) -> bytes | None:
    try:
        from io import BytesIO

        from PIL import Image

        with Image.open(BytesIO(image)) as picture:
            turned = picture.rotate(degrees, expand=True)
            buffer = BytesIO()
            turned.save(buffer, "PNG")
            return buffer.getvalue()
    except Exception:
        return None


def _reread_upright(
    reader: OcrEngine, image: bytes, page_index: int
) -> tuple[OcrResult, str] | None:
    """Try both quarter turns and keep the first upright read, if any."""

    for degrees, label in ((-90, "clockwise"), (90, "counter-clockwise")):
        rotated = _rotate_bytes(image, degrees)
        if rotated is None:
            continue
        try:
            candidate = reader.transcribe(rotated, page_index)
        except Exception:
            continue
        if candidate.regions and not _looks_rotated(candidate.regions):
            return (
                candidate,
                f"rotated page re-read {label} before transcription so its lines "
                "keep their order",
            )
    return None


def _layout_notes(regions: list[OcrRegion]) -> tuple[str, ...]:
    """What the reader had to assume about the page's layout."""

    located = [
        region
        for region in regions
        if region.top is not None and region.left is not None
        and region.height is not None and region.width is not None
    ]
    if not located or len(located) != len(regions):
        return ()
    notes: list[str] = []
    median_height = _median([region.height or 0 for region in located])
    median_width = _median([region.width or 0 for region in located])
    if median_height > median_width * 1.5:
        notes.append(
            "rotated layout: lines were rebuilt from vertical strips; reading "
            "direction is not verified"
        )
        return tuple(notes)
    columns = _x_bands(located, gap=max(median_height * 4, 40))
    if len(columns) > 1 and all(len(_rows(column)) >= 2 for column in columns):
        notes.append(
            f"multi-column layout: {len(columns)} columns were read one after "
            "another, not across the gutter"
        )
    return tuple(notes)


def _region_from_box(
    text: str, confidence: float | None, box: Any
) -> OcrRegion:
    """A region from the engine's polygon, or coordinates omitted.

    A box that is not a sequence of four points is not turned into made-up
    coordinates: the text is kept and the geometry is left unknown.
    """

    try:
        xs = [int(point[0]) for point in box]
        ys = [int(point[1]) for point in box]
    except (TypeError, IndexError, ValueError):
        return OcrRegion(text=text, confidence=confidence)
    if not xs or not ys:
        return OcrRegion(text=text, confidence=confidence)
    return OcrRegion(
        text=text,
        confidence=confidence,
        left=min(xs),
        top=min(ys),
        width=max(xs) - min(xs),
        height=max(ys) - min(ys),
    )


def _int(values: Any, index: int) -> int | None:
    try:
        return int(values[index])
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def engine_status() -> OcrEngineStatus:
    """Whether a local OCR engine is installed, without installing anything.

    Tesseract is preferred when it is present because its confidence is reported
    per word; the bundled ONNX reader is used otherwise.  Both run locally.
    """

    if shutil.which("tesseract") is not None:
        try:
            import pytesseract
        except Exception:
            tesseract_reason = "the pytesseract package is not installed"
        else:
            try:
                version = str(pytesseract.get_tesseract_version())
            except Exception as error:  # pragma: no cover - installation specific
                tesseract_reason = (
                    f"the tesseract binary could not be run: {type(error).__name__}"
                )
            else:
                return OcrEngineStatus(
                    available=True, engine="tesseract", version=version
                )
    else:
        tesseract_reason = "the tesseract binary is not on PATH"

    try:
        from importlib.metadata import version

        rapidocr_version = version("rapidocr-onnxruntime")
        import rapidocr_onnxruntime  # noqa: F401
    except Exception:
        return OcrEngineStatus(
            available=False,
            engine=None,
            version=None,
            reason=(
                f"{tesseract_reason}; the rapidocr-onnxruntime package is not "
                "installed"
            ),
            requirement=INSTALL_REQUIREMENT,
        )
    return OcrEngineStatus(
        available=True, engine="rapidocr-onnxruntime", version=rapidocr_version
    )


def default_engine() -> OcrEngine | None:
    status = engine_status()
    if not status.available:
        return None
    if status.engine == "tesseract":
        import pytesseract

        return TesseractEngine(pytesseract)
    import rapidocr_onnxruntime

    return RapidOcrEngine(rapidocr_onnxruntime)


def transcribe(
    image: bytes,
    page_index: int,
    *,
    engine: OcrEngine | None = None,
) -> OcrPage:
    """Read one page image, or say exactly why it could not be read."""

    reader = engine if engine is not None else default_engine()
    if reader is None:
        status = engine_status()
        return OcrPage(
            page_index=page_index,
            status=STATUS_UNAVAILABLE,
            warnings=(
                status.reason or "no local OCR engine is available",
                status.requirement or INSTALL_REQUIREMENT,
            ),
        )
    if not image:
        return OcrPage(
            page_index=page_index,
            status=STATUS_EMPTY,
            engine=reader.name,
            version=reader.version,
            warnings=("the page image was empty",),
        )
    problem = _image_problem(image)
    if problem is not None:
        return OcrPage(
            page_index=page_index,
            status=STATUS_FAILED,
            engine=reader.name,
            version=reader.version,
            warnings=(problem,),
        )
    try:
        result = reader.transcribe(image, page_index)
    except Exception as error:
        return OcrPage(
            page_index=page_index,
            status=STATUS_FAILED,
            engine=reader.name,
            version=reader.version,
            warnings=(f"{type(error).__name__}: {error}",),
        )
    # A rotated page is re-read upright rather than reconstructed from transposed
    # boxes: box geometry says a page is sideways, but not which way round, and a
    # guessed reading direction would reverse a question's lines.
    layout_notes: list[str] = []
    if _looks_rotated(result.regions):
        reread = _reread_upright(reader, image, page_index)
        if reread is not None:
            result, note = reread
            layout_notes.append(note)
    text = str(result.text or "").strip()
    if not text:
        return OcrPage(
            page_index=page_index,
            status=STATUS_EMPTY,
            engine=reader.name,
            version=reader.version,
            confidence=result.confidence,
            regions=result.regions,
            warnings=("the engine recognised no text on this page",),
        )
    trusted = result.confidence is None or result.confidence >= MIN_CONFIDENCE
    # A page's layout is part of its provenance: a rotated page and a two-column
    # page were both reassembled by assumption, and the reviewer should see that.
    warnings = layout_notes + list(_layout_notes(list(result.regions)))
    if not trusted:
        warnings.append(
            f"mean confidence {result.confidence:.2f} is below {MIN_CONFIDENCE:.2f}; "
            "the text is shown to a reviewer but not used for comparison"
        )
    return OcrPage(
        page_index=page_index,
        status=STATUS_TEXT if trusted else STATUS_LOW_CONFIDENCE,
        text=text,
        confidence=result.confidence,
        engine=reader.name,
        version=reader.version,
        regions=result.regions,
        warnings=tuple(warnings),
    )


__all__ = [
    "INSTALL_REQUIREMENT",
    "METHOD_OCR",
    "MIN_CONFIDENCE",
    "STATUS_EMPTY",
    "STATUS_FAILED",
    "STATUS_LOW_CONFIDENCE",
    "STATUS_TEXT",
    "STATUS_UNAVAILABLE",
    "OcrEngine",
    "OcrEngineStatus",
    "OcrPage",
    "OcrRegion",
    "OcrResult",
    "TesseractEngine",
    "default_engine",
    "engine_status",
    "transcribe",
]
