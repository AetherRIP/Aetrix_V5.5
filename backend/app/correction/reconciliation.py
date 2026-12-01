"""Reconcile a question paper with its mark scheme before marking relies on it.

The two documents are extracted independently.  This module compares their
structures — not just their numbering — and reports what does not line up.  It
is deterministic: no provider is asked anything, so a reconciliation can be
re-run for free and its findings reproduced.

The important property is *scope*.  A question the scheme forgot is a fact about
that question; every other answer can still be marked.  Only a genuine
document-wide failure — an examination identity mismatch, unusable source pages
— holds the paper.  Broadcasting a local mismatch onto the whole paper is the
failure this module exists to prevent, so every finding carries its scope and
the readiness gate derives the smallest correct consequence.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

SCOPE_QUESTION = "QUESTION"
SCOPE_PAPER = "PAPER"
SCOPE_DOCUMENT = "DOCUMENT"

SEVERITY_BLOCKING = "BLOCKING"
SEVERITY_WARNING = "WARNING"
SEVERITY_INFO = "INFO"

CODE_MATCHED = "MATCHED"
CODE_MISSING_SCHEME_QUESTION = "MISSING_SCHEME_QUESTION"
CODE_EXTRA_SCHEME_QUESTION = "EXTRA_SCHEME_QUESTION"
CODE_QUESTION_NUMBER_MISMATCH = "QUESTION_NUMBER_MISMATCH"
CODE_SUBQUESTION_MISMATCH = "SUBQUESTION_MISMATCH"
CODE_QUESTION_TEXT_MISMATCH = "QUESTION_TEXT_MISMATCH"
CODE_GIVEN_VALUES_MISMATCH = "GIVEN_VALUES_MISMATCH"
CODE_MARK_TOTAL_MISMATCH = "MARK_TOTAL_MISMATCH"
CODE_CRITERION_CAPACITY_MISMATCH = "CRITERION_CAPACITY_MISMATCH"
CODE_CRITERION_TOTAL_BELOW_MAX = "CRITERION_TOTAL_BELOW_MAX"
CODE_MISSING_METHOD_MARK = "MISSING_METHOD_MARK"
CODE_DUPLICATE_CRITERION = "DUPLICATE_CRITERION"
CODE_AMBIGUOUS_ALIGNMENT = "AMBIGUOUS_ALIGNMENT"
CODE_SOURCE_UNREADABLE = "SOURCE_UNREADABLE"
CODE_DOCUMENT_IDENTITY_MISMATCH = "DOCUMENT_IDENTITY_MISMATCH"
CODE_SCHEME_TOTAL_MISMATCH = "SCHEME_TOTAL_MISMATCH"
#: Findings that can only come from comparing the *source documents* with each
#: other, rather than the blueprint's transcription.  They are raised by
#: ``paper_reconciliation`` and carried on the same report, so readiness and
#: scope are derived in exactly one place.
CODE_PAPER_TEXT_LAYER_UNAVAILABLE = "PAPER_TEXT_LAYER_UNAVAILABLE"
CODE_SCHEME_TEXT_LAYER_UNAVAILABLE = "SCHEME_TEXT_LAYER_UNAVAILABLE"
CODE_PAPER_NUMBERING_AMBIGUOUS = "PAPER_NUMBERING_AMBIGUOUS"
CODE_PAPER_QUESTION_ABSENT = "PAPER_QUESTION_ABSENT"
CODE_PAPER_EXTRA_QUESTION = "PAPER_EXTRA_QUESTION"
CODE_PAPER_MARK_DRIFT = "PAPER_MARK_DRIFT"
CODE_SCHEME_TRANSCRIPTION_UNGROUNDED = "SCHEME_TRANSCRIPTION_UNGROUNDED"
CODE_PAPER_EXTRACTION_INCOMPLETE = "PAPER_EXTRACTION_INCOMPLETE"
CODE_SCHEME_TEXT_LAYER_PARTIAL = "SCHEME_TEXT_LAYER_PARTIAL"

READINESS_READY = "READY"
READINESS_READY_WITH_WARNINGS = "READY_WITH_WARNINGS"
READINESS_QUESTION_REVIEW = "QUESTION_REVIEW_REQUIRED"
READINESS_PAPER_REVIEW = "PAPER_REVIEW_REQUIRED"
READINESS_UNAVAILABLE = "TECHNICALLY_UNAVAILABLE"

#: Marks a paper states for one question, and the text it was read from.
_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
        "has", "have", "not", "you", "your", "show", "work", "find", "calculate",
        "given", "hence", "using", "use", "answer", "marks", "mark", "question",
    }
)
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_WORD = re.compile(r"[A-Za-z]{2,}")


@dataclass(frozen=True, slots=True)
class PaperQuestion:
    """One extracted question from the question paper."""

    number: str
    marks: int | None = None
    text: str | None = None
    pages: tuple[int, ...] = ()
    subparts: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SchemeCriterion:
    code: str
    marks: int = 0
    description: str | None = None
    expected_answer: str | None = None


@dataclass(frozen=True, slots=True)
class SchemeQuestion:
    """One extracted question block from the mark scheme."""

    number: str
    criteria: tuple[SchemeCriterion, ...] = ()
    text: str | None = None
    total: int | None = None
    subparts: tuple[str, ...] = ()

    @property
    def criterion_total(self) -> int:
        return sum(int(criterion.marks or 0) for criterion in self.criteria)


@dataclass(frozen=True, slots=True)
class ReconciliationFinding:
    code: str
    message: str
    scope: str
    severity: str
    question_ids: tuple[str, ...] = ()
    pages: tuple[int, ...] = ()
    action: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def audit_id(self) -> str:
        digest = hashlib.sha1(
            f"{self.code}|{self.scope}|{','.join(self.question_ids)}|{self.message}".encode()
        ).hexdigest()
        return digest[:16]

    @property
    def blocking(self) -> bool:
        return self.severity == SEVERITY_BLOCKING


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    findings: tuple[ReconciliationFinding, ...]
    readiness: str
    matched: tuple[str, ...]
    paper_total: int | None
    scheme_total: int | None
    held_questions: tuple[str, ...]
    paper_hold: bool

    @property
    def blocking(self) -> tuple[ReconciliationFinding, ...]:
        return tuple(finding for finding in self.findings if finding.blocking)

    def record(self) -> dict[str, Any]:
        return {
            "readiness": self.readiness,
            "matched": list(self.matched),
            "paper_total": self.paper_total,
            "scheme_total": self.scheme_total,
            "held_questions": list(self.held_questions),
            "paper_hold": self.paper_hold,
            "findings": [
                {
                    "audit_id": finding.audit_id,
                    "code": finding.code,
                    "scope": finding.scope,
                    "severity": finding.severity,
                    "question_ids": list(finding.question_ids),
                    "pages": list(finding.pages),
                    "message": finding.message,
                    "action": finding.action,
                    "detail": finding.detail,
                }
                for finding in self.findings
            ],
        }


def _tokens(text: str | None) -> set[str]:
    if not text:
        return set()
    return {
        token.lower()
        for token in _WORD.findall(text)
        if token.lower() not in _STOPWORDS
    }


def _similarity(left: str | None, right: str | None) -> float:
    first, second = _tokens(left), _tokens(right)
    if not first or not second:
        return 0.0
    return len(first & second) / len(first | second)


def _numbers(text: str | None) -> set[str]:
    if not text:
        return set()
    return {match.group(0) for match in _NUMBER.finditer(text)}


def _normalise_number(number: str) -> str:
    return re.sub(r"\s+", "", (number or "").strip()).lower()


def _base(number: str) -> str:
    return re.split(r"[(\s]", _normalise_number(number))[0]


def _finding(
    code: str,
    message: str,
    *,
    scope: str,
    severity: str,
    question_ids: Iterable[str] = (),
    pages: Iterable[int] = (),
    action: str | None = None,
    detail: dict[str, Any] | None = None,
) -> ReconciliationFinding:
    return ReconciliationFinding(
        code=code,
        message=message,
        scope=scope,
        severity=severity,
        question_ids=tuple(dict.fromkeys(str(item) for item in question_ids)),
        pages=tuple(dict.fromkeys(int(page) for page in pages)),
        action=action,
        detail=dict(detail or {}),
    )


def _align(
    paper: list[PaperQuestion], scheme: list[SchemeQuestion]
) -> tuple[dict[str, str], list[PaperQuestion], list[SchemeQuestion], list[ReconciliationFinding]]:
    """Pair questions by number first, then by content.

    Numbering alone is not trusted: a scheme can be renumbered, and an aligned
    number with unrelated text is worse than no alignment.  A content pair is
    accepted only when its similarity is meaningful and no second candidate is
    nearly as good — an ambiguous pairing is reported instead of guessed.
    """

    findings: list[ReconciliationFinding] = []
    scheme_by_number = {_normalise_number(item.number): item for item in scheme}
    pairs: dict[str, str] = {}
    unmatched_paper: list[PaperQuestion] = []
    for question in paper:
        key = _normalise_number(question.number)
        candidate = scheme_by_number.get(key)
        if candidate is None:
            unmatched_paper.append(question)
            continue
        similarity = _similarity(question.text, candidate.text)
        if (
            question.text
            and candidate.text
            and similarity < 0.15
            and question.marks is not None
            and candidate.total is not None
            and question.marks != candidate.total
        ):
            # Same number, unrelated text, different marks: this is a numbering
            # coincidence, not an alignment.
            unmatched_paper.append(question)
            continue
        pairs[question.number] = candidate.number

    matched_scheme = set(pairs.values())
    remaining_scheme = [
        item for item in scheme if item.number not in matched_scheme
    ]

    for question in unmatched_paper:
        scores = sorted(
            (
                (_similarity(question.text, candidate.text), candidate)
                for candidate in remaining_scheme
            ),
            key=lambda item: item[0],
            reverse=True,
        )
        if not scores or scores[0][0] < 0.4:
            continue
        best_score, best = scores[0]
        competing = [score for score, _ in scores[1:] if best_score - score < 0.1]
        if competing:
            findings.append(
                _finding(
                    CODE_AMBIGUOUS_ALIGNMENT,
                    f"Question {question.number} resembles more than one scheme question "
                    "about equally; the correspondence cannot be established from content.",
                    scope=SCOPE_QUESTION,
                    severity=SEVERITY_BLOCKING,
                    question_ids=(question.number,),
                    action="Confirm which scheme question this paper question refers to.",
                )
            )
            continue
        pairs[question.number] = best.number
        matched_scheme.add(best.number)
        findings.append(
            _finding(
                CODE_QUESTION_NUMBER_MISMATCH,
                f"Question {question.number} aligns by content with scheme question "
                f"{best.number}; the numbering differs between the two documents.",
                scope=SCOPE_QUESTION,
                severity=SEVERITY_BLOCKING,
                question_ids=(question.number,),
                action="Confirm the numbering and re-extract if the documents disagree.",
                detail={"paper_number": question.number, "scheme_number": best.number},
            )
        )

    matched_paper_numbers = set(pairs)
    missing = [question for question in paper if question.number not in matched_paper_numbers]
    extra = [item for item in scheme if item.number not in matched_scheme]
    return pairs, missing, extra, findings


def reconcile(
    *,
    paper_questions: Iterable[PaperQuestion],
    scheme_questions: Iterable[SchemeQuestion],
    paper_identity: str | None = None,
    scheme_identity: str | None = None,
    unreadable_pages: Iterable[int] = (),
    extra_findings: Iterable[ReconciliationFinding] = (),
) -> ReconciliationReport:
    """Compare the two documents and derive the smallest correct consequence.

    ``extra_findings`` lets a source-level comparison (the question paper's own
    text layer, the scheme's transcription grounding) contribute findings while
    this function remains the single place that derives readiness, held
    questions and the paper hold from them.
    """

    paper = list(paper_questions)
    scheme = list(scheme_questions)
    findings: list[ReconciliationFinding] = list(extra_findings)
    pages = tuple(int(page) for page in unreadable_pages)

    if (
        paper_identity
        and scheme_identity
        and paper_identity.strip().casefold() != scheme_identity.strip().casefold()
    ):
            findings.append(
                _finding(
                    CODE_DOCUMENT_IDENTITY_MISMATCH,
                    "The question paper and the mark scheme identify different "
                    f"examinations ({paper_identity!r} against {scheme_identity!r}); no "
                    "mark can be trusted until the correct pair is supplied.",
                    scope=SCOPE_DOCUMENT,
                    severity=SEVERITY_BLOCKING,
                    pages=pages,
                    action="Upload the mark scheme that belongs to this question paper.",
                )
            )

    if pages:
        findings.append(
            _finding(
                CODE_SOURCE_UNREADABLE,
                f"{len(pages)} source page(s) could not be read reliably "
                f"(page(s) {', '.join(str(page) for page in pages)}); the structures "
                "extracted from them are incomplete.",
                scope=SCOPE_DOCUMENT,
                severity=SEVERITY_BLOCKING,
                pages=pages,
                action="Recover or re-upload the affected pages before relying on the scheme.",
            )
        )

    pairs, missing, extra, alignment = _align(paper, scheme)
    findings.extend(alignment)

    scheme_by_number = {_normalise_number(item.number): item for item in scheme}
    for question in missing:
        findings.append(
            _finding(
                CODE_MISSING_SCHEME_QUESTION,
                f"Question {question.number} has no corresponding mark-scheme block, so "
                "its criteria cannot be checked. Its own answer is withheld; other "
                "questions are unaffected.",
                scope=SCOPE_QUESTION,
                severity=SEVERITY_BLOCKING,
                question_ids=(question.number,),
                pages=question.pages,
                action="Add the missing scheme block or confirm the question is not marked.",
            )
        )
    for item in extra:
        findings.append(
            _finding(
                CODE_EXTRA_SCHEME_QUESTION,
                f"The scheme contains question {item.number}, which the question paper "
                "does not. It is not used for marking.",
                scope=SCOPE_PAPER,
                severity=SEVERITY_WARNING,
                action="Confirm the extra scheme block belongs to this examination.",
            )
        )

    # A total mismatch is only an independent fact when every question aligned
    # *and* agreed on its own marks.  A scheme block that is missing or extra, or
    # a question whose criteria do not add up to its printed marks, already has
    # its own question-scoped finding; letting the aggregate fire as well would
    # hold the whole paper for a local gap — exactly the broadcast this module
    # exists to prevent.
    paper_total: int | None = 0
    scheme_total: int | None = 0
    for question in paper:
        if question.marks is None:
            paper_total = None
        elif paper_total is not None:
            paper_total += question.marks
        scheme_number = pairs.get(question.number)
        scheme_question = (
            scheme_by_number.get(_normalise_number(scheme_number)) if scheme_number else None
        )
        if scheme_question is None:
            if question.marks is None:
                scheme_total = None
            continue
        if scheme_question.total is None:
            scheme_total = None
        elif scheme_total is not None:
            scheme_total += scheme_question.total
        findings.extend(_reconcile_one(question, scheme_question))

    # Computed after the per-question comparison, because a question that
    # disagrees about its own marks is a local fact and already has its own
    # finding.  Only a paper whose every question agreed is allowed to produce
    # the aggregate consequence.
    aligned = (
        not missing
        and not extra
        and not any(finding.code == CODE_AMBIGUOUS_ALIGNMENT for finding in findings)
        and not any(
            finding.blocking and finding.scope == SCOPE_QUESTION
            for finding in findings
        )
    )
    if (
        aligned
        and paper_total is not None
        and scheme_total is not None
        and paper_total != scheme_total
    ):
        findings.append(
            _finding(
                CODE_SCHEME_TOTAL_MISMATCH,
                f"The question paper totals {paper_total} marks and the mark scheme "
                f"totals {scheme_total}; the two documents do not describe the same paper.",
                scope=SCOPE_PAPER,
                severity=SEVERITY_BLOCKING,
                detail={"paper_total": paper_total, "scheme_total": scheme_total},
                action="Confirm the scheme's totals before releasing any result.",
            )
        )

    matched = tuple(question.number for question in paper if question.number in pairs)
    return _report(findings, matched, paper_total, scheme_total, pairs)


def _reconcile_one(
    question: PaperQuestion, scheme_question: SchemeQuestion
) -> list[ReconciliationFinding]:
    findings: list[ReconciliationFinding] = []
    paper_subparts = set(question.subparts)
    scheme_subparts = set(scheme_question.subparts)
    if paper_subparts and scheme_subparts and paper_subparts != scheme_subparts:
        findings.append(
            _finding(
                CODE_SUBQUESTION_MISMATCH,
                f"Question {question.number} has subquestions "
                f"{', '.join(sorted(paper_subparts))}, while its scheme block covers "
                f"{', '.join(sorted(scheme_subparts))}.",
                scope=SCOPE_QUESTION,
                severity=SEVERITY_BLOCKING,
                question_ids=(question.number,),
                pages=question.pages,
                action="Re-extract the subquestion structure for this question.",
            )
        )
    if question.text and scheme_question.text:
        similarity = _similarity(question.text, scheme_question.text)
        if similarity < 0.15:
            findings.append(
                _finding(
                    CODE_QUESTION_TEXT_MISMATCH,
                    f"The text aligned with question {question.number} does not resemble "
                    "the question paper's wording; the correspondence may be wrong.",
                    scope=SCOPE_QUESTION,
                    severity=SEVERITY_BLOCKING,
                    question_ids=(question.number,),
                    pages=question.pages,
                    action="Confirm the alignment for this question.",
                )
            )
        paper_numbers, scheme_numbers = _numbers(question.text), _numbers(
            scheme_question.text
        )
        if paper_numbers and scheme_numbers and not paper_numbers <= scheme_numbers:
            findings.append(
                _finding(
                    CODE_GIVEN_VALUES_MISMATCH,
                    f"The given values in question {question.number} "
                    f"({', '.join(sorted(paper_numbers))}) do not all appear in the "
                    "aligned scheme block; the scheme may describe a different version.",
                    scope=SCOPE_QUESTION,
                    severity=SEVERITY_WARNING,
                    question_ids=(question.number,),
                    pages=question.pages,
                    action="Confirm the values the scheme was written for.",
                )
            )

    if (
        question.marks is not None
        and scheme_question.total is not None
        and question.marks != scheme_question.total
    ):
            findings.append(
                _finding(
                    CODE_MARK_TOTAL_MISMATCH,
                    f"Question {question.number} is printed as {question.marks} mark(s) "
                    f"but the scheme block totals {scheme_question.total}; one of the two "
                    "documents is wrong about this question.",
                    scope=SCOPE_QUESTION,
                    severity=SEVERITY_BLOCKING,
                    question_ids=(question.number,),
                    pages=question.pages,
                    detail={
                        "paper_marks": question.marks,
                        "scheme_marks": scheme_question.total,
                    },
                    action="Confirm the maximum for this question before marking it.",
                )
            )

    capacity = scheme_question.criterion_total
    if question.marks is not None and scheme_question.criteria:
        if capacity > question.marks:
            findings.append(
                _finding(
                    CODE_CRITERION_CAPACITY_MISMATCH,
                    f"Question {question.number}'s criteria carry {capacity} mark(s), "
                    f"more than the question's {question.marks}; an award could exceed "
                    "the question maximum.",
                    scope=SCOPE_QUESTION,
                    severity=SEVERITY_BLOCKING,
                    question_ids=(question.number,),
                    pages=question.pages,
                    detail={"capacity": capacity, "max_marks": question.marks},
                    action="Correct the criterion marks for this question.",
                )
            )
        elif capacity < question.marks:
            findings.append(
                _finding(
                    CODE_CRITERION_TOTAL_BELOW_MAX,
                    f"Question {question.number}'s criteria carry {capacity} of its "
                    f"{question.marks} mark(s), so the scheme cannot award the full "
                    "maximum.",
                    scope=SCOPE_QUESTION,
                    severity=SEVERITY_WARNING,
                    question_ids=(question.number,),
                    pages=question.pages,
                    action="Complete the criteria or confirm the shortfall is intended.",
                )
            )
        if question.marks >= 2 and not any(
            criterion.code.strip().upper().startswith("M")
            for criterion in scheme_question.criteria
        ):
            findings.append(
                _finding(
                    CODE_MISSING_METHOD_MARK,
                    f"Question {question.number} is worth {question.marks} marks but its "
                    "scheme defines no method mark.",
                    scope=SCOPE_QUESTION,
                    severity=SEVERITY_WARNING,
                    question_ids=(question.number,),
                    pages=question.pages,
                    action="Confirm whether the question is method-marked.",
                )
            )

    seen: dict[str, int] = {}
    for criterion in scheme_question.criteria:
        code = criterion.code.strip().upper()
        seen[code] = seen.get(code, 0) + 1
    duplicates = sorted(code for code, count in seen.items() if count > 1)
    if duplicates:
        findings.append(
            _finding(
                CODE_DUPLICATE_CRITERION,
                f"Question {question.number}'s scheme repeats criterion code(s) "
                f"{', '.join(duplicates)} as separate points.",
                scope=SCOPE_QUESTION,
                severity=SEVERITY_WARNING,
                question_ids=(question.number,),
                detail={"duplicates": duplicates},
                action="Confirm the repeated points are intentional and distinguish them.",
            )
        )
    return findings


def without_suppressed(
    report: ReconciliationReport, suppressed: Iterable[tuple[str, str]]
) -> ReconciliationReport:
    """The same comparison with reviewer-rejected findings removed.

    A false positive or an accepted exception names exact source inputs, so the
    finding stays in history and merely stops holding questions for *those*
    inputs.  Matched questions and totals are unchanged, and readiness is
    re-derived by the one function that already knows how.
    """

    keys = {(str(code), str(subject or "")) for code, subject in suppressed}
    if not keys:
        return report
    kept = [
        finding
        for finding in report.findings
        if (
            finding.code,
            finding.question_ids[0] if finding.question_ids else "",
        )
        not in keys
    ]
    return _report(kept, report.matched, report.paper_total, report.scheme_total, {})


def _report(
    findings: list[ReconciliationFinding],
    matched: tuple[str, ...],
    paper_total: int | None,
    scheme_total: int | None,
    pairs: dict[str, str],
) -> ReconciliationReport:
    blocking = [finding for finding in findings if finding.blocking]
    paper_hold = any(
        finding.scope in (SCOPE_PAPER, SCOPE_DOCUMENT) for finding in blocking
    )
    held_questions: list[str] = []
    for finding in blocking:
        if finding.scope == SCOPE_QUESTION:
            held_questions.extend(finding.question_ids)
    if paper_hold:
        readiness = READINESS_PAPER_REVIEW
    elif held_questions:
        readiness = READINESS_QUESTION_REVIEW
    elif findings:
        readiness = READINESS_READY_WITH_WARNINGS
    else:
        readiness = READINESS_READY
    if not matched:
        # Nothing aligned at all: this is not a set of local gaps, it is a pair
        # of documents that do not describe the same paper.
        readiness = READINESS_UNAVAILABLE
    return ReconciliationReport(
        findings=tuple(findings),
        readiness=readiness,
        matched=matched,
        paper_total=paper_total,
        scheme_total=scheme_total,
        held_questions=tuple(dict.fromkeys(held_questions)),
        paper_hold=paper_hold,
    )


__all__ = [
    "CODE_AMBIGUOUS_ALIGNMENT",
    "CODE_CRITERION_CAPACITY_MISMATCH",
    "CODE_CRITERION_TOTAL_BELOW_MAX",
    "CODE_DOCUMENT_IDENTITY_MISMATCH",
    "CODE_DUPLICATE_CRITERION",
    "CODE_EXTRA_SCHEME_QUESTION",
    "CODE_GIVEN_VALUES_MISMATCH",
    "CODE_MARK_TOTAL_MISMATCH",
    "CODE_MISSING_METHOD_MARK",
    "CODE_MISSING_SCHEME_QUESTION",
    "CODE_PAPER_EXTRACTION_INCOMPLETE",
    "CODE_PAPER_EXTRA_QUESTION",
    "CODE_PAPER_MARK_DRIFT",
    "CODE_PAPER_NUMBERING_AMBIGUOUS",
    "CODE_PAPER_QUESTION_ABSENT",
    "CODE_PAPER_TEXT_LAYER_UNAVAILABLE",
    "CODE_QUESTION_TEXT_MISMATCH",
    "CODE_SCHEME_TEXT_LAYER_PARTIAL",
    "CODE_SCHEME_TEXT_LAYER_UNAVAILABLE",
    "CODE_SCHEME_TOTAL_MISMATCH",
    "CODE_SCHEME_TRANSCRIPTION_UNGROUNDED",
    "CODE_SOURCE_UNREADABLE",
    "READINESS_PAPER_REVIEW",
    "READINESS_QUESTION_REVIEW",
    "READINESS_READY",
    "READINESS_READY_WITH_WARNINGS",
    "READINESS_UNAVAILABLE",
    "PaperQuestion",
    "ReconciliationFinding",
    "ReconciliationReport",
    "SchemeCriterion",
    "SchemeQuestion",
    "reconcile",
    "without_suppressed",
]
