"""Reading marking criteria from the scheme document's own text layer.

An approved ``MarkingCriterion`` row is a *transcription* — a person's reading of
the scheme, which the engine then trusts.  This module reads the scheme's stored
page text independently and structures what it prints, so a transcription error
becomes a finding instead of an assumption: a mark point that was dropped, an
accuracy mark recorded as a method mark, a ``cao`` answer the row never stored,
a follow-through or unit rule that was never carried across.

Like ``paper_extraction`` this is deterministic and free: it calls no provider,
re-parses no PDF, and invents nothing.  The limits are stated rather than hidden:

* a page with no text layer (a scan) contributes no criteria, and the extraction
  reports ``NO_TEXT_LAYER`` instead of "the scheme has no mark points";
* a page at the ingestion storage limit may have been cut off, so a mark point
  that was not found there proves nothing and no absence claim is made;
* the parser recognises the printed mark-point grammar (``M1``, ``A1``, ``B1``,
  ``M1A1``, ``ft``, ``cao``).  A scheme laid out in a way it cannot read is
  reported as ``NO_CRITERIA``/ambiguous — never reconstructed into a rule.

Method, accuracy, independent and follow-through points are separate fields.
They are never collapsed into one generic "marks" value, and an expected answer
is recorded only when the text prints one the expression parser can actually
read.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from . import paper_extraction
from .paper_extraction import SourcePage

#: Bumped when the parsing rules change, so a stored extraction is known to have
#: come from a particular reader.
PIPELINE_VERSION = "scheme_text_layer/1"

METHOD_TEXT_LAYER = "PDF_TEXT_LAYER"

STATUS_EXTRACTED = "EXTRACTED"
STATUS_NO_TEXT_LAYER = "NO_TEXT_LAYER"
STATUS_NO_CRITERIA = "NO_CRITERIA"

KIND_METHOD = "METHOD"
KIND_ACCURACY = "ACCURACY"
KIND_INDEPENDENT = "INDEPENDENT"
KIND_FOLLOW_THROUGH = "FOLLOW_THROUGH"

#: Finding codes raised by comparing this extraction with the approved rows.
CODE_CRITERION_UNTRANSCRIBED = "SCHEME_CRITERION_UNTRANSCRIBED"
CODE_CRITERION_ABSENT = "SCHEME_CRITERION_ABSENT"
CODE_CRITERION_MARK_MISMATCH = "SCHEME_CRITERION_MARK_MISMATCH"
CODE_CRITERION_CLASS_MISMATCH = "SCHEME_CRITERION_CLASS_MISMATCH"
CODE_EXPECTED_ANSWER_MISSING = "SCHEME_EXPECTED_ANSWER_MISSING"
CODE_ALTERNATIVE_MISSING = "SCHEME_ALTERNATIVE_MISSING"
CODE_FOLLOW_THROUGH_MISSING = "SCHEME_FOLLOW_THROUGH_MISSING"
CODE_UNIT_REQUIREMENT_MISSING = "SCHEME_UNIT_REQUIREMENT_MISSING"
CODE_TOLERANCE_MISSING = "SCHEME_TOLERANCE_MISSING"
CODE_STRUCTURE_UNPARSED = "SCHEME_STRUCTURE_UNPARSED"
CODE_STRUCTURE_AMBIGUOUS = "SCHEME_STRUCTURE_AMBIGUOUS"
CODE_QUESTION_TOTAL_MISMATCH = "SCHEME_QUESTION_TOTAL_MISMATCH"
CODE_DEPENDENCY_MISSING = "SCHEME_DEPENDENCY_MISSING"
CODE_AWARD_CONDITION_MISSING = "SCHEME_AWARD_CONDITION_MISSING"
CODE_WITHHOLD_CONDITION_MISSING = "SCHEME_WITHHOLD_CONDITION_MISSING"

_WHITESPACE = re.compile(r"\s+")
#: ``1``, ``1.``, ``1)``, ``1 (a)``, ``Question 1``.  A line that carries an
#: equality in its opening characters is arithmetic, not a question header.
_QUESTION_HEADER = re.compile(
    r"^[ \t]{0,3}(?:Question[ \t]+)?(\d{1,2})(?:[.)]|\s|$)"
)
_SUBPART = re.compile(r"^[ \t]*\(([a-h])\)", re.IGNORECASE)
#: A printed mark point: a letter from the scheme alphabet, an optional count,
#: and an optional follow-through suffix.  ``M1A1`` yields two points because the
#: second letter is not preceded by a letter.
_MARK_POINT = re.compile(r"(?<![A-Za-z])((?:M|A|B)\d{1,2})(ft)?(?!\d)", re.IGNORECASE)
_CAO = re.compile(r"\bcao\b|correct\s+answer\s+only", re.IGNORECASE)
_ACCEPT = re.compile(
    r"\b(?:accept|or\s+equivalent|oe|equivalent)\b", re.IGNORECASE
)
_UNITS = re.compile(r"\bunits?\b", re.IGNORECASE)
_TOLERANCE = re.compile(r"±|\+\s*/\s*-|\btoleran(?:ce|t)\b", re.IGNORECASE)
_FOLLOW_THROUGH = re.compile(r"\bft\b|follow[- ]through", re.IGNORECASE)
_EQUALS_ANSWER = re.compile(r"([A-Za-z][A-Za-z0-9_]*\s*=\s*[^,;]{1,40})")
#: An assignment, which the expression parser does not read as mathematics but
#: a scheme answer routinely is (``x = 5``, ``x = 2, y = 3``).
_ASSIGNMENT = re.compile(r"^\s*([A-Za-z][A-Za-z0-9_]*)\s*=\s*(.+?)\s*$")
#: Trailing mark totals such as ``(2)`` or ``[2]``.
_TRAILING_TOTAL = re.compile(r"[\[(]\s*\d{1,2}\s*[\])]\s*$")
#: A question's printed total on its header line, or a standalone total row.
_TOTAL_MARKS = re.compile(r"\b(?:total\s+)?(\d{1,3})\s*marks?\b", re.IGNORECASE)
_STANDALONE_TOTAL = re.compile(r"^\s*total\s*[:=]?\s*(\d{1,3})\b", re.IGNORECASE)
#: A printed dependency: ``dependent on M1``, ``ft from A1``.
_DEPENDS_ON = re.compile(
    r"(?:dependent\s+on|dep(?:endent)?\.?\s+on|ft\s+from|follow[- ]through\s+from)\s+"
    r"((?:[MAB]\d{1,2})(?:\s*(?:,|and|/)\s*(?:[MAB]\d{1,2}))*)",
    re.IGNORECASE,
)
_DEPENDENCY_CODE = re.compile(r"[MAB]\d{1,2}", re.IGNORECASE)
#: Conditions printed beside a mark point, never inferred from its code.
_WITHHOLD = re.compile(
    r"\b(?:do not award|withhold|no marks? (?:for|if)|not awarded|\bpenalise)\b",
    re.IGNORECASE,
)
_AWARD = re.compile(r"\b(?:award|condone|only if|provided that)\b", re.IGNORECASE)

_MAX_ANSWER_CHARS = 60
_MAX_ALTERNATIVE_CHARS = 200

_KIND_BY_LETTER = {"M": KIND_METHOD, "A": KIND_ACCURACY, "B": KIND_INDEPENDENT}


def _clean(text: str) -> str:
    return _WHITESPACE.sub(" ", str(text or "")).strip()


def _canonical(code: str) -> str:
    return _WHITESPACE.sub("", str(code or "")).upper()


def _readable_expression(candidate: str) -> str | None:
    """The candidate, but only when the expression parser can read it.

    Imported lazily: ``aetrix.verification`` pulls in the engine package, and a
    module-level import would close that cycle while the engine is initialising.
    """

    text = _clean(candidate).strip(" .,;:")
    if not text or len(text) > _MAX_ANSWER_CHARS:
        return None
    try:
        from .aetrix.verification import parse_expression
    except Exception:  # pragma: no cover - the parser is part of this build
        return None
    try:
        if parse_expression(text) is not None:
            return text
        # A printed answer is usually an assignment (``x = 5``), which the
        # expression parser deliberately reads as no opinion.  Accept it only
        # when every side is itself readable mathematics, so prose never
        # becomes a stored answer.
        assignments = [part.strip() for part in text.split(",") if part.strip()]
        if not assignments:
            return None
        for part in assignments:
            match = _ASSIGNMENT.match(part)
            if match is None or parse_expression(match.group(2)) is None:
                return None
        return text
    except Exception:
        return None


def _expected_answer(line: str) -> str | None:
    """A printed answer on this line, only when it parses as mathematics."""

    for match in _EQUALS_ANSWER.finditer(line):
        candidate = _readable_expression(match.group(1))
        if candidate is not None:
            return candidate
    if _CAO.search(line):
        tail = line[_CAO.search(line).end() :] if _CAO.search(line) else ""
        candidate = _readable_expression(tail.strip(" :=-"))
        if candidate is not None:
            return candidate
    return None


def _alternative(line: str) -> str | None:
    match = _ACCEPT.search(line)
    if match is None:
        return None
    tail = _clean(line[match.end() :]).strip(" .,;:")
    if not tail:
        return None
    return tail[:_MAX_ALTERNATIVE_CHARS]


def _header(line: str) -> tuple[str, int] | None:
    """``(question number, end offset)`` when this line opens a question."""

    match = _QUESTION_HEADER.match(line)
    if match is None:
        return None
    if "=" in line[:12]:
        return None
    number = int(match.group(1))
    if number < 1 or number > paper_extraction.MAX_QUESTION_NUMBER:
        return None
    return str(number), match.end()


@dataclass(frozen=True, slots=True)
class SchemeCriterionElement:
    """One mark point as the scheme document itself prints it."""

    question: str
    part: str | None
    code: str
    base_code: str
    kind: str
    marks: int
    text: str
    source_quote: str
    page: int
    page_complete: bool
    follow_through: bool = False
    cao: bool = False
    expected_answer: str | None = None
    alternative: str | None = None
    unit_required: bool = False
    tolerance: str | None = None
    #: Codes this point is printed as depending on (``ft from A1``), in the
    #: scheme's own words.
    depends_on: tuple[str, ...] = ()
    award_condition: str | None = None
    withhold_condition: str | None = None
    #: True when the line could be read in more than one way (for example two
    #: codes printed without a separator), so the element is reported rather
    #: than turned into a marking rule.
    ambiguous: bool = False

    def record(self) -> dict[str, Any]:
        return {
            "question": self.question,
            "part": self.part,
            "code": self.code,
            "kind": self.kind,
            "marks": self.marks,
            "page": self.page,
            "page_complete": self.page_complete,
            "follow_through": self.follow_through,
            "cao": self.cao,
            "expected_answer": self.expected_answer,
            "alternative": self.alternative,
            "unit_required": self.unit_required,
            "tolerance": self.tolerance,
            "depends_on": list(self.depends_on),
            "award_condition": self.award_condition,
            "withhold_condition": self.withhold_condition,
            "ambiguous": self.ambiguous,
            "source_quote": self.source_quote,
        }


@dataclass(frozen=True, slots=True)
class SchemeExtraction:
    """What the mark scheme itself prints, and what could not be read."""

    document_id: str | None
    content_hash: str | None
    criteria: tuple[SchemeCriterionElement, ...]
    pages_with_text: tuple[int, ...]
    pages_without_text: tuple[int, ...]
    incomplete_pages: tuple[int, ...]
    #: ``{text source: pages}`` for the pages that contributed text, so a
    #: comparison can say whether it read digital text or a local OCR read.
    text_sources: dict[str, int] = field(default_factory=dict)
    #: Printed question totals, keyed by question number.  Absent when the
    #: scheme does not print one.
    totals: dict[str, int] = field(default_factory=dict)
    ambiguous: bool = False
    status: str = STATUS_NO_TEXT_LAYER
    warnings: tuple[str, ...] = ()
    method: str = METHOD_TEXT_LAYER
    pipeline_version: str = PIPELINE_VERSION

    @property
    def trusted(self) -> bool:
        """Whether a mark point that was not found may be called absent.

        Only a full text-layer read that produced mark points and did not touch
        a possibly truncated page supports that claim.
        """

        return (
            self.status == STATUS_EXTRACTED
            and bool(self.pages_with_text)
            and not self.ambiguous
            and not self.incomplete_pages
        )

    def total_for(self, question: str) -> int | None:
        """The total the scheme prints for a question, when it prints one."""

        return self.totals.get(str(question))

    def by_question(self) -> dict[str, tuple[SchemeCriterionElement, ...]]:
        grouped: dict[str, list[SchemeCriterionElement]] = defaultdict(list)
        for element in self.criteria:
            if element.question:
                grouped[element.question].append(element)
        return {key: tuple(value) for key, value in grouped.items()}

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
            "totals": dict(self.totals),
            "text_sources": dict(self.text_sources),
            "text_limit": paper_extraction.TEXT_EXCERPT_LIMIT,
            "warnings": list(self.warnings),
            "criteria": [element.record() for element in self.criteria],
        }


def _is_continuation(line: str) -> bool:
    """Whether this line continues the criterion above it.

    A wrapped description or a continuation row has no question header, no
    subpart marker and no mark point at its start.  A code *anywhere* in the
    line is not enough to disqualify it: ``dependent on M1`` is a continuation.
    """

    if _header(line) is not None:
        return False
    if _SUBPART.match(line) is not None:
        return False
    if _MARK_POINT.match(line) is not None:
        return False
    lowered = line.casefold()
    return not lowered.startswith(("question", "total", "section", "page"))


def _logical_lines(text: str) -> list[str]:
    """Join wrapped lines onto the criterion they belong to.

    Scheme tables wrap descriptions across two or three physical lines, and a
    continuation page starts mid-sentence.  Treating each physical line as a
    criterion would lose the conditions printed on the wrapped part; joining
    them keeps the source quote complete without inventing structure.
    """

    lines: list[str] = []
    for raw in text.splitlines():
        line = _clean(raw)
        if not line:
            continue
        if lines and _is_continuation(line):
            lines[-1] = _clean(f"{lines[-1]} {line}")
            continue
        lines.append(line)
    return lines


def _question_total(line: str) -> int | None:
    match = _TOTAL_MARKS.search(line)
    return int(match.group(1)) if match is not None else None


def _standalone_total(line: str) -> int | None:
    match = _STANDALONE_TOTAL.match(line)
    return int(match.group(1)) if match is not None else None


def _depends_on(line: str) -> tuple[str, ...]:
    match = _DEPENDS_ON.search(line)
    if match is None:
        return ()
    return tuple(
        dict.fromkeys(code.upper() for code in _DEPENDENCY_CODE.findall(match.group(1)))
    )


def extract(
    pages: Iterable[SourcePage],
    *,
    document_id: str | None = None,
    content_hash: str | None = None,
) -> SchemeExtraction:
    """Structure the mark points the scheme's stored text prints.

    Question attribution is conservative: a mark point printed before any
    question header is recorded as a warning and is *not* attributed to a
    question, because guessing would compare it against the wrong criteria.
    """

    ordered = sorted(pages, key=lambda page: int(page.page_index))
    with_text = tuple(int(page.page_index) for page in ordered if page.has_text)
    without_text = tuple(int(page.page_index) for page in ordered if not page.has_text)
    incomplete = tuple(
        int(page.page_index)
        for page in ordered
        if page.completeness == paper_extraction.COMPLETENESS_TRUNCATED
    )
    sources: Counter[str] = Counter(
        page.text_source for page in ordered if page.has_text
    )

    elements: list[SchemeCriterionElement] = []
    totals: dict[str, int] = {}
    warnings: list[str] = []
    ambiguous = False
    headers: Counter[str] = Counter()
    question: str | None = None
    part: str | None = None

    for page in ordered:
        if not page.has_text:
            continue
        complete = page.completeness == paper_extraction.COMPLETENESS_COMPLETE
        for line in _logical_lines(page.text or ""):
            remainder = line
            opened = _header(line)
            if opened is not None:
                number, offset = opened
                question = number
                part = None
                headers[question] += 1
                if headers[question] > 1:
                    ambiguous = True
                    warnings.append(
                        f"question {question} appears more than once on page "
                        f"{page.page_index}; its mark points cannot be attributed "
                        "by position"
                    )
                remainder = line[offset:].strip()
                printed_total = _question_total(line)
                if printed_total is not None:
                    totals.setdefault(question, printed_total)
                if not remainder:
                    continue
            subpart = _SUBPART.match(remainder)
            if subpart is not None:
                part = subpart.group(1).lower()
                remainder = remainder[subpart.end() :].strip()
            found = list(_MARK_POINT.finditer(remainder))
            if not found:
                total = _standalone_total(line)
                if total is not None and question is not None:
                    totals.setdefault(question, total)
                continue
            if question is None:
                ambiguous = True
                warnings.append(
                    f"mark point(s) printed before any question header on page "
                    f"{page.page_index}: {line[:80]!r}"
                )
                continue
            answer = _expected_answer(line)
            alternative = _alternative(line)
            tolerance = None
            tolerance_match = _TOLERANCE.search(line)
            if tolerance_match is not None:
                tolerance = _clean(line[tolerance_match.start() :])[
                    :_MAX_ALTERNATIVE_CHARS
                ]
            depends_on = _depends_on(line)
            withhold = _WITHHOLD.search(line)
            withhold_condition = line[:300] if withhold is not None else None
            award_condition = (
                line[:300]
                if withhold is None and _AWARD.search(line) is not None
                else None
            )
            for match in found:
                raw_code = match.group(1).upper()
                letter = raw_code[0]
                digits = raw_code[1:]
                marks = int(digits) if digits else 1
                follow = bool(match.group(2)) or bool(_FOLLOW_THROUGH.search(line))
                elements.append(
                    SchemeCriterionElement(
                        question=question,
                        part=part,
                        code=raw_code,
                        base_code=raw_code[0],
                        kind=(
                            KIND_FOLLOW_THROUGH
                            if follow
                            else _KIND_BY_LETTER.get(letter, KIND_INDEPENDENT)
                        ),
                        marks=marks,
                        text=line[:500],
                        source_quote=line[:500],
                        page=int(page.page_index),
                        page_complete=complete,
                        follow_through=follow,
                        cao=bool(_CAO.search(line)),
                        expected_answer=answer,
                        alternative=alternative,
                        unit_required=bool(_UNITS.search(line)),
                        tolerance=tolerance,
                        depends_on=depends_on,
                        award_condition=award_condition,
                        withhold_condition=withhold_condition,
                        # Two codes printed together (``M1A1``) are two points,
                        # not an ambiguity; only structure the parser cannot
                        # attribute is marked ambiguous.
                        ambiguous=False,
                    )
                )

    if not with_text:
        status = STATUS_NO_TEXT_LAYER
    elif not elements:
        status = STATUS_NO_CRITERIA
    else:
        status = STATUS_EXTRACTED

    return SchemeExtraction(
        document_id=document_id,
        content_hash=content_hash,
        criteria=tuple(elements),
        pages_with_text=with_text,
        pages_without_text=without_text,
        incomplete_pages=incomplete,
        text_sources=dict(sources),
        totals=totals,
        ambiguous=ambiguous,
        status=status,
        warnings=tuple(dict.fromkeys(warnings)),
        method="+".join(sorted(sources)) or METHOD_TEXT_LAYER,
    )


@dataclass(frozen=True, slots=True)
class SchemeDiscrepancy:
    """One disagreement between the scheme document and the approved rows."""

    code: str
    question_id: str
    criterion_code: str
    message: str
    detail: dict[str, Any] = field(default_factory=dict)
    #: True when the extraction is trusted enough to call the disagreement
    #: confirmed; a truncated or ambiguous read only supports "possible".
    confirmed: bool = False
    pages: tuple[int, ...] = ()


_CLASS_WORDS = {
    "method": ("method",),
    "accuracy": ("accuracy", "correct answer"),
}


def _describes(approved: Any, words: Sequence[str]) -> bool:
    haystack = " ".join(
        str(getattr(approved, name, None) or "")
        for name in ("description", "award_conditions", "withhold_conditions")
    ).casefold()
    return any(word in haystack for word in words)


def compare(
    extraction: SchemeExtraction, criteria: Iterable[Any]
) -> list[SchemeDiscrepancy]:
    """Compare the scheme's own mark points with the approved transcription."""

    if extraction.status != STATUS_EXTRACTED:
        return []

    extracted = extraction.by_question()
    approved: dict[str, list[Any]] = defaultdict(list)
    for criterion in criteria:
        approved[str(getattr(criterion, "question_id", "") or "")].append(criterion)

    found: list[SchemeDiscrepancy] = []
    for question in sorted(set(extracted) | set(approved)):
        elements = extracted.get(question, ())
        rows = approved.get(question, [])
        by_code: dict[str, list[SchemeCriterionElement]] = defaultdict(list)
        for element in elements:
            if element.ambiguous:
                continue
            by_code[element.code].append(element)
        rows_by_code: dict[str, list[Any]] = defaultdict(list)
        for row in rows:
            rows_by_code[_canonical(getattr(row, "code", ""))].append(row)

        for code in sorted(set(by_code) | set(rows_by_code)):
            printed = by_code.get(code, [])
            approved_rows = rows_by_code.get(code, [])
            pages = tuple(sorted({element.page for element in printed}))
            if len(printed) > len(approved_rows):
                found.append(
                    SchemeDiscrepancy(
                        code=CODE_CRITERION_UNTRANSCRIBED,
                        question_id=question,
                        criterion_code=code,
                        message=(
                            f"The scheme prints {len(printed)} {code} mark point(s) "
                            f"for question {question}, but its approved criteria "
                            f"record {len(approved_rows)}. "
                            + (
                                "Marks awarded against the approved rows cannot "
                                "account for the missing point."
                                if extraction.trusted
                                else "The scheme text may be incomplete, so this is "
                                "a possible transcription gap."
                            )
                        ),
                        detail={
                            "printed": len(printed),
                            "approved": len(approved_rows),
                            "printed_marks": sum(item.marks for item in printed),
                            "approved_marks": sum(
                                int(getattr(row, "marks", 0) or 0)
                                for row in approved_rows
                            ),
                            "source_quotes": [
                                item.source_quote for item in printed[:4]
                            ],
                        },
                        confirmed=extraction.trusted,
                        pages=pages,
                    )
                )
            elif len(approved_rows) > len(printed):
                # An approved row the scheme does not print is only "absent"
                # when the read is complete; a truncated page may hold it.
                found.append(
                    SchemeDiscrepancy(
                        code=CODE_CRITERION_ABSENT,
                        question_id=question,
                        criterion_code=code,
                        message=(
                            f"The approved criteria record {len(approved_rows)} "
                            f"{code} mark point(s) for question {question}, but the "
                            f"scheme document prints {len(printed)}. "
                            + (
                                "The extra row is not backed by the source."
                                if extraction.trusted
                                else "A page may have been cut off, so no absence "
                                "is claimed."
                            )
                        ),
                        detail={
                            "printed": len(printed),
                            "approved": len(approved_rows),
                            "approved_descriptions": [
                                str(getattr(row, "description", "") or "")[:160]
                                for row in approved_rows
                            ],
                        },
                        confirmed=extraction.trusted,
                        pages=pages,
                    )
                )

            if not printed or not approved_rows:
                continue
            if len(printed) != len(approved_rows):
                # The count disagreement is already reported; pairing unequal
                # lists to compare marks would invent an ordinal alignment.
                continue

            printed_marks = sorted(item.marks for item in printed)
            approved_marks = sorted(
                int(getattr(row, "marks", 0) or 0) for row in approved_rows
            )
            if printed_marks != approved_marks:
                found.append(
                    SchemeDiscrepancy(
                        code=CODE_CRITERION_MARK_MISMATCH,
                        question_id=question,
                        criterion_code=code,
                        message=(
                            f"{code} carries {printed_marks} mark(s) in the scheme "
                            f"document but {approved_marks} in its approved rows "
                            f"for question {question}."
                        ),
                        detail={
                            "printed_marks": printed_marks,
                            "approved_marks": approved_marks,
                            "source_quotes": [
                                item.source_quote for item in printed[:4]
                            ],
                        },
                        confirmed=extraction.trusted,
                        pages=pages,
                    )
                )

            for element, row in zip(printed, approved_rows, strict=False):
                if element.cao and element.expected_answer is not None:
                    approved_answer = str(getattr(row, "expected_answer", None) or "")
                    if not approved_answer.strip():
                        found.append(
                            SchemeDiscrepancy(
                                code=CODE_EXPECTED_ANSWER_MISSING,
                                question_id=question,
                                criterion_code=code,
                                message=(
                                    f"The scheme prints {element.expected_answer!r} "
                                    f"as the correct-answer-only value for {code} "
                                    f"(question {question}), but the approved row "
                                    "stores no expected answer."
                                ),
                                detail={
                                    "printed_answer": element.expected_answer,
                                    "source_quote": element.source_quote,
                                },
                                confirmed=True,
                                pages=(element.page,),
                            )
                        )
                if element.alternative and not list(
                    getattr(row, "alternatives", None) or []
                ):
                    found.append(
                        SchemeDiscrepancy(
                            code=CODE_ALTERNATIVE_MISSING,
                            question_id=question,
                            criterion_code=code,
                            message=(
                                f"The scheme documents an accepted alternative for "
                                f"{code} (question {question}), but the approved row "
                                "stores none."
                            ),
                            detail={
                                "printed_alternative": element.alternative,
                                "source_quote": element.source_quote,
                            },
                            confirmed=False,
                            pages=(element.page,),
                        )
                    )
                if element.follow_through and not _describes(
                    row, ("follow", "ft", "carried", "consequential")
                ):
                    found.append(
                        SchemeDiscrepancy(
                            code=CODE_FOLLOW_THROUGH_MISSING,
                            question_id=question,
                            criterion_code=code,
                            message=(
                                f"The scheme marks {code} as follow-through "
                                f"(question {question}), but the approved row states "
                                "no follow-through rule."
                            ),
                            detail={"source_quote": element.source_quote},
                            confirmed=False,
                            pages=(element.page,),
                        )
                    )
                if element.unit_required and not _describes(row, ("unit",)):
                    found.append(
                        SchemeDiscrepancy(
                            code=CODE_UNIT_REQUIREMENT_MISSING,
                            question_id=question,
                            criterion_code=code,
                            message=(
                                f"The scheme states a unit requirement for {code} "
                                f"(question {question}), but the approved row records "
                                "none."
                            ),
                            detail={"source_quote": element.source_quote},
                            confirmed=False,
                            pages=(element.page,),
                        )
                    )
                if element.tolerance and not _describes(
                    row, ("toleran", "±", "+/-", "accept")
                ):
                    found.append(
                        SchemeDiscrepancy(
                            code=CODE_TOLERANCE_MISSING,
                            question_id=question,
                            criterion_code=code,
                            message=(
                                f"The scheme states a tolerance for {code} "
                                f"(question {question}), but the approved row records "
                                "none."
                            ),
                            detail={
                                "printed_tolerance": element.tolerance,
                                "source_quote": element.source_quote,
                            },
                            confirmed=False,
                            pages=(element.page,),
                        )
                    )
                if element.depends_on:
                    approved_dependencies = {
                        _canonical(code)
                        for code in (getattr(row, "dependencies", None) or [])
                    }
                    missing = [
                        code
                        for code in element.depends_on
                        if _canonical(code) not in approved_dependencies
                    ]
                    if missing:
                        found.append(
                            SchemeDiscrepancy(
                                code=CODE_DEPENDENCY_MISSING,
                                question_id=question,
                                criterion_code=code,
                                message=(
                                    f"The scheme prints {code} as depending on "
                                    f"{', '.join(missing)} (question {question}), but "
                                    "the approved row records no such dependency."
                                ),
                                detail={
                                    "printed_depends_on": list(element.depends_on),
                                    "source_quote": element.source_quote,
                                },
                                confirmed=False,
                                pages=(element.page,),
                            )
                        )
                if element.withhold_condition and not str(
                    getattr(row, "withhold_conditions", None) or ""
                ).strip():
                    found.append(
                        SchemeDiscrepancy(
                            code=CODE_WITHHOLD_CONDITION_MISSING,
                            question_id=question,
                            criterion_code=code,
                            message=(
                                f"The scheme prints a withhold condition beside {code} "
                                f"(question {question}), but the approved row records "
                                "none."
                            ),
                            detail={
                                "printed_condition": element.withhold_condition,
                                "source_quote": element.source_quote,
                            },
                            confirmed=False,
                            pages=(element.page,),
                        )
                    )
                if element.award_condition and not str(
                    getattr(row, "award_conditions", None) or ""
                ).strip():
                    found.append(
                        SchemeDiscrepancy(
                            code=CODE_AWARD_CONDITION_MISSING,
                            question_id=question,
                            criterion_code=code,
                            message=(
                                f"The scheme prints an award condition beside {code} "
                                f"(question {question}), but the approved row records "
                                "none."
                            ),
                            detail={
                                "printed_condition": element.award_condition,
                                "source_quote": element.source_quote,
                            },
                            confirmed=False,
                            pages=(element.page,),
                        )
                    )

        printed_total = extraction.total_for(question)
        approved_total = sum(int(getattr(row, "marks", 0) or 0) for row in rows)
        if printed_total is not None and printed_total != approved_total:
            found.append(
                SchemeDiscrepancy(
                    code=CODE_QUESTION_TOTAL_MISMATCH,
                    question_id=question,
                    criterion_code="",
                    message=(
                        f"The scheme prints {printed_total} mark(s) in total for "
                        f"question {question}, but its approved criteria add up to "
                        f"{approved_total}."
                    ),
                    detail={
                        "printed_total": printed_total,
                        "approved_total": approved_total,
                        "approved_criteria": len(rows),
                    },
                    confirmed=extraction.trusted,
                    pages=tuple(sorted({element.page for element in elements})),
                )
            )

        for row in rows:
            code = _canonical(getattr(row, "code", ""))
            if code in by_code:
                # Grounded in the printed point: the approved row carries this
                # code, and its own words describe the opposite class.
                return_class = code[:1]
                description = str(getattr(row, "description", "") or "").casefold()
                contradiction = (
                    return_class == "A"
                    and "method" in description
                    and "accuracy" not in description
                ) or (
                    return_class == "M"
                    and ("accuracy" in description or "correct answer" in description)
                    and "method" not in description
                )
                if contradiction:
                    found.append(
                        SchemeDiscrepancy(
                            code=CODE_CRITERION_CLASS_MISMATCH,
                            question_id=question,
                            criterion_code=code,
                            message=(
                                f"The approved {code} row for question {question} "
                                "describes the opposite mark class from the code it "
                                "carries."
                            ),
                            detail={"description": description[:200]},
                            confirmed=False,
                        )
                    )
    return found


def structure_findings(extraction: SchemeExtraction) -> list[SchemeDiscrepancy]:
    """Findings about what the extraction could not read, not about content."""

    findings: list[SchemeDiscrepancy] = []
    if (
        extraction.status == STATUS_NO_CRITERIA
        and extraction.pages_with_text
        and not extraction.ambiguous
    ):
        findings.append(
            SchemeDiscrepancy(
                code=CODE_STRUCTURE_UNPARSED,
                question_id="",
                criterion_code="",
                message=(
                    "The mark scheme's text layer contains no recognisable printed "
                    "mark point (M/A/B codes), so independent criterion extraction "
                    "was not possible. This is an unverified check, not a match."
                ),
                detail={"pages_with_text": list(extraction.pages_with_text)},
                confirmed=False,
                pages=extraction.pages_with_text,
            )
        )
    if extraction.ambiguous:
        findings.append(
            SchemeDiscrepancy(
                code=CODE_STRUCTURE_AMBIGUOUS,
                question_id="",
                criterion_code="",
                message=(
                    "Part of the mark scheme's structure could not be attributed to "
                    "a question unambiguously; no content finding is claimed for it."
                ),
                detail={"warnings": list(extraction.warnings)},
                confirmed=False,
                pages=extraction.pages_with_text,
            )
        )
    return findings


__all__ = [
    "CODE_ALTERNATIVE_MISSING",
    "CODE_AWARD_CONDITION_MISSING",
    "CODE_CRITERION_ABSENT",
    "CODE_CRITERION_CLASS_MISMATCH",
    "CODE_CRITERION_MARK_MISMATCH",
    "CODE_CRITERION_UNTRANSCRIBED",
    "CODE_DEPENDENCY_MISSING",
    "CODE_EXPECTED_ANSWER_MISSING",
    "CODE_FOLLOW_THROUGH_MISSING",
    "CODE_QUESTION_TOTAL_MISMATCH",
    "CODE_STRUCTURE_AMBIGUOUS",
    "CODE_STRUCTURE_UNPARSED",
    "CODE_TOLERANCE_MISSING",
    "CODE_UNIT_REQUIREMENT_MISSING",
    "CODE_WITHHOLD_CONDITION_MISSING",
    "KIND_ACCURACY",
    "KIND_FOLLOW_THROUGH",
    "KIND_INDEPENDENT",
    "KIND_METHOD",
    "PIPELINE_VERSION",
    "STATUS_EXTRACTED",
    "STATUS_NO_CRITERIA",
    "STATUS_NO_TEXT_LAYER",
    "SchemeCriterionElement",
    "SchemeDiscrepancy",
    "SchemeExtraction",
    "compare",
    "extract",
    "structure_findings",
]
