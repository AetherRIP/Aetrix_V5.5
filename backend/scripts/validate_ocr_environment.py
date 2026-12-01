"""Validate the local OCR engine on the machine it will actually serve from.

This is the check that has to be run on the ARM64 host, by whoever has access to
it: the fixtures are generated from code, so no external material is needed, and
every number printed is measured rather than assumed.

    python scripts/validate_ocr_environment.py            # human summary
    python scripts/validate_ocr_environment.py --json     # machine summary

It exits 0 when the engine is installed and reads correctly, 1 when the engine is
missing (reported honestly, not as a failure of the page), and 2 when a fixture
that should read correctly did not.  Nothing here touches a provider, the
database or the network.
"""

from __future__ import annotations

import argparse
import io
import json
import platform
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.correction import ocr

SAMPLE = [
    "1. Solve 3x + 5 = 20.  (2 marks)",
    "M1  for subtracting 5 from both sides",
    "A1  cao  x = 5",
    "2. Solve 2x + y = 7 and x - y = 2.  (2 marks)",
    "M1  for eliminating a variable",
    "A1  ft cao  x = 2, y = 3",
]

FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
    "C:/Windows/Fonts/arial.ttf",
)


def font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for candidate in FONT_CANDIDATES:
        if Path(candidate).is_file():
            return ImageFont.truetype(candidate, size)
    return ImageFont.load_default()


def page(
    lines: list[str],
    *,
    size: tuple[int, int] = (1500, 460),
    px: int = 30,
    margin: int = 40,
    step: int | None = None,
    fill: int = 0,
    columns: list[tuple[int, list[str]]] | None = None,
) -> Image.Image:
    image = Image.new("L", size, 255)
    draw = ImageDraw.Draw(image)
    lettering = font(px)
    if columns:
        for x, column in columns:
            for row, line in enumerate(column):
                draw.text((x, margin + row * (step or px + 38)), line, font=lettering, fill=fill)
    else:
        for row, line in enumerate(lines):
            draw.text((margin, margin + row * (step or px + 38)), line, font=lettering, fill=fill)
    return image


def png(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def tokens(text: str | None) -> list[str]:
    return [part for part in re.split(r"[^0-9a-zA-Z]+", (text or "").lower()) if part]


def f1(expected: str, actual: str | None) -> float:
    want, got = tokens(expected), tokens(actual)
    if not want or not got:
        return 0.0
    common = sum(min(want.count(token), got.count(token)) for token in set(want))
    precision, recall = common / len(got), common / len(want)
    return 0.0 if not common else 2 * precision * recall / (precision + recall)


def rss_mb() -> float | None:
    try:
        import psutil

        return psutil.Process().memory_info().rss / 1e6
    except Exception:
        try:
            import resource

            usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            # Linux reports kilobytes, macOS bytes.
            return usage / 1e3 if sys.platform.startswith("linux") else usage / 1e6
        except Exception:
            return None


@dataclass
class Fixture:
    name: str
    image: bytes
    expected: str
    expect_status: tuple[str, ...] = field(default_factory=tuple)


def fixtures() -> list[Fixture]:
    clean = page(SAMPLE)
    sample_text = " ".join(SAMPLE)
    return [
        Fixture("clean", png(clean), sample_text, (ocr.STATUS_TEXT,)),
        Fixture(
            "low_resolution",
            png(page(SAMPLE, size=(460, 150), px=8, margin=6, step=22)),
            sample_text,
            (ocr.STATUS_TEXT, ocr.STATUS_LOW_CONFIDENCE, ocr.STATUS_EMPTY),
        ),
        Fixture("rotated_90", png(clean.rotate(90, expand=True)), sample_text, (ocr.STATUS_TEXT,)),
        Fixture("low_contrast", png(page(SAMPLE, fill=185)), sample_text),
        Fixture("blank", png(Image.new("L", (1500, 460), 255)), "", (ocr.STATUS_EMPTY,)),
        Fixture(
            "blurred",
            png(clean.filter(ImageFilter.GaussianBlur(6))),
            sample_text,
            (ocr.STATUS_EMPTY, ocr.STATUS_LOW_CONFIDENCE, ocr.STATUS_TEXT),
        ),
        Fixture(
            "two_column",
            png(
                page(
                    [],
                    columns=[
                        (40, ["1. Solve 3x = 12 (2 marks)", "M1 divide by 3", "A1 x = 4"]),
                        (800, ["2. Solve 2y = 8 (2 marks)", "M1 divide by 2", "A1 y = 4"]),
                    ],
                )
            ),
            "1. Solve 3x = 12 M1 divide by 3 A1 x = 4 2. Solve 2y = 8 M1 divide by 2 A1 y = 4",
            (ocr.STATUS_TEXT,),
        ),
        Fixture(
            "math_notation",
            png(
                page(
                    [
                        "3x - 5 = 10",
                        "x = 5",
                        "1/2 + 1/4 = 3/4",
                        "sqrt(16) = 4",
                        "x^2 + 3x - 2 = 0",
                    ]
                )
            ),
            "3x - 5 = 10 x = 5 1/2 + 1/4 = 3/4 sqrt(16) = 4 x^2 + 3x - 2 = 0",
        ),
        Fixture("similar_chars", png(page(["0 O o 1 l I 5 S 8 B 2 Z"])), "0 O o 1 l I 5 S 8 B 2 Z"),
        Fixture("corrupted", b"\x89PNG not really an image", "", (ocr.STATUS_FAILED,)),
    ]


def oversized_results() -> list[dict[str, object]]:
    """Both limits are exercised with real input, not by patching the constants."""

    results: list[dict[str, object]] = []
    image = Image.new("L", (8000, 6000), 255)
    payload = png(image)
    page_result = ocr.transcribe(payload, 1, engine=None)
    results.append(
        {
            "case": "pixels_above_limit",
            "image": f"{image.width}x{image.height}",
            "bytes": len(payload),
            "pixels": image.width * image.height,
            "pixel_limit": ocr.MAX_IMAGE_PIXELS,
            "status": page_result.status,
            "warning": page_result.warnings[0] if page_result.warnings else None,
        }
    )

    # A payload larger than MAX_IMAGE_BYTES cannot be an image at all; the byte
    # gate must still refuse it before any decode or inference.
    payload = b"\x00" * (ocr.MAX_IMAGE_BYTES + 1)
    page_result = ocr.transcribe(payload, 1, engine=None)
    results.append(
        {
            "case": "bytes_above_limit",
            "bytes": len(payload),
            "byte_limit": ocr.MAX_IMAGE_BYTES,
            "status": page_result.status,
            "warning": page_result.warnings[0] if page_result.warnings else None,
        }
    )
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="print one JSON object")
    arguments = parser.parse_args()

    status = ocr.engine_status()
    disk = shutil.disk_usage(Path.cwd())
    report: dict[str, object] = {
        "platform": {
            "machine": platform.machine(),
            "system": f"{platform.system()} {platform.release()}",
            "python": platform.python_version(),
            "disk_free_gb": round(disk.free / 1e9, 1),
        },
        "engine": status.record(),
        "limits": {
            "max_image_bytes": ocr.MAX_IMAGE_BYTES,
            "max_image_pixels": ocr.MAX_IMAGE_PIXELS,
            "min_confidence": ocr.MIN_CONFIDENCE,
        },
        "fixtures": [],
        "steady_state": {},
        "oversized": [],
    }

    if not status.available:
        print(json.dumps(report, indent=2) if arguments.json else "")
        print(f"OCR engine unavailable: {status.reason}", file=sys.stderr)
        print(f"Requirement: {status.requirement}", file=sys.stderr)
        return 1

    failures: list[str] = []
    baseline = rss_mb()
    peak = baseline or 0.0
    for fixture in fixtures():
        before = rss_mb()
        started = time.perf_counter()
        result = ocr.transcribe(fixture.image, 1)
        seconds = time.perf_counter() - started
        after = rss_mb()
        peak = max(peak, after or 0.0)
        score = f1(fixture.expected, result.text)
        row = {
            "fixture": fixture.name,
            "status": result.status,
            "confidence": result.confidence,
            "seconds": round(seconds, 2),
            "regions": len(result.regions),
            "lines": len((result.text or "").splitlines()),
            "f1": round(score, 2),
            "rss_delta_mb": None if before is None or after is None else round(after - before, 1),
        }
        report["fixtures"].append(row)  # type: ignore[index]
        if fixture.expect_status and result.status not in fixture.expect_status:
            failures.append(f"{fixture.name}: {result.status} not in {fixture.expect_status}")
        if arguments.json is False:
            confidence = "-" if result.confidence is None else f"{result.confidence:.2f}"
            print(
                f"{fixture.name:16} {result.status:20} {confidence:>5} {seconds:6.2f}s "
                f"{len(result.regions):3} regions {row['lines']:2} lines F1 {score:4.2f}"
            )

    clean = png(page(SAMPLE))
    warm: list[float] = []
    for _ in range(3):
        started = time.perf_counter()
        ocr.transcribe(clean, 1)
        warm.append(round(time.perf_counter() - started, 2))
    report["steady_state"] = {
        "warm_page_seconds": warm,
        "median_warm_seconds": sorted(warm)[len(warm) // 2],
        "peak_rss_mb": None if not peak else round(peak, 0),
    }
    report["oversized"] = oversized_results()  # type: ignore[index]
    for case in report["oversized"]:  # type: ignore[index]
        if case["status"] != ocr.STATUS_FAILED:
            failures.append(f"{case['case']}: refused with {case['status']}, expected OCR_FAILED")

    if arguments.json:
        print(json.dumps(report, indent=2))
    else:
        print(
            f"\nwarm pages: {warm} s | peak RSS {report['steady_state']['peak_rss_mb']} MB"  # type: ignore[index]
        )
        for case in report["oversized"]:  # type: ignore[index]
            print(f"oversized/{case['case']}: {case['status']} — {case['warning']}")
        print("\nresult:", "OK" if not failures else "FAIL")
        for failure in failures:
            print("  -", failure)
    return 0 if not failures else 2


if __name__ == "__main__":
    raise SystemExit(main())
