"""Four different questions a quotation can raise, kept apart.

The engine used to answer one: *does this text appear in the blind reading?*  A
paper then passed that check while being wrong, because existence is not
support.  This module separates the questions so a verdict can say which one
failed:

``EXISTENCE``
    Does the quotation occur in the independent reading of the page?  Deterministic.
    A reading that *disagrees* with the marking pass cannot establish existence:
    the two readers are looking at the same ink and seeing different characters,
    so a quotation "not found" there is a contested reading, not an absence.
``ATTRIBUTION``
    Does the evidence belong to *this* question?  A page carries several answers,
    and a reader asked about one question can return a neighbouring answer.  A
    quotation that is another question's recorded answer on the same page is not
    this question's evidence.
``SUPPORT``
    Does the quotation assert the mathematics the award depends on?  Only a
    criterion with a stated expected answer can be decided here, and only by
    SymPy: a final-answer mark is supported when the quoted expression is
    equivalent to the expected answer, contradicted when it provably is not, and
    unverifiable when either side cannot be read as mathematics.  Method marks
    are ``NOT_APPLICABLE`` to this layer — an expansion is not supposed to equal
    the final answer — and a method mark is therefore never *passed* here.
``CRITERION``
    Does the work satisfy the marking criterion?  That needs the rubric, so it is
    not answered in this module at all: it is a separate, explicitly rubric-aware
    adjudication with its own record and model provenance.

The aggregate rule is deliberately pessimistic: a layer that fails fails the
question, a layer that cannot be decided leaves it unverified, and only three
supported layers produce ``PASS``.  Nothing here changes an award, and nothing
here reads a model's confidence.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from . import evidence_check

#: Layer names, as they are stored and shown to a reviewer.
LAYER_EXISTENCE = "EXISTENCE"
LAYER_ATTRIBUTION = "ATTRIBUTION"
LAYER_SUPPORT = "SUPPORT"
LAYER_CRITERION = "CRITERION"

#: The criterion layer's "no opinion yet" state.  It is not a pass and not a
#: failure: it records that rubric-level adjudication was not taken, because
#: deciding whether work *satisfies* a criterion needs the rubric, a page read and
#: a model, and that is a separate step with its own provenance.
CRITERION_NOT_RUN = "NOT_RUN"
CRITERION_REQUIRED_UNMET = "RUBRIC_ADJUDICATION_NOT_TAKEN"

#: Layer verdicts.
SUPPORTED = "SUPPORTED"
FAILED = "FAILED"
UNVERIFIABLE = "UNVERIFIABLE"
NOT_APPLICABLE = "NOT_APPLICABLE"

#: Whole-question verdicts, reusing the vocabulary the record already had.
STATUS_PASS = evidence_check.STATUS_PASS
STATUS_FAIL = evidence_check.STATUS_FAIL
STATUS_UNVERIFIABLE = evidence_check.STATUS_UNVERIFIABLE

#: Why a layer reached its verdict, so a reviewer is told the reason rather than
#: a label.  These are stored with the record.
REASON_FOUND = "QUOTE_FOUND"
REASON_EQUIVALENT_FORM = "PRESENT_IN_EQUIVALENT_FORM"
REASON_NOT_PRESENT = "NOT_PRESENT"
REASON_CONTESTED_READING = "CONTESTED_READING"
REASON_NO_READING = "NO_USABLE_READING"
REASON_OTHER_QUESTION = "EVIDENCE_OF_ANOTHER_QUESTION"
REASON_AMBIGUOUS = "EVIDENCE_OF_THIS_AND_ANOTHER_QUESTION"
REASON_MATCHES_EXPECTED = "MATCHES_EXPECTED_ANSWER"
REASON_CONTRADICTS_EXPECTED = "CONTRADICTS_EXPECTED_ANSWER"
REASON_NO_EXPECTED_ANSWER = "CRITERION_STATES_NO_EXPECTED_ANSWER"
REASON_UNDECIDABLE = "EXPRESSION_NOT_DECIDABLE"
REASON_NO_QUOTES = "NO_QUOTATIONS"

#: A reading the marking pass and the blind reader both took, but differently.
READING_DIFFERS = "DIFFERS"


@dataclass(frozen=True, slots=True)
class LayerVerdict:
    layer: str
    status: str
    reason: str
    detail: dict[str, Any] = field(default_factory=dict)

    def describe(self) -> dict[str, Any]:
        return {
            "layer": self.layer,
            "status": self.status,
            "reason": self.reason,
            **self.detail,
        }


@dataclass(frozen=True, slots=True)
class EvidenceAssessment:
    """One question's evidence, layer by layer."""

    status: str
    layers: tuple[LayerVerdict, ...] = ()
    codes: tuple[str, ...] = ()
    #: The rubric-aware layer.  ``NOT_RUN`` unless the run bought a criterion
    #: adjudication, and never derived from the three deterministic layers.
    criterion: LayerVerdict = field(
        default_factory=lambda: LayerVerdict(
            LAYER_CRITERION, CRITERION_NOT_RUN, "RUBRIC_NOT_CONFIGURED"
        )
    )

    @property
    def failed_layer(self) -> str | None:
        for layer in self.layers:
            if layer.status == FAILED:
                return layer.layer
        return None

    @property
    def unverifiable_layer(self) -> str | None:
        for layer in self.layers:
            if layer.status == UNVERIFIABLE:
                return layer.layer
        return None

    def describe(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "failed_layer": self.failed_layer,
            "unverifiable_layer": self.unverifiable_layer,
            "layers": [layer.describe() for layer in self.layers],
            "criterion": self.criterion.describe(),
        }


def criterion_layer(verdict: str | None, *, detail: dict[str, Any] | None = None) -> LayerVerdict:
    """The record of the separate, rubric-aware adjudication step.

    Passing it in is how a run says "this was asked and answered"; omitting it
    records that it was not asked.  Neither state is ever inferred from the
    deterministic layers, because existence, attribution and support are all
    statements about text, and satisfaction is a statement about the mark.
    """

    if verdict is None:
        return LayerVerdict(
            LAYER_CRITERION, CRITERION_NOT_RUN, "RUBRIC_NOT_CONFIGURED"
        )
    status = {
        "SUPPORTED": SUPPORTED,
        "NOT_SUPPORTED": FAILED,
        "UNVERIFIABLE": UNVERIFIABLE,
    }.get(str(verdict).upper(), UNVERIFIABLE)
    return LayerVerdict(LAYER_CRITERION, status, str(verdict).upper(), detail or {})


def may_present(
    assessment: EvidenceAssessment, *, criterion_required: bool = False
) -> bool:
    """Whether this evidence may approve an award without a person.

    A ``PASS`` on the three deterministic layers is not enough once the policy
    requires rubric-level adjudication: existence and mathematical support say
    nothing about whether the work earns the mark.  With the requirement off, the
    question is decidable on the deterministic layers alone — which is the
    narrower claim the record makes, and why ``criterion`` is stored either way.
    """

    if assessment.status != STATUS_PASS:
        return False
    if not criterion_required:
        return True
    return assessment.criterion.status == SUPPORTED


def _equivalent(left: str, right: str) -> bool | None:
    """SymPy's verdict, imported lazily so the correction package has no cycle."""

    from .aetrix.verification import equivalent

    return equivalent(left, right)


def _segments(transcript: str | None) -> list[str]:
    """The expressions a reading states, one per equality step.

    A reading is a chain (``(2x^2-10x)(x-3)`` ... ``= 2x^3 - ...``), so it cannot
    be parsed as one expression.  Splitting on ``=`` and on newlines gives the
    steps a reader actually wrote; an equivalent form is looked for among them
    rather than in the raw text, which no parser accepts.
    """

    text = (transcript or "").replace("\n", " = ").replace("\r", " = ")
    parts = [part.strip(" .") for part in text.split("=")]
    return [part for part in parts if part.strip()]


def _equivalent_within(quote: str, transcript: str | None) -> bool:
    """Whether any step of the reading is mathematically the quotation."""

    return any(_equivalent(quote, segment) is True for segment in _segments(transcript))


def _normalise(text: str | None) -> str:
    return evidence_check.normalise(text)


def existence(
    quote: str,
    transcript: str | None,
    *,
    reading_status: str | None,
    evidence_status: str = "WRITTEN",
) -> LayerVerdict:
    """Whether the quotation occurs in the independent reading.

    Two rules that the previous check did not have:

    * a reading that **disagrees** with the marking pass cannot prove absence.
      Both readers looked at the same page and read different characters, so the
      honest verdict is ``UNVERIFIABLE`` — sending the question to a person —
      rather than ``FAILED``, which claimed the quotation was invented.
    * a quotation that is not present character-for-character but *is* present as
      an equivalent expression (``(2x^2-10x)(x-3)`` against ``2x(x-5)(x-3)``) is
      supported: the mathematics is on the page, written differently.
    """

    check = evidence_check.check_quote(quote, transcript)
    if check.status == evidence_check.QUOTE_SUPPORTED:
        return LayerVerdict(LAYER_EXISTENCE, SUPPORTED, check.detail.get("reason", REASON_FOUND))
    if check.status == evidence_check.QUOTE_UNVERIFIABLE:
        return LayerVerdict(
            LAYER_EXISTENCE,
            UNVERIFIABLE,
            REASON_NO_READING,
            {"detail": check.detail},
        )
    if _equivalent_within(quote, transcript):
        return LayerVerdict(LAYER_EXISTENCE, SUPPORTED, REASON_EQUIVALENT_FORM)
    if str(reading_status or "").upper() == READING_DIFFERS:
        # The readings are contested: absence cannot be established from them.
        return LayerVerdict(
            LAYER_EXISTENCE,
            UNVERIFIABLE,
            REASON_CONTESTED_READING,
            {"reading_status": reading_status, "evidence_status": evidence_status},
        )
    if evidence_status not in {"WRITTEN", ""}:
        return LayerVerdict(
            LAYER_EXISTENCE,
            UNVERIFIABLE,
            REASON_NO_READING,
            {"evidence_status": evidence_status},
        )
    return LayerVerdict(LAYER_EXISTENCE, FAILED, REASON_NOT_PRESENT)


def attribution(quote: str, *, other_question_texts: Iterable[str]) -> LayerVerdict:
    """Whether the quotation belongs to this question rather than a neighbour.

    A page carries several questions, and a reader asked about one of them can
    return a neighbouring answer — which is exactly what a three-mark award for a
    blank part looked like.  A quotation found *only* in another question's
    recorded writing is not this question's evidence; one found in both is
    ambiguous and needs a person.
    """

    needle = _normalise(quote)
    if not needle:
        return LayerVerdict(LAYER_ATTRIBUTION, UNVERIFIABLE, REASON_NO_QUOTES)
    matches = [
        text
        for text in other_question_texts
        if needle and needle in _normalise(text)
    ]
    if matches:
        return LayerVerdict(
            LAYER_ATTRIBUTION,
            FAILED,
            REASON_OTHER_QUESTION,
            {"also_written_for": len(matches)},
        )
    return LayerVerdict(LAYER_ATTRIBUTION, SUPPORTED, "OWN_QUESTION")


#: Why a method mark is not judged by the final-answer comparison.
REASON_METHOD_MARK = "METHOD_MARK_NOT_ANSWER_BEARING"

#: Mark-point codes that award the final answer rather than a step towards it.
#: A scheme's accuracy and independent marks (``A1``, ``B1``) state the answer the
#: script should reach; a method mark (``M1``, ``M2``, ``M1FT``) awards the working
#: that leads there.  A scheme transcription can attach the question's answer to a
#: method row as well — 117 method criteria on this deployment do — and comparing
#: that row's quotation with the answer says a correct step is wrong.
_ANSWER_BEARING_PREFIXES = ("A", "B")


def is_answer_bearing(criterion_code: str | None) -> bool:
    """Whether a criterion code names a final-answer mark point.

    An absent code is treated as answer-bearing: without a code the layer cannot
    tell what the quotation was awarded against, and comparing it keeps a real
    contradiction visible.  Only a code that positively names a method mark skips
    the comparison.
    """

    text = str(criterion_code or "").strip().upper()
    if not text:
        return True
    return text.startswith(_ANSWER_BEARING_PREFIXES)


#: A single-variable left-hand side: ``x``, ``y``, ``p_1``.
_SYMBOL_SIDE = re.compile(r"^[A-Za-z](?:_[A-Za-z0-9]+)?$")


def _equation_value(text: str) -> str | None:
    """The value side of ``x = 4``, or ``None`` when the text is not that shape.

    Comparing whole equations made ``x = 7`` pass against ``x = 4``: the shared
    ``x`` was enough for SymPy to call the two equal, so a wrong final answer was
    reported as supported.  When both sides are a single variable equated to an
    expression, the expressions are what have to agree.
    """

    head, separator, tail = str(text or "").partition("=")
    left, right = head.strip(), tail.strip()
    if not separator or not left or not right:
        return None
    return right if _SYMBOL_SIDE.match(left) else None


def support(
    quote: str, *, expected_answer: str | None, criterion_code: str | None = None
) -> LayerVerdict:
    """Whether the quotation asserts the criterion's expected answer.

    Only a criterion that states an expected answer can be decided here, and the
    comparison is SymPy's: a final-answer mark is supported by an equivalent
    expression and contradicted by one that is provably different.  A method mark
    has no expected answer to compare against, so this layer says
    ``NOT_APPLICABLE`` rather than pretending the expansion equals the answer —
    even when the scheme's own row carries the question's final answer, which is
    how a correct expansion was reported as contradicting the mark it earned.
    ``UNVERIFIABLE`` is returned when a comparison cannot be read as mathematics;
    it is never treated as support.
    """

    expected = (expected_answer or "").strip()
    if expected and not is_answer_bearing(criterion_code):
        return LayerVerdict(
            LAYER_SUPPORT,
            NOT_APPLICABLE,
            REASON_METHOD_MARK,
            {"criterion": criterion_code, "quoted": quote},
        )
    if not expected:
        return LayerVerdict(
            LAYER_SUPPORT,
            NOT_APPLICABLE,
            REASON_NO_EXPECTED_ANSWER,
            {"criterion": criterion_code},
        )
    quoted_value = _equation_value(quote)
    expected_value = _equation_value(expected)
    if quoted_value is not None and expected_value is not None:
        verdict = _equivalent(quoted_value, expected_value)
    else:
        verdict = _equivalent(quote, expected)
    if verdict is True:
        return LayerVerdict(
            LAYER_SUPPORT,
            SUPPORTED,
            REASON_MATCHES_EXPECTED,
            {"criterion": criterion_code, "expected": expected},
        )
    if verdict is False:
        return LayerVerdict(
            LAYER_SUPPORT,
            FAILED,
            REASON_CONTRADICTS_EXPECTED,
            {"criterion": criterion_code, "expected": expected, "quoted": quote},
        )
    return LayerVerdict(
        LAYER_SUPPORT,
        UNVERIFIABLE,
        REASON_UNDECIDABLE,
        {"criterion": criterion_code, "quoted": quote},
    )


def _aggregate(layers: Sequence[LayerVerdict]) -> str:
    """Fail closed: a failed layer fails, an undecided layer leaves it unverified."""

    statuses = {layer.status for layer in layers}
    if FAILED in statuses:
        return STATUS_FAIL
    if UNVERIFIABLE in statuses:
        return STATUS_UNVERIFIABLE
    return STATUS_PASS


def assess_question(
    quotes: Sequence[tuple[str, str | None]],
    *,
    transcript: str | None,
    reading_status: str | None,
    evidence_status: str = "WRITTEN",
    other_question_texts: Iterable[str] = (),
    expected_answers: Mapping[str, str] | None = None,
    criterion: LayerVerdict | None = None,
) -> EvidenceAssessment:
    """Assess one question's quotations, layer by layer.

    ``quotes`` pairs each quotation with the criterion code it was awarded
    against, so the support layer can compare it with that criterion's expected
    answer.  A quotation with no code is assessed for existence and attribution
    only, and the support layer records that it had nothing to compare.

    Every quotation passed here must be one an **award** rests on.  The marking
    pass also quotes the script when it withholds a mark — ``2x^2-11x`` against a
    scheme answer of ``2x^2+29x`` is the marker's reason *not* to award — and
    judging those as evidence for an award contradicts the award they explain.
    """

    expected = {str(key): str(value) for key, value in (expected_answers or {}).items()}
    others = tuple(other_question_texts)
    layers: list[LayerVerdict] = []
    codes: list[str] = []
    criterion_layer_verdict = criterion or criterion_layer(None)
    if not quotes:
        # An award with no quotation at all is not a pass: nothing was checked.
        layers.append(
            LayerVerdict(LAYER_EXISTENCE, UNVERIFIABLE, REASON_NO_QUOTES)
        )
        return EvidenceAssessment(
            STATUS_UNVERIFIABLE, tuple(layers), (), criterion_layer_verdict
        )
    for quote, code in quotes:
        text = str(quote or "").strip()
        if code:
            codes.append(str(code))
        layers.append(
            existence(
                text,
                transcript,
                reading_status=reading_status,
                evidence_status=evidence_status,
            )
        )
        layers.append(attribution(text, other_question_texts=others))
        layers.append(
            support(text, expected_answer=expected.get(str(code or "")), criterion_code=code)
        )
    return EvidenceAssessment(
        _aggregate(layers),
        tuple(layers),
        tuple(dict.fromkeys(codes)),
        criterion_layer_verdict,
    )


def missing_final_answer(
    transcript: str | None, *, expected_answers: Iterable[str], awarded: int
) -> LayerVerdict:
    """A zero final-answer mark against a reading that shows the expected answer.

    The mirror of the four false passes: an independent reading can contain the
    answer and the marking pass can still award nothing for it.  Two very
    different things then look identical in the result — a student who did not
    write the answer, and an extractor that missed it — so the question is sent
    to a person instead of being presented as a confident zero.

    The rule is narrow on purpose.  It fires only for a zero, only when the
    criterion states an expected answer, and only when the **leading term** of
    that answer appears in the reading: a match on the whole answer would be
    caught elsewhere, and a match on a single number would flag half the paper.
    """

    if int(awarded or 0) != 0:
        return LayerVerdict(LAYER_SUPPORT, NOT_APPLICABLE, REASON_NO_EXPECTED_ANSWER)
    reading = _normalise(transcript)
    if not reading:
        return LayerVerdict(LAYER_SUPPORT, UNVERIFIABLE, REASON_NO_READING)
    for answer in expected_answers:
        if _equivalent_within(answer, transcript):
            return LayerVerdict(
                LAYER_SUPPORT,
                FAILED,
                REASON_MATCHES_EXPECTED,
                {"expected": answer, "awarded": 0},
            )
        if _leading_term_present(answer, reading):
            return LayerVerdict(
                LAYER_SUPPORT,
                UNVERIFIABLE,
                "EXPECTED_ANSWER_MAY_BE_PRESENT",
                {"expected": answer, "awarded": 0},
            )
    return LayerVerdict(LAYER_SUPPORT, NOT_APPLICABLE, REASON_NO_EXPECTED_ANSWER)


def _leading_term_present(expected_answer: str, normalised_reading: str) -> bool:
    """Whether the answer's leading term (``8y^2`` of ``8y^2+10y-3``) is written."""

    text = _normalise(expected_answer)
    if not text:
        return False
    match = _leading_term(text)
    if not match or len(match) < 3:
        return False
    return match in normalised_reading


def _leading_term(text: str) -> str:
    """The first term of a normalised expression, including its sign and power."""

    depth = 0
    for index, character in enumerate(text):
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
        elif character in "+-" and depth == 0 and index > 0:
            return text[:index]
    return text


__all__ = [
    "CRITERION_NOT_RUN",
    "CRITERION_REQUIRED_UNMET",
    "FAILED",
    "LAYER_ATTRIBUTION",
    "LAYER_CRITERION",
    "LAYER_EXISTENCE",
    "LAYER_SUPPORT",
    "NOT_APPLICABLE",
    "READING_DIFFERS",
    "REASON_AMBIGUOUS",
    "REASON_CONTESTED_READING",
    "REASON_CONTRADICTS_EXPECTED",
    "REASON_EQUIVALENT_FORM",
    "REASON_MATCHES_EXPECTED",
    "REASON_METHOD_MARK",
    "REASON_NOT_PRESENT",
    "REASON_NO_EXPECTED_ANSWER",
    "REASON_NO_QUOTES",
    "REASON_NO_READING",
    "REASON_OTHER_QUESTION",
    "REASON_UNDECIDABLE",
    "STATUS_FAIL",
    "STATUS_PASS",
    "STATUS_UNVERIFIABLE",
    "SUPPORTED",
    "UNVERIFIABLE",
    "EvidenceAssessment",
    "LayerVerdict",
    "assess_question",
    "attribution",
    "criterion_layer",
    "existence",
    "is_answer_bearing",
    "may_present",
    "missing_final_answer",
    "support",
]
