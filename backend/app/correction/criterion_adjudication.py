"""Does the page show that this mark point is satisfied?

The evidence contract in :mod:`app.correction.evidence_support` deliberately
stops short of this question.  ``EXISTENCE``, ``ATTRIBUTION`` and ``SUPPORT``
are about *text*: does a reading contain the quotation, does the quotation
belong to this question, is the quoted expression mathematically the scheme's
answer.  ``CRITERION`` is about the mark — and a text-only comparison cannot
decide it, because two independent readers can normalise the same handwriting
into the same mathematically correct expression.  A reader that "repairs" a
sign error produces a transcript that exists, is attributed correctly and
supports the scheme's answer.  Every deterministic layer passes, and the mark is
wrong.

This module is the separate, rubric-aware stage.  It is handed the **original
page image**, the criterion, and the mark the marking pass awarded as a *claim*,
and it must establish from the ink what the candidate actually wrote and whether
that writing satisfies the criterion.  It is not a second opinion on the
transcript: the transcript is the thing under test.

Four statements are kept apart in every verdict, and a verdict is only usable
when they agree with each other:

``observation``
    What is physically on the page: the writing, and where.  A blank region is
    recorded as blank, an unreadable one as ambiguous — the two are never the
    same answer.
``interpretation``
    What that writing means mathematically.  It is never silently simplified,
    corrected or completed.
``criterion evaluation``
    Whether the interpreted work meets the stated requirement — a method, a
    substitution, an intermediate step, a result, a unit.  A method mark is not
    compared with the final answer.
``decision``
    ``PASS``, ``FAIL``, ``UNVERIFIABLE`` or ``NOT_RUN``.

The rules below are deliberately pessimistic and none of them reads the model's
self-reported confidence:

* a ``PASS`` needs an observation.  A verdict that names an expression while
  observing nothing is a belief about the answer, not a reading of the page;
* any stated ambiguity makes the verdict ``UNVERIFIABLE``, whether the model
  called it a pass or a failure: an ambiguous page cannot establish either;
* a verdict whose two halves disagree (``PASS`` with ``satisfied: false``,
  ``FAIL`` with ``satisfied: true``, a blank page marked ``PASS``) is
  ``UNVERIFIABLE`` rather than resolved by picking one half;
* a declared ``FAIL`` whose observation is provably the scheme's own answer, or
  a declared ``PASS`` whose observation provably is not, is ``UNVERIFIABLE``.
  The reply contradicts itself, and this module does not choose a winner;
* a criterion the reply does not mention was not adjudicated: it is
  ``NOT_RUN``, never assumed satisfied.

Nothing here changes an award.  Nothing here is inferred from another
criterion's verdict: each mark point is bought, parsed and judged on its own,
and a question's verdict is only an aggregate of those.
"""

from __future__ import annotations

import io
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..providers.json import parse_json_text

#: The verification kind, stored in ``verification_results.kind``.  There is one
#: record per question; the per-criterion verdicts live inside its detail, each
#: with its own reference, page and explanation.
KIND = "CRITERION"

#: The prompt asset and the ledger purpose this stage calls under.  The purpose
#: decides the capability (independent review), so this stage cannot execute on
#: a model that is not permitted to review — and it can never be the marking
#: model's own reading, because that model holds no review grant.
PROMPT_ID = "aetrix_v5_5_criterion_adjudication"
PURPOSE = "criterion_adjudication"

#: Verdicts.  ``NOT_RUN`` is not a soft failure: it records that no adjudication
#: exists for this criterion, and it is never presented or counted as a pass.
VERDICT_PASS = "PASS"
VERDICT_FAIL = "FAIL"
VERDICT_UNVERIFIABLE = "UNVERIFIABLE"
VERDICT_NOT_RUN = "NOT_RUN"
REPORTED_VERDICTS = (VERDICT_PASS, VERDICT_FAIL, VERDICT_UNVERIFIABLE)

#: Why a verdict could not be reached.  Stored, so a reviewer is told a reason
#: rather than a label.
REASON_REPLY_UNREADABLE = "REPLY_UNREADABLE"
REASON_QUESTION_MISMATCH = "QUESTION_MISMATCH"
REASON_NO_OBSERVATION = "NO_OBSERVED_WRITING"
REASON_PAGE_NOT_SUPPLIED = "PAGE_NOT_SUPPLIED"
REASON_AMBIGUOUS = "AMBIGUOUS_OBSERVATION"
REASON_CONTRADICTORY = "CONTRADICTORY_VERDICT"
REASON_SCHEME_CONTRADICTS = "OBSERVATION_CONTRADICTS_SCHEME"
REASON_UNKNOWN_VERDICT = "UNKNOWN_VERDICT"
REASON_DUPLICATE = "CRITERION_REPORTED_TWICE"
REASON_NOT_REPORTED = "CRITERION_NOT_IN_REPLY"
REASON_NO_PAGE = "NO_PAGE_RESOLVED"
REASON_UNAVAILABLE = "ADJUDICATION_UNAVAILABLE"
REASON_BUDGET = "BUDGET_EXHAUSTED"

#: What one page-anchored request may return.
RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "question_id": {"type": "STRING"},
        "reading": {
            "type": "OBJECT",
            "properties": {
                # The reader's answer-region observation, kept separate from the
                # per-criterion observations so a blank part is visible even
                # when no criterion was named for it.
                "observed_writing": {"type": "STRING"},
                "ambiguities": {"type": "ARRAY", "items": {"type": "STRING"}},
                "pages_inspected": {"type": "ARRAY", "items": {"type": "NUMBER"}},
            },
            "required": ["observed_writing"],
        },
        "criteria": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "reference": {"type": "STRING"},
                    "page": {"type": "NUMBER"},
                    # Empty only when ``blank`` is true: nothing written where
                    # this criterion's evidence belongs.
                    "observed_writing": {"type": "STRING"},
                    "blank": {"type": "BOOLEAN"},
                    "ambiguities": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "satisfied": {"type": "BOOLEAN", "nullable": True},
                    "verdict": {
                        "type": "STRING",
                        "enum": list(REPORTED_VERDICTS),
                    },
                    "explanation": {"type": "STRING"},
                },
                "required": ["reference", "verdict", "observed_writing", "page"],
            },
        },
    },
    "required": ["question_id", "reading", "criteria"],
}

#: The response ceiling for one adjudication: a question's criteria and a short
#: explanation each.  It is deliberately smaller than a marking reply.
MAX_OUTPUT_TOKENS = 4096

#: The most characters of observed writing one verdict carries.  A model that
#: transcribes the whole page is not describing the region it was asked about.
MAX_OBSERVED_CHARS = 1200


@dataclass(frozen=True, slots=True)
class CriterionClaim:
    """One mark point the marking pass awarded, stated as a claim to test."""

    reference: str
    code: str
    marks: int
    description: str
    awarded_marks: int
    expected_answer: str | None = None
    required_evidence: str | None = None
    award_conditions: str | None = None
    withhold_conditions: str | None = None
    justification: tuple[str, ...] = ()
    #: Who is making the claim.  A missed-answer investigation tests the
    #: *independent reading's* claim, not the marking pass's, and saying so
    #: keeps the two from being read as one statement.
    claim_source: str = "the marking pass"

    def lines(self) -> list[str]:
        """The criterion and the claim, in the words a verifier needs."""

        lines = [
            f"- {self.reference} ({self.marks} mark(s)): {self.description}",
        ]
        if self.expected_answer:
            lines.append(f"    scheme answer for this mark: {self.expected_answer}")
        if self.required_evidence:
            lines.append(f"    must show: {self.required_evidence}")
        if self.award_conditions:
            lines.append(f"    award when: {self.award_conditions}")
        if self.withhold_conditions:
            lines.append(f"    withhold when: {self.withhold_conditions}")
        lines.append(f"    marks awarded by the marking pass: {self.awarded_marks}")
        if self.justification:
            quoted = "; ".join(f"{text!r}" for text in self.justification)
            lines.append(
                f"    {self.claim_source} states this script text is written for "
                "this mark: " + quoted
            )
        else:
            lines.append(f"    {self.claim_source} recorded no quotation for this mark.")
        return lines


@dataclass(frozen=True, slots=True)
class CriterionVerdict:
    """One criterion's adjudication, with the four statements kept apart."""

    reference: str
    status: str
    reason: str
    #: What is physically written, as read from the page.
    observed_writing: str = ""
    #: Whether the observed region carries any writing at all.
    blank: bool = False
    #: Everything the reader could not resolve.  Any entry makes this verdict
    #: unverifiable; it is never averaged away.
    ambiguities: tuple[str, ...] = ()
    #: The reader's mathematical interpretation, before any criterion judgement.
    interpretation: str = ""
    #: The reader's answer to "does this satisfy the criterion".
    satisfied: bool | None = None
    explanation: str = ""
    page: int | None = None
    region: dict[str, Any] | None = None

    @property
    def usable(self) -> bool:
        """Whether this verdict may be relied on without a person."""

        return self.status == VERDICT_PASS

    def describe(self) -> dict[str, Any]:
        return {
            "reference": self.reference,
            "status": self.status,
            "reason": self.reason,
            "observation": {
                "writing": self.observed_writing,
                "blank": self.blank,
                "ambiguities": list(self.ambiguities),
                "page": self.page,
                "region": self.region,
            },
            "interpretation": self.interpretation,
            "satisfied": self.satisfied,
            "explanation": self.explanation,
        }


@dataclass(frozen=True, slots=True)
class Adjudication:
    """One question's adjudication: every criterion it asked about."""

    question_id: str
    status: str
    verdicts: tuple[CriterionVerdict, ...] = ()
    reason: str = ""
    observed_writing: str = ""
    ambiguities: tuple[str, ...] = ()
    pages_inspected: tuple[int, ...] = ()
    #: Criterion references the reply named which were not asked for.  Recorded,
    #: never silently dropped: an unexpected reference means the reply answered
    #: a different question or hallucinated a mark point.
    unexpected_references: tuple[str, ...] = ()

    def verdict(self, reference: str) -> CriterionVerdict | None:
        for item in self.verdicts:
            if item.reference == reference:
                return item
        return None

    def describe(self) -> dict[str, Any]:
        return {
            "question_id": self.question_id,
            "status": self.status,
            "reason": self.reason,
            "observed_writing": self.observed_writing,
            "ambiguities": list(self.ambiguities),
            "pages_inspected": list(self.pages_inspected),
            "unexpected_references": list(self.unexpected_references),
            "criteria": [item.describe() for item in self.verdicts],
        }


def aggregate_status(verdicts: Sequence[CriterionVerdict]) -> str:
    """A question's verdict from its criteria, pessimistically.

    One contradicted criterion contradicts the question; an undecidable one
    leaves it unverified; only every criterion passing is a pass.  A criterion
    that was never adjudicated makes the question ``NOT_RUN`` unless something
    stronger is already known — it is never skipped over.
    """

    statuses = {item.status for item in verdicts}
    if VERDICT_FAIL in statuses:
        return VERDICT_FAIL
    if VERDICT_UNVERIFIABLE in statuses:
        return VERDICT_UNVERIFIABLE
    if not statuses or VERDICT_NOT_RUN in statuses:
        return VERDICT_NOT_RUN
    return VERDICT_PASS


def _text(value: Any) -> str:
    return str(value or "").strip()


def _ambiguities(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return ()
    seen: list[str] = []
    for item in value:
        text = _text(item)
        if text and text not in seen:
            seen.append(text[:200])
    return tuple(seen)


def _page_number(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = int(value)
    return number if float(value) == number else None


def _equivalent(left: str, right: str) -> bool | None:
    """SymPy's verdict, imported lazily so this package has no import cycle."""

    from .aetrix.verification import equivalent

    return equivalent(left, right)


def _judge(
    entry: Mapping[str, Any],
    *,
    reference: str,
    supplied_pages: Sequence[int],
    expected_answer: str | None,
) -> CriterionVerdict:
    """One criterion's reply entry, validated against the page and itself."""

    declared = _text(entry.get("verdict")).upper()
    page = _page_number(entry.get("page"))
    observed = _text(entry.get("observed_writing"))[:MAX_OBSERVED_CHARS]
    blank = bool(entry.get("blank") or False)
    ambiguities = _ambiguities(entry.get("ambiguities"))
    raw_satisfied = entry.get("satisfied")
    satisfied = raw_satisfied if isinstance(raw_satisfied, bool) else None
    explanation = _text(entry.get("explanation"))[:1200]
    interpretation = _text(entry.get("interpretation"))[:600]

    def verdict(status: str, reason: str) -> CriterionVerdict:
        return CriterionVerdict(
            reference=reference,
            status=status,
            reason=reason,
            observed_writing=observed,
            blank=blank,
            ambiguities=ambiguities,
            interpretation=interpretation,
            satisfied=satisfied,
            explanation=explanation,
            page=page,
        )

    if declared not in REPORTED_VERDICTS:
        return verdict(VERDICT_UNVERIFIABLE, REASON_UNKNOWN_VERDICT)
    if page is None or page not in supplied_pages:
        # A verdict about a page this request did not carry is about an
        # imagined page.  It cannot be checked, so it cannot stand.
        return verdict(VERDICT_UNVERIFIABLE, REASON_PAGE_NOT_SUPPLIED)
    if declared == VERDICT_UNVERIFIABLE:
        return verdict(VERDICT_UNVERIFIABLE, REASON_AMBIGUOUS if ambiguities else declared)
    if ambiguities:
        # The reader itself cannot read part of the region.  Neither a pass nor
        # a failure can be established from it, whatever it went on to say.
        return verdict(VERDICT_UNVERIFIABLE, REASON_AMBIGUOUS)
    if not observed and not blank:
        return verdict(VERDICT_UNVERIFIABLE, REASON_NO_OBSERVATION)
    if declared == VERDICT_PASS:
        if blank:
            # Nothing was written, and the model called it satisfied.  That is
            # a belief about the expected answer, not a reading of the ink.
            return verdict(VERDICT_UNVERIFIABLE, REASON_CONTRADICTORY)
        if satisfied is False:
            return verdict(VERDICT_UNVERIFIABLE, REASON_CONTRADICTORY)
        expected = _text(expected_answer)
        if expected and _equivalent(observed, expected) is False:
            # The observation is provably not the scheme's answer, yet the
            # model passed it.  For an answer criterion one of the two is
            # wrong, and this stage does not guess which.
            return verdict(VERDICT_UNVERIFIABLE, REASON_SCHEME_CONTRADICTS)
        return verdict(VERDICT_PASS, "CRITERION_SATISFIED")
    # FAIL
    if satisfied is True:
        return verdict(VERDICT_UNVERIFIABLE, REASON_CONTRADICTORY)
    expected = _text(expected_answer)
    if expected and observed and _equivalent(observed, expected) is True:
        # The writing is the scheme's own answer and the model failed it.
        return verdict(VERDICT_UNVERIFIABLE, REASON_SCHEME_CONTRADICTS)
    return verdict(VERDICT_FAIL, "CRITERION_NOT_SATISFIED")


def _find_entry(
    entries: Sequence[Any], reference: str
) -> tuple[Mapping[str, Any] | None, bool]:
    """The entry for ``reference`` and whether it was reported more than once."""

    wanted = reference.strip().lower()
    matches = [
        entry
        for entry in entries
        if isinstance(entry, Mapping)
        and _text(entry.get("reference")).lower() == wanted
    ]
    if not matches:
        return None, False
    return matches[0], len(matches) > 1


def parse_reply(
    text: str,
    *,
    question_id: str,
    references: Sequence[str],
    supplied_pages: Sequence[int],
    expected_by_reference: Mapping[str, str] | None = None,
) -> Adjudication:
    """One adjudication reply, accepted criterion by criterion.

    A reply that cannot be read, names another question or omits a criterion
    leaves that criterion ``NOT_RUN``/``UNVERIFIABLE``; it never leaves it
    passed.  A duplicated reference is ambiguous and unverifiable rather than
    resolved by taking the first.
    """

    asked = [str(item) for item in references]
    expected = {str(key): str(value) for key, value in (expected_by_reference or {}).items()}
    pages = [int(item) for item in supplied_pages]
    try:
        payload = parse_json_text(text)
    except ValueError:
        payload = None
    if not isinstance(payload, Mapping):
        return Adjudication(
            question_id=question_id,
            status=VERDICT_UNVERIFIABLE,
            verdicts=tuple(
                CriterionVerdict(reference, VERDICT_UNVERIFIABLE, REASON_REPLY_UNREADABLE)
                for reference in asked
            ),
            reason=REASON_REPLY_UNREADABLE,
        )
    reported_question = _text(payload.get("question_id"))
    if reported_question and reported_question != question_id:
        return Adjudication(
            question_id=question_id,
            status=VERDICT_UNVERIFIABLE,
            verdicts=tuple(
                CriterionVerdict(reference, VERDICT_UNVERIFIABLE, REASON_QUESTION_MISMATCH)
                for reference in asked
            ),
            reason=REASON_QUESTION_MISMATCH,
        )

    reading = payload.get("reading")
    reading = reading if isinstance(reading, Mapping) else {}
    entries = payload.get("criteria")
    entries = entries if isinstance(entries, list) else []
    verdicts: list[CriterionVerdict] = []
    for reference in asked:
        entry, duplicated = _find_entry(entries, reference)
        if entry is None:
            verdicts.append(
                CriterionVerdict(reference, VERDICT_NOT_RUN, REASON_NOT_REPORTED)
            )
            continue
        if duplicated:
            verdicts.append(
                CriterionVerdict(reference, VERDICT_UNVERIFIABLE, REASON_DUPLICATE)
            )
            continue
        verdicts.append(
            _judge(
                entry,
                reference=reference,
                supplied_pages=pages,
                expected_answer=expected.get(reference),
            )
        )
    asked_lower = {reference.lower() for reference in asked}
    unexpected = tuple(
        sorted(
            {
                _text(entry.get("reference"))
                for entry in entries
                if isinstance(entry, Mapping)
                and _text(entry.get("reference"))
                and _text(entry.get("reference")).lower() not in asked_lower
            }
        )
    )
    return Adjudication(
        question_id=question_id,
        status=aggregate_status(verdicts),
        verdicts=tuple(verdicts),
        observed_writing=_text(reading.get("observed_writing"))[:MAX_OBSERVED_CHARS],
        ambiguities=_ambiguities(reading.get("ambiguities")),
        pages_inspected=tuple(
            page
            for page in (_page_number(item) for item in reading.get("pages_inspected") or [])
            if page is not None
        ),
        unexpected_references=unexpected,
    )


@dataclass(frozen=True, slots=True)
class GateDecision:
    """What the criterion verdict means for this award's presentation."""

    status: str
    code: str
    requires_review: bool
    blocks_approval: bool
    message: str

    def describe(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "code": self.code,
            "requires_review": self.requires_review,
            "blocks_approval": self.blocks_approval,
            "message": self.message,
        }


#: Concern codes the gate raises.  A contradicted award and an unverified one
#: need different corrections, so they are never collapsed into one reason.
CODE_VERIFIED = "CRITERION_VERIFIED"
CODE_NOT_REQUIRED = "CRITERION_VERIFICATION_NOT_REQUIRED"
CODE_NO_AWARD = "CRITERION_NOT_APPLICABLE"
CODE_CONTRADICTED = "CRITERION_CONTRADICTED"
CODE_UNVERIFIED = "CRITERION_UNVERIFIED"
CODE_NOT_RUN = "CRITERION_NOT_RUN"
CODE_MISSING = "CRITERION_VERIFICATION_MISSING"

_MESSAGES = {
    CODE_CONTRADICTED: (
        "The page shows that this mark point is not satisfied by the writing the "
        "candidate produced. The award was not changed; a person must confirm the "
        "mark against the script."
    ),
    CODE_UNVERIFIED: (
        "The page-anchored verification of this mark point could not establish "
        "either that it is satisfied or that it is not, so the award rests on an "
        "unverified reading. The award was not changed; a person must confirm it."
    ),
    CODE_NOT_RUN: (
        "The page-anchored verification of this mark point did not run, so nothing "
        "has checked the writing against the criterion. The award was not changed; "
        "a person must confirm it."
    ),
    CODE_MISSING: (
        "No page-anchored verification record exists for this awarded question, "
        "and criterion verification was required for this paper. A missing record "
        "is not a passed check; a person must confirm the marks."
    ),
}


def gate(
    awarded: int, status: str | None, *, required: bool
) -> GateDecision:
    """Whether an award may be presented as criterion-verified.

    ``NOT_RUN`` and a missing record both require review.  Neither is ever
    treated as a pass, and neither is silently converted into a failure of the
    award: the mark stands until a person decides.
    """

    if int(awarded or 0) <= 0:
        return GateDecision(
            CODE_NO_AWARD, CODE_NO_AWARD, False, False, "No award depends on this."
        )
    if not required:
        return GateDecision(
            CODE_NOT_REQUIRED,
            CODE_NOT_REQUIRED,
            False,
            False,
            "Criterion verification is not required by this paper's configuration.",
        )
    if status is None:
        return GateDecision(
            VERDICT_NOT_RUN, CODE_MISSING, True, True, _MESSAGES[CODE_MISSING]
        )
    if status == VERDICT_PASS:
        return GateDecision(
            VERDICT_PASS,
            CODE_VERIFIED,
            False,
            False,
            "The page shows that this mark point is satisfied.",
        )
    if status == VERDICT_FAIL:
        return GateDecision(
            VERDICT_FAIL, CODE_CONTRADICTED, True, True, _MESSAGES[CODE_CONTRADICTED]
        )
    if status == VERDICT_UNVERIFIABLE:
        return GateDecision(
            VERDICT_UNVERIFIABLE,
            CODE_UNVERIFIED,
            True,
            True,
            _MESSAGES[CODE_UNVERIFIED],
        )
    # NOT_RUN, or a status this build does not recognise.  Both fail closed.
    return GateDecision(
        VERDICT_NOT_RUN, CODE_NOT_RUN, True, True, _MESSAGES[CODE_NOT_RUN]
    )


@dataclass(frozen=True, slots=True)
class ApprovalBlock:
    """Questions that stop a paper-level approval, and why."""

    blocked: bool
    questions: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()

    def describe(self) -> dict[str, Any]:
        return {
            "blocked": self.blocked,
            "questions": list(self.questions),
            "reasons": list(self.reasons),
        }


def approval_block(
    rows: Iterable[Any],
    records: Mapping[str, Mapping[str, tuple[str, dict[str, Any]]]],
    *,
    required: bool,
) -> ApprovalBlock:
    """Awards that may not be approved because criterion verification failed.

    Read from *stored records*, not from the transient review flag: a row whose
    flag was cleared while its verdict still contradicts it must still block.
    When criterion verification was not required for this paper (the stage was
    disabled, or the job predates it) this returns no block and the existing
    review-state gate is the authority.
    """

    if not required:
        return ApprovalBlock(False)
    questions: list[str] = []
    reasons: list[str] = []
    for row in rows:
        awarded = int(getattr(row, "awarded_marks", 0) or 0)
        if awarded <= 0:
            continue
        question_id = str(getattr(row, "question_id", "") or "")
        found = records.get(question_id, {}).get(KIND)
        status = found[0] if found is not None else None
        decision = gate(awarded, status, required=True)
        if not decision.blocks_approval:
            continue
        questions.append(question_id)
        reasons.append(f"Question {question_id}: {decision.message}")
    return ApprovalBlock(bool(questions), tuple(questions), tuple(reasons))


def answer_presence_signal(status: str | None) -> tuple[str, str, str] | None:
    """The concern a zero's page-anchored answer observation raises.

    A zero is where the blind reading and the page can disagree most damagingly:
    the reading can contain a plausible answer the candidate never wrote.  The
    page decides which of the two happened, and neither outcome awards a mark.

    * ``PASS`` — the criterion the scheme prints for the answer is satisfied by
      writing on the page, so a zero may indeed have missed an answer.  That is
      a review reason, not an award.
    * ``FAIL`` — the page does not contain the answer the reading reported.  That
      is the strongest evidence that the transcription hallucinated it.
    * anything else — the page could not settle it.
    """

    from .findings import SEVERITY_DEFINITE, SEVERITY_POSSIBLE

    if status == VERDICT_PASS:
        return (
            "ANSWER_CONFIRMED_ON_PAGE",
            SEVERITY_POSSIBLE,
            "The page shows writing that satisfies the scheme's mark point for "
            "this answer while no mark was awarded for it. The award was not "
            "changed; a person must decide whether the mark is due.",
        )
    if status == VERDICT_FAIL:
        return (
            "ANSWER_NOT_ON_PAGE",
            SEVERITY_DEFINITE,
            "The page does not show the answer that the independent reading "
            "reported for this question. The zero was not changed, but the "
            "reading cannot be relied on; a person must confirm the script.",
        )
    return (
        "ANSWER_PRESENCE_UNVERIFIED",
        SEVERITY_POSSIBLE,
        "The page could not settle whether the answer the independent reading "
        "reported is written for this question, so a possible missed answer "
        "remains unconfirmed. A person must confirm the script.",
    )


def instructions() -> str:
    """The text half of a page-anchored request's instruction."""

    return (
        "You are verifying one examination mark point against the ORIGINAL page "
        "image. You are not marking the paper and you are not confirming another "
        "reader's transcription: the marking pass's reading is a claim to test.\n"
        "\n"
        "Read the ink. Report only what is physically written: copy characters, "
        "signs and symbols as they appear. Never solve, simplify, correct, "
        "complete or tidy the working, and never write the answer you believe "
        "the question expects. If a character could be one of several, say so in "
        "`ambiguities` instead of choosing. Distinguish a blank region from "
        "writing you cannot read: a blank region is `blank: true` with no "
        "observed writing, an unreadable one has an ambiguity. Ignore printed "
        "question text, printed diagrams and crossed-out work except to say they "
        "are crossed out.\n"
        "\n"
        "For each criterion named below, decide from the writing alone whether "
        "it is satisfied. A method mark is satisfied by the method the candidate "
        "used, not by their expression equalling the final answer; a "
        "substitution mark by the substitution; a result mark by the result. If "
        "the evidence needed is absent, or you cannot read it, return "
        "UNVERIFIABLE — do not infer what the candidate probably meant.\n"
        "\n"
        "Return one entry per criterion, using its reference exactly as given. "
        "Your output must be a single JSON object and nothing else."
    )


def task_text(
    *,
    question_id: str,
    answer_type: str | None,
    claims: Sequence[CriterionClaim],
    region_note: str | None = None,
) -> str:
    """The question, its claims and the region note, as one text part."""

    lines = [
        f"Question: {question_id}",
        f"Answer type: {answer_type or 'not specified'}",
        "",
        "Mark points to verify, each with the mark the marking pass awarded and "
        "the script text it says justifies that mark. Treat the awarded mark and "
        "its quotation as claims, not as facts: the page may not contain that "
        "text at all.",
        *[line for claim in claims for line in claim.lines()],
    ]
    if region_note:
        lines.extend(["", region_note])
    return "\n".join(lines)


def region_note(page: int, bbox: Mapping[str, Any] | None) -> str:
    """What the reviewer is told about the region the marking pass cited."""

    if not bbox:
        return (
            f"The marking pass cited page {page} but recorded no region. Read the "
            "whole page; do not assume the answer is at a particular place."
        )
    box = ", ".join(f"{key}={bbox.get(key)}" for key in ("x0", "y0", "x1", "y1"))
    return (
        f"The marking pass cited page {page}, region ({box}) in normalised page "
        "coordinates. A zoom of that region follows the full pages. The region is "
        "the marking pass's claim about where the work is; if the writing is "
        "elsewhere on the page, judge what is actually there, not the region."
    )


def crop_region(
    image: bytes,
    bbox: Mapping[str, Any] | None,
    *,
    pad: float = 0.02,
    max_bytes: int = 1_500_000,
) -> bytes | None:
    """A safely padded crop of a cited region, or ``None``.

    Cropping is an aid, never the only view: the caller always sends the whole
    page too, because a wrong bounding box (or a continuation on another page)
    must not hide the writing being judged.  A box that cannot produce a
    sensible crop yields no crop rather than a guess.
    """

    if not bbox:
        return None
    try:
        x0 = float(bbox["x0"])
        y0 = float(bbox["y0"])
        x1 = float(bbox["x1"])
        y1 = float(bbox["y1"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
        return None
    from PIL import Image

    try:
        with Image.open(io.BytesIO(image)) as source:
            width, height = source.size
            left = max(0, int((x0 - pad) * width))
            top = max(0, int((y0 - pad) * height))
            right = min(width, int((x1 + pad) * width))
            bottom = min(height, int((y1 + pad) * height))
            if right - left < 24 or bottom - top < 24:
                return None
            crop = source.convert("RGB").crop((left, top, right, bottom))
            scale = min(1.0, 1200 / max(crop.width, crop.height))
            if scale < 1.0:
                crop = crop.resize(
                    (max(1, int(crop.width * scale)), max(1, int(crop.height * scale))),
                    Image.LANCZOS,
                )
            buffer = io.BytesIO()
            crop.save(buffer, format="JPEG", quality=90, optimize=True)
    except Exception:
        # A crop that cannot be produced is omitted, never substituted by a
        # different image.  The full pages are still in the request.
        return None
    data = buffer.getvalue()
    return data if len(data) <= int(max_bytes) else None


def record_detail(
    *,
    adjudication: Adjudication,
    claims: Sequence[CriterionClaim],
    pages: Sequence[int],
    pages_selected: Sequence[int],
    page_source: str,
    model: str | None,
    prompt_version: str | None,
    usage_id: str | None,
    prompt_sha256: str | None,
    started_at: str,
    finished_at: str,
    attempts: int,
    crop: Mapping[str, Any] | None = None,
    purpose: str = "CRITERION",
    failure: str | None = None,
) -> dict[str, Any]:
    """The provenance a stored adjudication must carry to be auditable.

    Every field a reviewer needs in order to re-check the conclusion without
    trusting the engine's summary: the page, the region, the model, the exact
    prompt identity and content hash, the usage row, when it ran, and what it
    observed.
    """

    return {
        "status": adjudication.status,
        "purpose": purpose,
        "question_id": adjudication.question_id,
        "reason": adjudication.reason,
        # Observation, interpretation and decision are stored separately so a
        # reviewer can disagree with the interpretation without the observation
        # disappearing with it.
        "observation": {
            "writing": adjudication.observed_writing,
            "ambiguities": list(adjudication.ambiguities),
            "pages_inspected": list(adjudication.pages_inspected),
        },
        "criteria": [
            {**item.describe(), "marks": next(
                (claim.marks for claim in claims if claim.reference == item.reference), None
            )}
            for item in adjudication.verdicts
        ],
        "claims": [
            {
                "reference": claim.reference,
                "code": claim.code,
                "awarded_marks": claim.awarded_marks,
                "expected_answer": claim.expected_answer,
                "justification": list(claim.justification),
            }
            for claim in claims
        ],
        "unexpected_references": list(adjudication.unexpected_references),
        "page": {
            "source": page_source,
            "selected": list(pages_selected),
            "supplied": list(pages),
        },
        "region": dict(crop) if crop else None,
        "model": model,
        "prompt_version": prompt_version,
        "prompt_id": PROMPT_ID,
        "prompt_sha256": prompt_sha256,
        "usage_id": usage_id,
        "attempts": attempts,
        "started_at": started_at,
        "finished_at": finished_at,
        "failure": failure,
    }


__all__ = [
    "CODE_CONTRADICTED",
    "CODE_MISSING",
    "CODE_NOT_REQUIRED",
    "CODE_NOT_RUN",
    "CODE_NO_AWARD",
    "CODE_UNVERIFIED",
    "CODE_VERIFIED",
    "KIND",
    "MAX_OBSERVED_CHARS",
    "MAX_OUTPUT_TOKENS",
    "PROMPT_ID",
    "PURPOSE",
    "REASON_AMBIGUOUS",
    "REASON_BUDGET",
    "REASON_CONTRADICTORY",
    "REASON_DUPLICATE",
    "REASON_NOT_REPORTED",
    "REASON_NO_OBSERVATION",
    "REASON_NO_PAGE",
    "REASON_PAGE_NOT_SUPPLIED",
    "REASON_QUESTION_MISMATCH",
    "REASON_REPLY_UNREADABLE",
    "REASON_SCHEME_CONTRADICTS",
    "REASON_UNAVAILABLE",
    "REASON_UNKNOWN_VERDICT",
    "REPORTED_VERDICTS",
    "RESPONSE_SCHEMA",
    "VERDICT_FAIL",
    "VERDICT_NOT_RUN",
    "VERDICT_PASS",
    "VERDICT_UNVERIFIABLE",
    "Adjudication",
    "ApprovalBlock",
    "CriterionClaim",
    "CriterionVerdict",
    "GateDecision",
    "aggregate_status",
    "answer_presence_signal",
    "approval_block",
    "crop_region",
    "gate",
    "instructions",
    "parse_reply",
    "record_detail",
    "region_note",
    "task_text",
]
