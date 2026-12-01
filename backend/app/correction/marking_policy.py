"""Explicit marking rules for accuracy, units, rounding and follow-through.

A mark scheme states requirements in prose — "to 3 s.f.", "in cm", "exact
value", "cao", "allow 1.5 to 1.6".  Those requirements change whether an answer
earns its accuracy mark, so they are read into an explicit policy and applied
deterministically.  Nothing is invented: a rule that is not stated is not
applied, and a requirement this build cannot read is reported rather than
silently satisfied.

Follow-through is handled separately and conservatively.  A student who carries
an earlier wrong value consistently may still earn a later mark; a student whose
later answer happens to match the printed one is not thereby shown to have
followed through.  The helper only decides whether the written answer is the one
the student's own value produces.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .aetrix.verification import equivalent, parse_expression

CODE_UNIT_MISSING = "UNIT_MISSING"
CODE_UNIT_MISMATCH = "UNIT_MISMATCH"
CODE_SIG_FIG_MISMATCH = "SIG_FIG_MISMATCH"
CODE_DECIMAL_PLACE_MISMATCH = "DECIMAL_PLACE_MISMATCH"
CODE_NOT_EXACT_FORM = "NOT_EXACT_FORM"
CODE_OUTSIDE_TOLERANCE = "OUTSIDE_TOLERANCE"
CODE_ANSWER_UNREADABLE = "ANSWER_UNREADABLE"
CODE_DOMAIN_MISSING = "DOMAIN_MISSING"

SEVERITY_DEFINITE = "DEFINITE_MISMATCH"
SEVERITY_POSSIBLE = "POSSIBLE_MISMATCH"
SEVERITY_VERIFIED = "VERIFIED"

FOLLOW_THROUGH_PERMITTED = "PERMITTED"
FOLLOW_THROUGH_NOT_PERMITTED = "NOT_PERMITTED"
FOLLOW_THROUGH_NOT_APPLICABLE = "NOT_APPLICABLE"
FOLLOW_THROUGH_UNKNOWN = "UNKNOWN"

#: Units a scheme writes, mapped to one canonical spelling.  Both directions of
#: a conversion are not inferred: ``cm`` is not accepted for ``m``.
_UNIT_ALIASES = {
    "cm": "cm",
    "centimetre": "cm",
    "centimetres": "cm",
    "centimeter": "cm",
    "centimeters": "cm",
    "mm": "mm",
    "millimetre": "mm",
    "millimetres": "mm",
    "millimeter": "mm",
    "milliliters": "ml",
    "m": "m",
    "metre": "m",
    "metres": "m",
    "meter": "m",
    "meters": "m",
    "km": "km",
    "kilometre": "km",
    "kilometres": "km",
    "kilometer": "km",
    "kilometers": "km",
    "kg": "kg",
    "kilogram": "kg",
    "kilograms": "kg",
    "g": "g",
    "gram": "g",
    "grams": "g",
    "s": "s",
    "sec": "s",
    "second": "s",
    "seconds": "s",
    "ms": "ms",
    "min": "min",
    "minute": "min",
    "minutes": "min",
    "h": "h",
    "hour": "h",
    "hours": "h",
    "m/s": "m/s",
    "ms-1": "m/s",
    "m/s^2": "m/s^2",
    "ms-2": "m/s^2",
    "cm^2": "cm^2",
    "cm2": "cm^2",
    "m^2": "m^2",
    "m2": "m^2",
    "cm^3": "cm^3",
    "cm3": "cm^3",
    "m^3": "m^3",
    "m3": "m^3",
    "n": "N",
    "newton": "N",
    "newtons": "N",
    "j": "J",
    "joule": "J",
    "joules": "J",
    "w": "W",
    "watt": "W",
    "watts": "W",
    "v": "V",
    "volt": "V",
    "volts": "V",
    "a": "A",
    "amp": "A",
    "amps": "A",
    "ampere": "A",
    "amperes": "A",
    "hz": "Hz",
    "mol": "mol",
    "moles": "mol",
    "°": "°",
    "degree": "°",
    "degrees": "°",
    "rad": "rad",
    "radian": "rad",
    "radians": "rad",
    "$": "$",
    "£": "£",
}

_NUMBER_TOKEN = re.compile(r"[-+]?\d+(?:\.\d+)?")
_PREFIX_UNIT = re.compile(r"[A-Za-z°£$]+")
#: ``x = 4`` states the value 4; the assignment is not part of the number.
_ASSIGNMENT = re.compile(r"^\s*[A-Za-z][A-Za-z0-9_]*\s*=\s*")
#: A decimal number, optionally with a unit before or after it.
_PLAIN_ANSWER = re.compile(
    r"^\s*(?:[A-Za-z°£$]+\s*)?[-+]?\d+(?:\.\d+)?"
    r"(?:\s+[A-Za-z°£$][A-Za-z°£$^0-9/-]*)?\s*$"
)
#: Words that are a mathematical value in their own right, not English prose.
_KNOWN_WORDS = frozenset({"pi", "e", "exp", "sqrt", "sin", "cos", "tan", "log", "ln"})
_SIG_FIG_RULE = re.compile(r"(\d+)\s*(?:s\.?\s?f\.?|significant\s+figures?)", re.IGNORECASE)
_DECIMAL_RULE = re.compile(r"(\d+)\s*(?:d\.?\s?p\.?|decimal\s+places?)", re.IGNORECASE)
_UNIT_RULE = re.compile(r"\bin\s+([A-Za-z°£/$^0-9-]+)", re.IGNORECASE)
_TOLERANCE_RULE = re.compile(
    "(\\d+(?:\\.\\d+)?)\\s*(?:to|\u2013|-|and)\\s*(\\d+(?:\\.\\d+)?)"
)
_CAO = re.compile(r"\bcao\b", re.IGNORECASE)
_EXACT = re.compile(r"\bexact\b", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class MarkingPolicy:
    """The accuracy requirements one criterion or answer is marked against."""

    required_units: str | None = None
    significant_figures: int | None = None
    decimal_places: int | None = None
    exact_form: bool = False
    correct_answer_only: bool = False
    tolerance: tuple[float, float] | None = None
    require_domain: bool = False

    @property
    def stated(self) -> bool:
        return any(
            (
                self.required_units,
                self.significant_figures,
                self.decimal_places,
                self.exact_form,
                self.correct_answer_only,
                self.tolerance,
                self.require_domain,
            )
        )


@dataclass(frozen=True, slots=True)
class PolicyFinding:
    code: str
    message: str
    severity: str


@dataclass(frozen=True, slots=True)
class AnswerCheck:
    status: str
    findings: tuple[PolicyFinding, ...] = ()
    written_value: float | None = None
    expected_value: float | None = None
    units: str | None = None
    significant_figures: int | None = None
    decimal_places: int | None = None
    detail: dict[str, str] = field(default_factory=dict)

    @property
    def blocking(self) -> bool:
        return any(finding.severity == SEVERITY_DEFINITE for finding in self.findings)


def _canonical_unit(text: str | None) -> str | None:
    if not text:
        return None
    key = text.strip().lower().rstrip(".")
    return _UNIT_ALIASES.get(key, text.strip())


def policy_from_conditions(text: str | None, *, exact_answer: bool = False) -> MarkingPolicy:
    """Read the accuracy requirements a scheme cell states.

    Only rules written in the cell are applied.  ``exact_answer`` records that
    the scheme's expected answer is itself an exact expression, which is a fact
    about the source, not an inference from the student's answer.
    """

    value = text or ""
    significant = _SIG_FIG_RULE.search(value)
    decimals = _DECIMAL_RULE.search(value)
    units = _UNIT_RULE.search(value)
    tolerance: tuple[float, float] | None = None
    range_match = _TOLERANCE_RULE.search(value)
    if range_match:
        low, high = float(range_match.group(1)), float(range_match.group(2))
        tolerance = (min(low, high), max(low, high))
    return MarkingPolicy(
        required_units=_canonical_unit(units.group(1)) if units else None,
        significant_figures=int(significant.group(1)) if significant else None,
        decimal_places=int(decimals.group(1)) if decimals else None,
        exact_form=bool(_EXACT.search(value)) or exact_answer,
        correct_answer_only=bool(_CAO.search(value)),
        tolerance=tolerance,
        require_domain="domain" in value.lower(),
    )


def _number_and_unit(text: str) -> tuple[str | None, str | None]:
    """The final number in an answer and whatever unit follows it."""

    value = (text or "").strip().rstrip(".")
    matches = list(_NUMBER_TOKEN.finditer(value))
    if not matches:
        return None, None
    match = matches[-1]
    tail = value[match.end() :].strip()
    unit = tail.split()[0] if tail else None
    if unit:
        unit = unit.strip(".,;:")
    # A unit written before the number ("$5") is still the answer's unit.
    if unit is None:
        prefix = value[: match.start()].strip()
        if prefix and _PREFIX_UNIT.fullmatch(prefix):
            unit = prefix
    return match.group(0), unit


def _significant_figures(token: str) -> int | None:
    text = token.lstrip("+-")
    if "." in text:
        digits = text.replace(".", "").lstrip("0")
        return len(digits) if digits else None
    digits = text.lstrip("0")
    if not digits:
        return None
    # A trailing zero in a whole number is not significant unless a decimal
    # point says it is, so ``1200`` reads as two significant figures.
    trimmed = digits.rstrip("0") or digits
    return len(trimmed)


def _decimal_places(token: str) -> int:
    return len(token.split(".", 1)[1]) if "." in token else 0


def check_written_answer(
    written: str | None,
    *,
    expected: str | None = None,
    policy: MarkingPolicy = MarkingPolicy(),
) -> AnswerCheck:
    """Apply stated requirements to a written final answer.

    An unreadable answer produces ``UNREADABLE`` rather than a verdict: a number
    this build cannot read proves nothing about the student or the award.
    """

    value_text = _ASSIGNMENT.sub("", written or "").strip()
    token, unit = _number_and_unit(value_text)
    findings: list[PolicyFinding] = []
    expected_value: float | None = None
    if expected:
        expected_token, _ = _number_and_unit(expected)
        if expected_token:
            try:
                expected_value = float(expected_token)
            except ValueError:
                expected_value = None

    if value_text and not _PLAIN_ANSWER.match(value_text) and _readable_answer(value_text):
        # An exact symbolic answer (``2*sqrt(3)``, ``pi/3``) has no decimal number
        # to measure; it is still a real answer, so it is compared symbolically
        # rather than declared unreadable.
        return AnswerCheck(status="SYMBOLIC", units=_canonical_unit(unit))

    if token is None:
        return AnswerCheck(
            status="UNREADABLE",
            findings=(
                PolicyFinding(
                    CODE_ANSWER_UNREADABLE,
                    "The answer states no number this build can read, so the "
                    "scheme's accuracy requirements cannot be checked.",
                    SEVERITY_POSSIBLE,
                ),
            ),
            units=_canonical_unit(unit),
        )

    written_value = float(token)
    canonical_unit = _canonical_unit(unit)
    if policy.required_units:
        if canonical_unit is None:
            findings.append(
                PolicyFinding(
                    CODE_UNIT_MISSING,
                    f"The scheme requires the answer in {policy.required_units}, but no "
                    "unit is written.",
                    SEVERITY_DEFINITE,
                )
            )
        elif canonical_unit.lower() != policy.required_units.lower():
            findings.append(
                PolicyFinding(
                    CODE_UNIT_MISMATCH,
                    f"The answer is written in {canonical_unit}; the scheme requires "
                    f"{policy.required_units}.",
                    SEVERITY_DEFINITE,
                )
            )

    significant = _significant_figures(token)
    if policy.significant_figures is not None and significant != policy.significant_figures:
        findings.append(
                PolicyFinding(
                    CODE_SIG_FIG_MISMATCH,
                    f"The answer is given to {significant} significant figure(s); the "
                    f"scheme requires {policy.significant_figures}.",
                    SEVERITY_DEFINITE,
                )
            )
    decimal_places = _decimal_places(token)
    if policy.decimal_places is not None and decimal_places != policy.decimal_places:
        findings.append(
            PolicyFinding(
                CODE_DECIMAL_PLACE_MISMATCH,
                f"The answer is given to {decimal_places} decimal place(s); the scheme "
                f"requires {policy.decimal_places}.",
                SEVERITY_DEFINITE,
            )
        )

    if policy.tolerance is not None and expected_value is not None:
        low, high = policy.tolerance
        if not low <= written_value <= high:
            findings.append(
                PolicyFinding(
                    CODE_OUTSIDE_TOLERANCE,
                    f"The answer {written_value:g} is outside the scheme's accepted "
                    f"range {low:g} to {high:g}.",
                    SEVERITY_DEFINITE,
                )
            )
    elif (
        expected_value is not None
        and policy.tolerance is None
        and policy.significant_figures is None
        and policy.decimal_places is None
        and abs(written_value - expected_value) > 1e-9
    ):
        # A different number is not a formatting problem.  Whether it is wrong
        # depends on the mathematics, which the scheme audit decides; here it is
        # recorded for a person rather than overwritten.
        findings.append(
            PolicyFinding(
                CODE_OUTSIDE_TOLERANCE,
                f"The answer {written_value:g} differs from the scheme's "
                f"{expected_value:g} and the scheme states no tolerance.",
                SEVERITY_POSSIBLE,
            )
        )

    if policy.exact_form and expected and written:
        decision = equivalent(written, expected)
        if decision is False:
            findings.append(
                PolicyFinding(
                    CODE_NOT_EXACT_FORM,
                    "The scheme asks for the exact value, and the written answer is not "
                    "mathematically equal to it.",
                    SEVERITY_DEFINITE,
                )
            )

    if policy.require_domain and expected:
        lowered = (written or "").lower()
        if not any(marker in lowered for marker in ("domain", "x \u2260", "x >", "x <", ">", "<")):
            findings.append(
                PolicyFinding(
                    CODE_DOMAIN_MISSING,
                    "The scheme requires a domain restriction, and the answer states "
                    "none.",
                    SEVERITY_POSSIBLE,
                )
            )

    status = "CONFORMS"
    if any(finding.severity == SEVERITY_DEFINITE for finding in findings):
        status = "VIOLATES"
    elif findings:
        status = "UNCERTAIN"
    return AnswerCheck(
        status=status,
        findings=tuple(findings),
        written_value=written_value,
        expected_value=expected_value,
        units=canonical_unit,
        significant_figures=significant,
        decimal_places=decimal_places,
        detail={
            "token": token,
            "unit": canonical_unit or "",
            "significant_figures": "" if significant is None else str(significant),
            "decimal_places": str(decimal_places),
        },
    )


def _readable_answer(text: str | None) -> bool:
    """Whether a value can be read as mathematics rather than as a word.

    ``parse_expression`` happily reads ``ten`` as a symbol, which would make an
    English word look like a comparable value.  A number, a bracketed expression
    or a known mathematical token is readable; any other bare word is not.
    """

    value = (text or "").strip()
    if not value or parse_expression(value) is None:
        return False
    if any(character.isdigit() for character in value):
        return True
    if "(" in value:
        return True
    words = {word for word in re.findall(r"[A-Za-z]+", value)}
    return bool(words) and words <= _KNOWN_WORDS


def evaluate_follow_through(
    *,
    prior_expected: str | None,
    prior_written: str | None,
    later_written: str | None,
    later_with_their_value: str | None,
) -> str:
    """Whether a later answer follows the student's own earlier value.

    ``PERMITTED`` means the later answer equals the value the student's earlier
    answer produces (and the earlier answer was itself wrong, so there is
    something to follow through from).  A student who wrote the printed answer
    after an error has not shown follow-through — they may have corrected
    themselves — so ``NOT_APPLICABLE`` is returned rather than credit.
    """

    if not _readable_answer(prior_expected) or not _readable_answer(prior_written):
        return FOLLOW_THROUGH_UNKNOWN
    expected_prior = parse_expression(prior_expected or "")
    written_prior = parse_expression(prior_written or "")
    if expected_prior is None or written_prior is None:
        return FOLLOW_THROUGH_UNKNOWN
    if equivalent(prior_written or "", prior_expected or "") is True:
        return FOLLOW_THROUGH_NOT_APPLICABLE
    later = parse_expression(later_written or "")
    followed = parse_expression(later_with_their_value or "")
    if later is None or followed is None:
        return FOLLOW_THROUGH_UNKNOWN
    try:
        matches_their_value = bool(later.equals(followed))
    except Exception:
        matches_their_value = False
    return FOLLOW_THROUGH_PERMITTED if matches_their_value else FOLLOW_THROUGH_NOT_PERMITTED


__all__ = [
    "CODE_ANSWER_UNREADABLE",
    "CODE_DECIMAL_PLACE_MISMATCH",
    "CODE_DOMAIN_MISSING",
    "CODE_NOT_EXACT_FORM",
    "CODE_OUTSIDE_TOLERANCE",
    "CODE_SIG_FIG_MISMATCH",
    "CODE_UNIT_MISMATCH",
    "CODE_UNIT_MISSING",
    "FOLLOW_THROUGH_NOT_APPLICABLE",
    "FOLLOW_THROUGH_NOT_PERMITTED",
    "FOLLOW_THROUGH_PERMITTED",
    "FOLLOW_THROUGH_UNKNOWN",
    "AnswerCheck",
    "MarkingPolicy",
    "PolicyFinding",
    "check_written_answer",
    "evaluate_follow_through",
    "policy_from_conditions",
]
