"""Reading the question paper's own questions from its stored text layer.

The blueprint is a teacher's transcription of the paper.  Reconciliation against
it alone can only prove the blueprint agrees with the scheme — not that either
agrees with the paper the candidates actually sat.  This module closes that gap
using infrastructure the ingestion path already produced: every ``DocumentPage``
stores the PDF's embedded text (``text_excerpt``) beside its page number and
checksum.  Nothing here calls a provider, re-parses a PDF, or invents text.

Two limits are stated rather than hidden:

* a page with no text layer (a scan) contributes **no** text and is recorded as
  such, so the comparison can report ``UNVERIFIABLE`` instead of a false pass;
* question numbering is inferred conservatively.  When a number repeats, the
  extraction is marked ambiguous and the caller must report a mapping failure
  rather than trust a guess.

The same reader grounds the mark-scheme transcription: a criterion that claims a
source quote must have that quote (whitespace-insensitive) in the scheme's own
text layer.  That is how an error already present in an *approved* transcription
becomes visible.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .reconciliation import PaperQuestion

#: Bumped when the segmentation rules change, so stored extractions are known
#: to come from a particular reader.
PIPELINE_VERSION = "paper_text_layer/1"

STATUS_EXTRACTED = "EXTRACTED"
STATUS_NO_TEXT_LAYER = "NO_TEXT_LAYER"
STATUS_NO_QUESTIONS = "NO_QUESTIONS"

METHOD_TEXT_LAYER = "PDF_TEXT_LAYER"

#: Ingestion stores at most this many characters of a page's embedded text
#: (``documents/service.py`` writes ``page.text[:4000]``).  A page at the limit
#: may have been cut off, and the difference between "the rest of the page said
#: nothing" and "the rest of the page was not stored" is exactly the difference
#: between an honest absence finding and a fabricated one.
TEXT_EXCERPT_LIMIT = 4000

COMPLETENESS_COMPLETE = "COMPLETE_TEXT"
COMPLETENESS_TRUNCATED = "TRUNCATED_TEXT"
COMPLETENESS_NO_TEXT = "NO_TEXT_LAYER"

#: A question start: one or two digits at the left margin, followed by ``.``,
#: ``)`` or a space and a capital letter/bracket.  ``3x + 2`` is not a start
#: because a digit followed directly by a letter has no separator, and a number
#: is never accepted above ``MAX_QUESTION_NUMBER`` — exam papers do not have 47
#: questions, but working does have lines that begin with a number.
_QUESTION_START = re.compile(
    r"(?m)^[ \t]{0,3}(\d{1,2})(?:[.)]|\s(?=[A-Z(\[£]))"
)
_SUBPART = re.compile(r"(?m)^[ \t]{0,3}\(([a-h])\)")
_MARKS = re.compile(r"\(\s*(\d{1,2})\s*marks?\s*\)", re.IGNORECASE)
_WHITESPACE = re.compile(r"\s+")
#: Longest text kept for one question, so a mis-split cannot store a whole paper
#: under one number.
MAX_QUESTION_CHARS = 4000
MAX_QUESTION_NUMBER = 30


@dataclass(frozen=True, slots=True)
class SourcePage:
    """One stored page of a source document, with the page it came from."""

    page_index: int
    text: str | None
    page_id: str | None = None
    printed_page_number: int | None = None
    #: Where the text came from.  OCR text is not the same evidence as an
    #: embedded text layer, even when both produce words, so the source travels
    #: with the page instead of being assumed.
    text_source: str = METHOD_TEXT_LAYER
    ocr_confidence: float | None = None
    ocr_status: str | None = None

    @property
    def has_text(self) -> bool:
        return bool((self.text or "").strip())

    @property
    def completeness(self) -> str:
        """What is known about this page's stored text, without guessing.

        A stored excerpt shorter than the limit was stored whole.  One at or
        above it may have been cut off, and this build cannot tell — so it says
        so rather than assuming the page ended there.
        """

        if not self.has_text:
            return COMPLETENESS_NO_TEXT
        if len(self.text or "") >= TEXT_EXCERPT_LIMIT:
            return COMPLETENESS_TRUNCATED
        return COMPLETENESS_COMPLETE

    @property
    def complete(self) -> bool:
        return self.completeness == COMPLETENESS_COMPLETE


@dataclass(frozen=True, slots=True)
class ExtractedQuestion:
    number: str
    text: str
    pages: tuple[int, ...]
    marks: int | None = None
    subparts: tuple[str, ...] = ()
    #: False when any page this question was read from may be truncated.
    complete: bool = True


@dataclass(frozen=True, slots=True)
class PaperExtraction:
    """What the question paper itself says, and what could not be read."""

    document_id: str | None
    content_hash: str | None
    questions: tuple[ExtractedQuestion, ...]
    pages_with_text: tuple[int, ...]
    pages_without_text: tuple[int, ...]
    ambiguous: bool
    status: str
    #: Pages whose stored text may have been cut off by the storage limit.
    incomplete_pages: tuple[int, ...] = ()
    #: ``{text source: pages}`` for the pages that contributed text, so a report
    #: can say whether a comparison used digital text or OCR.
    text_sources: dict[str, int] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    method: str = METHOD_TEXT_LAYER
    pipeline_version: str = PIPELINE_VERSION

    @property
    def trusted(self) -> bool:
        """Whether a missing question may be treated as genuinely missing.

        Only a text-layer read that found questions, did not hit ambiguous
        numbering, and did not read any possibly truncated page can support that
        claim.  A scan or a cut-off page cannot: the missing text might contain
        the question.
        """

        return (
            self.status == STATUS_EXTRACTED
            and bool(self.pages_with_text)
            and not self.ambiguous
            and not self.incomplete_pages
        )

    def record(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "content_hash": self.content_hash,
            "method": self.method,
            "pipeline_version": self.pipeline_version,
            "status": self.status,
            "ambiguous": self.ambiguous,
            "pages_with_text": list(self.pages_with_text),
            "pages_without_text": list(self.pages_without_text),
            "incomplete_pages": list(self.incomplete_pages),
            "text_sources": dict(self.text_sources),
            "text_limit": TEXT_EXCERPT_LIMIT,
            "warnings": list(self.warnings),
            "questions": [
                {
                    "number": question.number,
                    "marks": question.marks,
                    "pages": list(question.pages),
                    "subparts": list(question.subparts),
                    "chars": len(question.text),
                    "complete": question.complete,
                }
                for question in self.questions
            ],
        }

    def paper_questions(
        self, leaves: Sequence[tuple[str, int, str | None, str]]
    ) -> tuple[PaperQuestion, ...]:
        """The extracted questions, with the blueprint supplying missing marks.

        A blueprint leaf the paper did not yield text for is still returned (with
        no text and no pages): the structural comparison then reports it against
        the scheme, exactly as before.  Marks prefer the paper's printed total
        when it parsed, because that is the source; the blueprint's value is kept
        in ``detail`` by the caller when they disagree.
        """

        by_number = {_key(question.number): question for question in self.questions}
        merged: list[PaperQuestion] = []
        for question_id, max_marks, _answer_type, _parent in leaves:
            found = by_number.get(_key(question_id))
            if found is None:
                merged.append(
                    PaperQuestion(number=str(question_id), marks=int(max_marks))
                )
                continue
            merged.append(
                PaperQuestion(
                    number=str(question_id),
                    marks=found.marks if found.marks is not None else int(max_marks),
                    # Text from a possibly truncated page is withheld from the
                    # content comparison: a missing trailing given would
                    # otherwise be read as a discrepancy in the scheme.
                    text=found.text if found.complete else None,
                    pages=found.pages,
                    subparts=found.subparts if found.complete else (),
                )
            )
        return tuple(merged)

    def question(self, number: str) -> ExtractedQuestion | None:
        """The extracted question for a leaf id, matched the same way as above."""

        wanted = _key(number)
        for question in self.questions:
            if _key(question.number) == wanted:
                return question
        return None


@dataclass(frozen=True, slots=True)
class UngroundedCriterion:
    question_id: str
    code: str
    claim: str


@dataclass(frozen=True, slots=True)
class SchemeGrounding:
    """Whether the approved scheme rows can be found in the scheme's own text."""

    available: bool
    #: True when some page may have been truncated, so a row that was not found
    #: proves nothing: its text may be in the part that was not stored.
    partial: bool = False
    pages_with_text: tuple[int, ...] = ()
    pages_without_text: tuple[int, ...] = ()
    ungrounded: tuple[UngroundedCriterion, ...] = ()
    checked: int = 0
    pipeline_version: str = PIPELINE_VERSION

    def record(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "partial": self.partial,
            "pages_with_text": list(self.pages_with_text),
            "pages_without_text": list(self.pages_without_text),
            "checked": self.checked,
            "ungrounded": [
                {
                    "question_id": item.question_id,
                    "code": item.code,
                    "claim": item.claim,
                }
                for item in self.ungrounded
            ],
            "pipeline_version": self.pipeline_version,
        }


def _key(number: str) -> str:
    return _WHITESPACE.sub("", str(number or "")).casefold()


def _clean(text: str) -> str:
    return _WHITESPACE.sub(" ", text).strip()


def _segments(text: str) -> list[tuple[int, int, str]]:
    """``(start, end, number)`` for each question start on one page."""

    starts: list[tuple[int, int, str]] = []
    for match in _QUESTION_START.finditer(text):
        number = int(match.group(1))
        if 1 <= number <= MAX_QUESTION_NUMBER:
            starts.append((match.start(), match.end(), str(number)))
    return starts


def extract(
    pages: Iterable[SourcePage],
    *,
    document_id: str | None = None,
    content_hash: str | None = None,
) -> PaperExtraction:
    """Segment the paper's text layer into questions, with their pages.

    A page whose text was stored is read in page order.  Text before the first
    question on a page continues the previous question; text on a page with no
    question start continues it too.  Nothing is attributed to a page it was not
    stored on.
    """

    ordered = sorted(pages, key=lambda page: int(page.page_index))
    with_text = tuple(int(page.page_index) for page in ordered if page.has_text)
    without_text = tuple(
        int(page.page_index) for page in ordered if not page.has_text
    )
    warnings: list[str] = []

    collected: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    seen: dict[str, int] = {}

    def open_question(number: str, page_index: int) -> dict[str, Any]:
        question = {"number": number, "chunks": [], "pages": [page_index]}
        collected.append(question)
        seen[number] = seen.get(number, 0) + 1
        return question

    for page in ordered:
        text = page.text or ""
        if not text.strip():
            continue
        page_index = int(page.page_index)
        segments = _segments(text)
        if not segments:
            if current is not None:
                current["chunks"].append(text)
                if page_index not in current["pages"]:
                    current["pages"].append(page_index)
            continue
        leading = text[: segments[0][0]]
        if current is not None and leading.strip():
            current["chunks"].append(leading)
            if page_index not in current["pages"]:
                current["pages"].append(page_index)
        for position, (_start, end, number) in enumerate(segments):
            following = (
                segments[position + 1][0] if position + 1 < len(segments) else len(text)
            )
            current = open_question(number, page_index)
            current["chunks"].append(text[end:following])

    duplicates = sorted(number for number, count in seen.items() if count > 1)
    ambiguous = bool(duplicates)
    if duplicates:
        warnings.append(
            "Question number(s) "
            + ", ".join(duplicates)
            + " appear more than once in the paper's text layer, so the numbering "
            "cannot be trusted without a human check."
        )

    completeness = {int(page.page_index): page.completeness for page in ordered}
    incomplete_pages = tuple(
        index
        for index, value in sorted(completeness.items())
        if value == COMPLETENESS_TRUNCATED
    )
    if incomplete_pages:
        warnings.append(
            "Page(s) "
            + ", ".join(str(page) for page in incomplete_pages)
            + " reached the stored-text limit and may be incomplete; content "
            "after the stored text was not read."
        )

    questions: list[ExtractedQuestion] = []
    for item in collected:
        # Subparts are line-anchored, so they are read before the text is
        # collapsed onto one line for comparison and display.
        raw = "\n".join(item["chunks"])
        subparts = tuple(dict.fromkeys(_SUBPART.findall(raw)))
        body = _clean(raw)
        if not body:
            continue
        marks = _MARKS.search(body)
        pages = tuple(sorted({int(page) for page in item["pages"]}))
        questions.append(
            ExtractedQuestion(
                number=str(item["number"]),
                text=body[:MAX_QUESTION_CHARS],
                pages=pages,
                marks=int(marks.group(1)) if marks else None,
                subparts=subparts,
                complete=all(
                    completeness.get(page) == COMPLETENESS_COMPLETE for page in pages
                ),
            )
        )

    if not with_text:
        status = STATUS_NO_TEXT_LAYER
        warnings.append(
            "The question paper has no embedded text layer on any page, so its "
            "content could not be read independently; this is not a match."
        )
    elif not questions:
        status = STATUS_NO_QUESTIONS
        warnings.append(
            "The question paper's text layer was read but no question numbering "
            "could be recognised, so no content comparison is possible."
        )
    else:
        status = STATUS_EXTRACTED

    return PaperExtraction(
        document_id=document_id,
        content_hash=content_hash,
        questions=tuple(questions),
        pages_with_text=with_text,
        pages_without_text=without_text,
        ambiguous=ambiguous,
        status=status,
        incomplete_pages=incomplete_pages,
        text_sources=dict(
            Counter(page.text_source for page in ordered if page.has_text)
        ),
        warnings=tuple(warnings),
    )


def _squash(value: str | None) -> str:
    """Comparison form for a verbatim claim: no whitespace, casefolded."""

    return _WHITESPACE.sub("", str(value or "")).casefold()


def ground_scheme(
    pages: Iterable[SourcePage], criteria: Iterable[Any]
) -> SchemeGrounding:
    """Check each transcribed scheme row against the scheme document's text.

    Only claims that are supposed to be verbatim are checked: the stored
    ``source_quote`` and a concrete ``expected_answer``.  A criterion with
    neither is not counted silently — it is simply not checkable verbatim, and
    the count of checked rows says so.  Whitespace and case are ignored, which
    is the whole of the normalisation: a different sign, coefficient or value
    still fails to match.
    """

    ordered = sorted(pages, key=lambda page: int(page.page_index))
    with_text = tuple(int(page.page_index) for page in ordered if page.has_text)
    without_text = tuple(int(page.page_index) for page in ordered if not page.has_text)
    partial = any(page.completeness == COMPLETENESS_TRUNCATED for page in ordered)
    corpus = _squash(" ".join(page.text or "" for page in ordered))
    ungrounded: list[UngroundedCriterion] = []
    checked = 0
    if not corpus:
        return SchemeGrounding(
            available=False,
            pages_with_text=with_text,
            pages_without_text=without_text,
        )
    for criterion in criteria:
        raw_quote = str(getattr(criterion, "source_quote", None) or "").strip()
        raw_answer = str(getattr(criterion, "expected_answer", None) or "").strip()
        claim = raw_quote or raw_answer
        squashed = _squash(claim)
        if not squashed or len(squashed) < 2:
            continue
        checked += 1
        if squashed in corpus:
            continue
        ungrounded.append(
            UngroundedCriterion(
                question_id=str(getattr(criterion, "question_id", "") or ""),
                code=str(getattr(criterion, "code", "") or ""),
                claim=claim,
            )
        )
    return SchemeGrounding(
        available=True,
        partial=partial,
        pages_with_text=with_text,
        pages_without_text=without_text,
        # A quote that was not found in a possibly truncated scheme proves
        # nothing about the transcription, so no claim is made from it.
        ungrounded=() if partial else tuple(ungrounded),
        checked=checked,
    )


__all__ = [
    "METHOD_TEXT_LAYER",
    "PIPELINE_VERSION",
    "STATUS_EXTRACTED",
    "STATUS_NO_QUESTIONS",
    "STATUS_NO_TEXT_LAYER",
    "ExtractedQuestion",
    "PaperExtraction",
    "SchemeGrounding",
    "SourcePage",
    "UngroundedCriterion",
    "extract",
    "ground_scheme",
]
