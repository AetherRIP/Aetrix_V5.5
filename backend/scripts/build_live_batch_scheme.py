"""Build the 34-page mark scheme used for the live batching check.

Pages 1-24 carry a text layer; pages 25-34 are rebuilt as page images with no
text layer, which is the reported shape: a scanned tail past the 24-page image
window. The content is a small but complete scheme — 12 questions, 40 marks —
so the extracted blueprint and criteria can be checked against known numbers.

    .venv/Scripts/python.exe scripts/build_live_batch_scheme.py <output.pdf>
"""

from __future__ import annotations

import io
import sys
from pathlib import Path

import fitz
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

# question_id -> (marks, [(code, marks, description), ...], first page)
SCHEME: list[tuple[int, int, list[tuple[str, int, str]], int]] = [
    (1, 4, [("M1", 1, "correct substitution into speed = distance / time"),
            ("A1", 2, "speed = 12.5 m/s"),
            ("B1", 1, "unit stated as m/s")], 1),
    (2, 3, [("M1", 1, "uses density = mass / volume"),
            ("A1", 1, "density = 2.7 g/cm3"),
            ("B1", 1, "answer rounded to 2 significant figures")], 3),
    (3, 4, [("M1", 2, "rearranges v = u + at for a"),
            ("A1", 1, "a = 2.0 m/s2"),
            ("B1", 1, "direction stated")], 5),
    (4, 3, [("M1", 1, "kinetic energy = 1/2 m v^2"),
            ("A1", 1, "KE = 810 J"),
            ("B1", 1, "correct unit")], 8),
    (5, 4, [("M1", 2, "uses Q = mc temperature change"),
            ("A1", 1, "Q = 4200 J"),
            ("B1", 1, "states energy is transferred to the surroundings")], 11),
    (6, 3, [("M1", 1, "reads the gradient of the graph"),
            ("A1", 1, "gradient = 0.4"),
            ("B1", 1, "interprets the gradient as acceleration")], 14),
    (7, 5, [("M1", 2, "combines the two resistances in series"),
            ("M2", 2, "current = 0.25 A"),
            ("A1", 1, "power = 3.1 W")], 17),
    (8, 4, [("M1", 1, "uses the wave equation"),
            ("A1", 1, "frequency = 250 Hz"),
            ("B1", 1, "period = 0.004 s"),
            ("B1", 1, "correct unit for period")], 20),
    (9, 3, [("M1", 1, "moment = force x perpendicular distance"),
            ("A1", 1, "moment = 24 N m"),
            ("B1", 1, "states the direction of the moment")], 24),
    (10, 3, [("M1", 1, "identifies the component along the slope"),
            ("A1", 1, "component = 49 N"),
            ("B1", 1, "comment on friction")], 26),
    (11, 3, [("M1", 1, "uses efficiency = useful / total"),
            ("A1", 1, "efficiency = 0.72"),
            ("B1", 1, "efficiency stated as 72%")], 29),
    (12, 4, [("M1", 2, "uses the pressure difference with depth"),
            ("A1", 1, "pressure = 1.2 x 10^5 Pa"),
            ("B1", 1, "compares with atmospheric pressure")], 32),
]

PAGES = 34
TEXT_LAYER_LAST = 24


def _page_index_for_question(question_id: int) -> int:
    for qid, _marks, _criteria, page in SCHEME:
        if qid == question_id:
            return page
    raise KeyError(question_id)


def _content_by_page() -> dict[int, list[str]]:
    pages: dict[int, list[str]] = {}
    for question_id, marks, criteria, start in SCHEME:
        lines = [f"Question {question_id} ({marks} marks)"]
        lines.extend(
            f"  {code} {weight}: {description}" for code, weight, description in criteria
        )
        lines.append("")
        # A block never runs past the page it starts on.
        pages.setdefault(start, []).extend(lines)
    return pages


def build(path: Path) -> None:
    content = _content_by_page()
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    height = A4[1]
    for index in range(1, PAGES + 1):
        pdf.setFont("Helvetica-Bold", 11)
        pdf.drawString(56, height - 60, "Aetrix live batching check - mark scheme")
        pdf.setFont("Helvetica", 9)
        pdf.drawString(56, height - 76, f"Page {index} of {PAGES}")
        y = height - 110
        for line in content.get(index, []):
            pdf.setFont("Courier", 9)
            pdf.drawString(56, y, line)
            y -= 14
        if index not in content:
            pdf.setFont("Courier", 9)
            pdf.drawString(56, height - 110, "(continued)")
        pdf.showPage()
    pdf.save()

    document = fitz.open(stream=buffer.getvalue(), filetype="pdf")
    for page_number in range(TEXT_LAYER_LAST + 1, PAGES + 1):
        page = document[page_number - 1]
        rect = fitz.Rect(page.rect)
        pixmap = page.get_pixmap(dpi=110)
        image = pixmap.tobytes("jpeg")
        document.delete_page(page_number - 1)
        new_page = document.new_page(page_number - 1, width=rect.width, height=rect.height)
        new_page.insert_image(new_page.rect, stream=image)

    document.save(str(path))

    check = fitz.open(str(path))
    print(f"pages: {check.page_count}")
    for number in (1, 24, 25, 34):
        text = check[number - 1].get_text().strip()
        print(f"  page {number}: text_chars={len(text)}")
    text_pages = sum(1 for page in check if page.get_text().strip())
    print(f"pages_with_text_layer: {text_pages}")


if __name__ == "__main__":
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "live-34-page-scheme.pdf")
    build(target)
    print(f"written: {target} ({target.stat().st_size} bytes)")
