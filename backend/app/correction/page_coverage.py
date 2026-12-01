"""Page coverage: is every page of a script accounted for?

Marking reads page images.  If a page is missing from storage, or a page exists
that no question mapping mentions, the marks were decided on an incomplete
picture of the script.  This module answers that question before marking starts,
in plain Python, from the stored document, page and mapping rows.

It does not map pages to questions (that is a model-assisted step with its own
cost); it audits the mapping a job already has and reports what a person must
know.  Ordering is preserved: a question's pages are always offered in page order.

Every finding states its scope.  A gap in one question's mapping is about that
decision, and withholding it must not touch any other answer; a gap in the
submission's own pages is about the paper, and holds the result as a whole.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

CODE_UNPROCESSED_DOCUMENT = "UNPROCESSED_DOCUMENT"
CODE_MISSING_PAGE = "MISSING_PAGE"
CODE_UNMAPPED_PAGE = "UNMAPPED_PAGE"
CODE_PAGE_LIMIT = "PAGE_LIMIT"
CODE_PAGE_SEQUENCE = "PAGE_SEQUENCE"
CODE_DUPLICATE_PAGE = "DUPLICATE_PAGE"
CODE_IMAGE_BUDGET_REFUSAL = "IMAGE_BUDGET_REFUSAL"

#: Pages a request could not read at all.  An unreadable page is already a review
#: reason on its own; it is not a coverage gap.
_UNREADABLE = frozenset({"UNREADABLE", "EMPTY"})

#: Who a finding is about.  This is the difference between "this paper cannot be
#: trusted" and "this one decision cannot be trusted": a finding scoped to the
#: paper holds the whole result, while a finding scoped to questions withholds
#: only those decisions
#: and leaves every other accepted decision standing.  Broadcasting a paper-level
#: gap onto every row was what made one missing page map to forty manual checks.
SCOPE_PAPER = "PAPER"
SCOPE_QUESTION = "QUESTION"

#: ``correction_jobs.paper_hold`` value for a coverage gap that makes the whole
#: result unsafe to release.  The rows keep their own decisions and evidence; the
#: hold is a fact about the paper, recorded once, instead of a review flag stamped
#: on every question.
PAPER_HOLD_PAGE_COVERAGE = "PAGE_COVERAGE"
#: The page payload of a reading could not be sent at any legible size.  This is
#: the deployed hotfix's refusal, now recorded with its scope and its pages.  It
#: is a paper-level hold only when the refused payload was the whole document;
#: a question whose pages were refused is withheld on its own.
PAPER_HOLD_IMAGE_BUDGET = "IMAGE_BUDGET"
#: The question paper and the mark scheme do not describe the same examination
#: (different identity, different totals, or a document-wide structural
#: disagreement).  The rows keep their decisions; the paper cannot be released.
PAPER_HOLD_SCHEME_RECONCILIATION = "SCHEME_RECONCILIATION"


@dataclass(frozen=True, slots=True)
class PageCoverageFinding:
    code: str
    message: str
    blocking: bool
    #: Every finding worth an operator's attention, whether or not it stops the
    #: run.  A blocking finding is necessarily review-worthy.
    review: bool = True
    #: ``SCOPE_PAPER`` or ``SCOPE_QUESTION``.
    scope: str = SCOPE_PAPER
    #: The decisions a question-scoped finding is about.  Empty for a paper-scoped
    #: finding, which is about the submission rather than any one answer.
    question_ids: tuple[str, ...] = ()
    #: The pages the finding is about, when it is about particular pages.
    pages: tuple[int, ...] = ()
    #: Machine-readable facts for the review screen (sizes, limits, counts).
    detail: dict[str, Any] = field(default_factory=dict)


def ordered_pages(pages: Iterable[Any]) -> list[Any]:
    """Pages in reading order: by page index, then by id for stability."""

    return sorted(pages, key=lambda page: (int(page.page_index), str(page.id)))


def assess_coverage(
    *,
    documents: Iterable[Any],
    pages: Iterable[Any],
    mappings: Iterable[Any],
    question_ids: Iterable[str],
    page_cap: int,
    unprocessed_documents: Iterable[Any] = (),
) -> list[PageCoverageFinding]:
    """Return every coverage finding for one submission.

    ``documents`` are the processed documents whose pages were read.
    ``unprocessed_documents`` are the submission's other documents: a document
    that failed or never finished processing is not part of the marked script at
    all, so its answers are absent from every request.  That is a gap a person
    must see, not an empty answer.
    """

    page_rows = list(pages)
    mapping_rows = list(mappings)
    findings: list[PageCoverageFinding] = []

    for document in unprocessed_documents:
        status = str(getattr(document, "status", "") or "UNKNOWN")
        findings.append(
            PageCoverageFinding(
                CODE_UNPROCESSED_DOCUMENT,
                f"Document {getattr(document, 'original_filename', '?')!r} is {status} "
                "and was not read. Its pages may carry answers to marked questions, "
                "so no award can stand without a person.",
                blocking=True,
            )
        )

    by_document: dict[Any, list[Any]] = {}
    for page in page_rows:
        by_document.setdefault(page.document_id, []).append(page)

    for document in documents:
        stored = by_document.get(document.id, [])
        expected = int(getattr(document, "page_count", 0) or 0)
        if expected and len(stored) < expected:
            findings.append(
                PageCoverageFinding(
                    CODE_MISSING_PAGE,
                    f"Document {document.original_filename!r} reports {expected} page(s) "
                    f"but only {len(stored)} are stored. The script is incomplete, so no "
                    "award read from it can stand without a person.",
                    blocking=True,
                )
            )
        elif expected:
            indexes = sorted(int(page.page_index) for page in stored)
            if indexes != list(range(1, expected + 1)):
                findings.append(
                    PageCoverageFinding(
                        CODE_PAGE_SEQUENCE,
                        f"Document {document.original_filename!r} reports {expected} page(s) "
                        f"but its stored page numbers are {indexes}. The reading order is "
                        "not the one the document declares, so a person decides the run.",
                        blocking=False,
                    )
                )

    checksums = [
        str(getattr(page, "checksum", "") or "")
        for page in page_rows
        if str(getattr(page, "checksum", "") or "")
    ]
    duplicated = sorted({checksum for checksum in checksums if checksums.count(checksum) > 1})
    if duplicated:
        findings.append(
            PageCoverageFinding(
                CODE_DUPLICATE_PAGE,
                f"{len(duplicated)} page image(s) appear more than once in this submission. "
                "A duplicated page makes the reading order ambiguous, so the run is flagged "
                "for a person rather than marked as if the script were unique.",
                blocking=False,
            )
        )

    mapped_pages = {mapping.page_id for mapping in mapping_rows}
    readable = [page for page in page_rows if page.quality_status not in _UNREADABLE]
    if mapping_rows and readable:
        unmapped = ordered_pages(page for page in readable if page.id not in mapped_pages)
        if unmapped:
            mapped_questions = {mapping.question_id for mapping in mapping_rows}
            missing_questions = [
                str(question_id)
                for question_id in question_ids
                if str(question_id) not in mapped_questions
            ]
            indexes = ", ".join(str(page.page_index) for page in unmapped[:10])
            findings.append(
                PageCoverageFinding(
                    CODE_UNMAPPED_PAGE,
                    f"{len(unmapped)} readable page(s) are not mapped to any question "
                    f"(page(s) {indexes})."
                    + (
                        f" {len(missing_questions)} question(s) have no page mapping at "
                        "all, so their answer may continue onto one of these pages; "
                        "those decisions are withheld."
                        if missing_questions
                        else " Every question is mapped, so these pages carry no part of "
                        "a marked answer; the mapping is recorded as complete."
                    ),
                    blocking=False,
                    review=bool(missing_questions),
                    # A question with no mapping at all may have written its answer on
                    # an unmapped page.  That is a gap in those decisions only: every
                    # mapped question was read on pages the mapping names.
                    scope=SCOPE_QUESTION if missing_questions else SCOPE_PAPER,
                    question_ids=tuple(missing_questions),
                )
            )

    mapped_questions = {mapping.question_id for mapping in mapping_rows}
    readable_count = len(readable)
    if readable_count > page_cap:
        unmapped_questions = [
            str(question_id)
            for question_id in question_ids
            if str(question_id) not in mapped_questions
        ]
        if unmapped_questions:
            findings.append(
                PageCoverageFinding(
                    CODE_PAGE_LIMIT,
                    f"The script has {readable_count} readable pages and a request carries "
                    f"at most {page_cap}; {len(unmapped_questions)} question(s) have no page "
                    "mapping, so their award can only cover the pages actually read.",
                    blocking=False,
                    scope=SCOPE_QUESTION,
                    question_ids=tuple(unmapped_questions),
                )
            )

    for question_id, page_ids in pages_by_question(mapping_rows).items():
        if len(page_ids) > page_cap:
            findings.append(
                PageCoverageFinding(
                    CODE_PAGE_LIMIT,
                    f"Question {question_id!r} is mapped to {len(page_ids)} pages and a "
                    f"request carries at most {page_cap}; the award covers only the pages "
                    "read, so a person decides it.",
                    blocking=False,
                    scope=SCOPE_QUESTION,
                    question_ids=(str(question_id),),
                )
            )

    return findings


def image_budget_finding(
    *,
    question_ids: Iterable[str] = (),
    pages: Iterable[int] = (),
    budget_bytes: int,
    attempted_bytes: int | None = None,
    document_wide: bool = False,
) -> PageCoverageFinding:
    """Record an ``IMAGE_BUDGET`` refusal at the smallest scope it is true at.

    A refusal for one question's page set is that question's problem: the other
    answers were read from pages that could be sent.  A refusal that prevents
    the whole document from being sent is a paper-level hold.  Either way the
    pages, the limit and the smallest attempted size are recorded, so the review
    screen can name the pages instead of repeating one sentence forty times.
    """

    indexes = tuple(sorted({int(page) for page in pages}))
    listed = ", ".join(str(page) for page in indexes[:10]) or "unknown"
    size = (
        f"the smallest legible attempt was {attempted_bytes} bytes"
        if attempted_bytes is not None
        else "no legible encoding fitted"
    )
    questions = tuple(dict.fromkeys(str(item) for item in question_ids))
    detail = {
        "budget_bytes": int(budget_bytes),
        "attempted_bytes": attempted_bytes,
        "pages": list(indexes),
        "question_ids": list(questions),
        "document_wide": document_wide,
    }
    if document_wide:
        return PageCoverageFinding(
            CODE_IMAGE_BUDGET_REFUSAL,
            f"The page images of this submission could not be sent within the "
            f"{budget_bytes}-byte image budget ({size}; page(s) {listed}). No page can "
            "be read, so the whole document is held rather than marked from a "
            "truncated script.",
            blocking=True,
            scope=SCOPE_PAPER,
            pages=indexes,
            detail=detail,
        )
    return PageCoverageFinding(
        CODE_IMAGE_BUDGET_REFUSAL,
        f"The page images for {len(questions) or 'one'} question(s) could not be sent "
        f"within the {budget_bytes}-byte image budget ({size}; page(s) {listed}). "
        "Those decisions are withheld; every question read from sendable pages is "
        "unaffected.",
        blocking=False,
        review=True,
        scope=SCOPE_QUESTION,
        question_ids=questions,
        pages=indexes,
        detail=detail,
    )


def pages_by_question(mappings: Iterable[Any]) -> dict[str, set[Any]]:
    """``{question_id: {page_id, ...}}`` from stored mapping rows."""

    grouped: dict[str, set[Any]] = {}
    for mapping in mappings:
        grouped.setdefault(str(mapping.question_id), set()).add(mapping.page_id)
    return grouped
