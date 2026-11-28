"""Verification of a question mark.

Two independent questions are answered here:

* **integrity** — is the award internally possible?  Marks within the maximum,
  component total equal to the award, confidence above the configured floor.
* **mathematical** — where the script and the scheme both state an expression,
  is the student's answer actually equivalent?  SymPy decides, and a result it
  cannot prove is ``UNKNOWN``, which forces review rather than a silent zero.

Verification never changes an award.  It classifies it, and any uncertainty is
reported so the job can stop at ``REVIEW_REQUIRED``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import sympy

from .schema import QuestionMark

_SAFE_EXPRESSION = re.compile(r"^[0-9a-zA-Z_+\-*/^().,\s]*$")
_NAMED = {
    "sqrt": sympy.sqrt,
    "pi": sympy.pi,
    "sin": sympy.sin,
    "cos": sympy.cos,
    "tan": sympy.tan,
    "log": sympy.log,
    "ln": sympy.log,
    "exp": sympy.exp,
    "E": sympy.E,
}


@dataclass(slots=True)
class VerificationRecord:
    kind: str
    status: str
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class VerificationOutcome:
    review_required: bool
    reasons: list[str]
    records: list[VerificationRecord]


#: Notation a teacher or a model writes, but SymPy cannot read as typed.
_SYMBOLS = str.maketrans(
    {
        "\u00d7": "*",  # multiplication sign
        "\u00b7": "*",  # middle dot
        "\u00f7": "/",  # division sign
        "\u2212": "-",  # minus sign
        "\u2013": "-",  # en dash
    }
)
#: Implicit multiplication after a number or a bracket: ``2x``, ``3(x+1)``,
#: ``(x-3)(x+3)``.  A letter followed by ``(`` is left alone here so ``sin(x)``
#: and friends keep their names; the single-letter product is handled below.
_IMPLICIT = re.compile(r"(?<=[0-9)])\s*(?=[A-Za-z(])")
#: A **single** variable immediately before a bracket is a product, not a
#: function call: ``2x(x-5)`` is ``2*x*(x-5)``.  SymPy read ``x(x-5)`` as an
#: application of an undefined function ``x``, so a correct answer written that
#: way was simplified to something unequal to the scheme's answer and reported
#: as *different* — a false contradiction produced by the checker itself.  A
#: letter inside a longer name (``sin``, ``sqrt``, ``xy``) is never touched.
_VARIABLE_BRACKET = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z])(\s*)\(")


def _normalise(expression: str) -> str:
    text = expression.strip().rstrip(".").strip().translate(_SYMBOLS)
    text = text.replace("^", "**")
    text = _IMPLICIT.sub("*", text)
    return _VARIABLE_BRACKET.sub(r"\1*\2(", text)


def _candidates(expression: str) -> list[str]:
    """Every form of the answer worth trying as an expression.

    A script states its result as an equation (``x = 4``, ``gradient = 3``) far
    more often than as a bare value, and SymPy has no opinion about ``=``.  The
    value side is a candidate in its own right; if it matches the expected
    answer the award is proven, and if it does not the check stays honest.
    """

    normalised = _normalise(expression)
    candidates = [normalised]
    parts = normalised.split("=")
    if len(parts) == 2:
        candidates.extend(part.strip() for part in parts if part.strip())
    return candidates


def _parse(expression: str) -> sympy.Expr | None:
    text = _normalise(expression)
    if not text or len(text) > 200 or not _SAFE_EXPRESSION.match(text):
        return None
    try:
        return sympy.parse_expr(
            text,
            local_dict=dict(_NAMED),
            evaluate=True,
        )
    except Exception:
        return None


def parse_expression(expression: str) -> sympy.Expr | None:
    """The public form of the parser, for checks that need to read an expression.

    ``None`` means this build cannot read the text as mathematics; callers must
    treat that as "no opinion", never as a wrong answer.
    """

    return _parse(expression)


def _parse_candidates(expression: str, *, fold_case: bool) -> list[sympy.Expr]:
    """Every form of the expression that SymPy can read, optionally case-folded."""

    items = _candidates(expression)
    if fold_case:
        items = [item.lower() for item in items]
    return [parsed for parsed in (_parse(item) for item in items) if parsed is not None]


def _decide(left: sympy.Expr, right: sympy.Expr) -> bool | None:
    try:
        difference = sympy.simplify(left - right)
        if difference == 0:
            return True
        if difference.is_number:
            return bool(abs(complex(difference)) < 1e-9)
        return False
    except Exception:
        return None


def equivalent(left: str, right: str) -> bool | None:
    """True / False when SymPy can decide, ``None`` when it cannot.

    Both sides are tried in every form they might be written in, and a single
    proven pair is enough: a correct answer must not be sent to review merely
    because it was stated as ``x = 4`` rather than ``4``.  ``None`` is not a
    failure of the student: it is the honest answer to "these expressions are
    not decidable by this check", and the caller must review it.
    """

    different = False
    for candidate in _parse_candidates(left, fold_case=False):
        for expected in _parse_candidates(right, fold_case=False):
            verdict = _decide(candidate, expected)
            if verdict is True:
                return True
            if verdict is False:
                different = True
    # A script writes a variable in capitals where the scheme writes it in lower
    # case ("24X-9" against "24x-9"), and exam marking reads the letter as the
    # same letter either way.  The case-folded pass may therefore *prove*
    # equivalence, but it never proves a difference: the strict pass above keeps
    # its verdict, so this can only remove a false alarm, never create one.
    for candidate in _parse_candidates(left, fold_case=True):
        for expected in _parse_candidates(right, fold_case=True):
            if _decide(candidate, expected) is True:
                return True
    return False if different else None


#: A printed scheme loses superscripts when its answer is transcribed as plain
#: text: ``12x^3 - 60x^2 + 75x`` becomes ``12x3 - 60x2 + 75x``.  Read literally,
#: that text multiplies by a symbol called ``x3`` and a correct answer looks
#: different.  The pattern is a single variable followed directly by digits; a
#: letter inside a longer run is part of a name, not a base, so ``sin2x``,
#: ``sqrt2`` and ``xy2`` are left exactly as written.
_LOST_SUPERSCRIPT = re.compile(r"(?<![A-Za-z])([A-Za-z])(\d+)")


def restore_printed_superscripts(expression: str) -> str:
    """Read ``12x3`` as ``12x^3``: what a printed scheme's plain text meant.

    Only the scheme side is ever read this way.  A marking reply writes its own
    expressions with ``^`` (the prompt asks for it), so a flattened exponent in
    a reply is not an artefact of transcription and is left alone.

    The reading cannot be exact, and the residue is one case: ``x2`` written as
    a product is indistinguishable in plain text from ``x^2`` whose superscript
    was lost, and is read as the power.  A power on a bracket (``2(x + 1)3``) is
    not read at all, since no letter precedes the digit.  Reading the artefact
    can therefore recover an equivalence that was not there, but it can never
    manufacture a difference, which is why the comparison keeps the strict
    verdict unless the restored reading proves equality.
    """

    return _LOST_SUPERSCRIPT.sub(r"\1^\2", expression)


def equivalent_to_scheme(
    student_expression: str, expected_expression: str
) -> bool | None:
    """Compare a script's answer with a printed scheme answer.

    The strict comparison always runs first and keeps its verdict when it can
    prove a difference.  A second reading of the scheme side — the one where a
    lost superscript is restored — may prove *equivalence*; it never creates a
    mismatch, because a difference from the restored reading is not evidence
    about the printed answer.  ``None`` therefore still means "this check cannot
    decide", exactly as ``equivalent`` does.
    """

    strict = equivalent(student_expression, expected_expression)
    if strict is True:
        return True
    restored = restore_printed_superscripts(expected_expression)
    if restored == expected_expression:
        return strict
    if equivalent(student_expression, restored) is True:
        return True
    return strict


def verify_question(
    mark: QuestionMark,
    *,
    max_marks: int,
    min_confidence: float,
    page_quality: list[str] | None = None,
) -> VerificationOutcome:
    reasons: list[str] = list(mark.review_reasons)
    records: list[VerificationRecord] = []

    integrity_detail: dict[str, Any] = {
        "awarded_marks": mark.awarded_marks,
        "max_marks": max_marks,
        "confidence": mark.confidence,
        "component_total": mark.component_total,
    }
    # The mathematical verdict is decided first, because it also decides whether
    # the award contradicts the model's own answer check.
    math_status: str | None = None
    if mark.answer_check is not None:
        decision = equivalent(
            mark.answer_check.student_expression, mark.answer_check.expected_expression
        )
        math_status = (
            "EQUIVALENT" if decision is True else "DIFFERENT" if decision is False else "UNKNOWN"
        )
    integrity_ok = True
    if mark.awarded_marks > max_marks:
        integrity_ok = False
        reasons.append(f"Award {mark.awarded_marks} exceeds the question maximum {max_marks}.")
    if mark.component_total is not None and mark.component_total != mark.awarded_marks:
        integrity_ok = False
        reasons.append(
            "The component marks awarded "
            f"({mark.component_total}) do not equal the stated award ({mark.awarded_marks})."
        )
    if mark.confidence < min_confidence:
        integrity_ok = False
        reasons.append(
            f"Model confidence {mark.confidence:.2f} is below the review floor "
            f"{min_confidence:.2f}."
        )
    if mark.awarded_marks == 0 and mark.confidence < 0.85:
        # A zero must be a positive finding, not the absence of one.
        integrity_ok = False
        reasons.append("A zero award without high confidence requires a human decision.")
    quality = page_quality or []
    if "UNREADABLE" in quality:
        integrity_ok = False
        reasons.append("At least one page of the script is unreadable.")
    if "EMPTY" in quality:
        integrity_ok = False
        reasons.append("At least one page of the script appears blank.")
    if quality.count("LOW_QUALITY") >= 2:
        integrity_ok = False
        reasons.append("Two or more pages are of low quality, so the reading is unreliable.")
    if math_status == "EQUIVALENT" and mark.awarded_marks == 0 and max_marks > 0:
        # The model's own answer check proves the final answer is the expected
        # one, and the same reply awards nothing.  That is a contradiction
        # inside a single response, and it is the shape of a false deduction on a
        # correct answer: a person must see it.
        integrity_ok = False
        reasons.append(
            "The final answer is mathematically equivalent to the expected answer, "
            "but no marks were awarded, so the reply contradicts its own answer check."
        )

    records.append(
        VerificationRecord(
            kind="INTEGRITY",
            status="PASS" if integrity_ok else "REVIEW_REQUIRED",
            detail=integrity_detail,
        )
    )

    if mark.answer_check is not None and math_status is not None:
        if math_status == "DIFFERENT":
            # A different final answer is worth a person's attention even when
            # the method marks are plausible: it is a real discrepancy.
            reasons.append(
                "The final answer is not mathematically equivalent to the expected answer."
            )
        elif math_status == "UNKNOWN":
            reasons.append("The final answer could not be verified mathematically.")
        records.append(
            VerificationRecord(
                kind="MATHEMATICAL",
                status=math_status,
                detail={
                    "student_expression": mark.answer_check.student_expression,
                    "expected_expression": mark.answer_check.expected_expression,
                },
            )
        )

    # De-duplicate while preserving order so the screen does not repeat itself.
    unique_reasons = list(dict.fromkeys(reason for reason in reasons if reason.strip()))
    return VerificationOutcome(
        review_required=bool(unique_reasons),
        reasons=unique_reasons,
        records=records,
    )
