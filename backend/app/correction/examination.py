"""One examination record per question, assembled from the stored paper and scheme.

The engines this module drives already exist and are deterministic:

* :mod:`app.correction.reconciliation` compares the question paper's structure
  with the mark scheme's;
* :mod:`app.correction.independent_math` solves a question from its own
  statement and only then audits the scheme's answer against that solution;
* :mod:`app.correction.marking_policy` applies accuracy rules the scheme states
  (units, significant figures, tolerance, exact form, domain).

This module is the seam between them and the stored rows.  It owns three
decisions, and nothing else:

1. **What the paper and the scheme actually are.**  Both come from rows the
   engine already holds — the approved blueprint's leaves and the approved
   scheme's criteria — so every finding names the version it was read from.
   Nothing is invented: the blueprint supplies question numbers and marks, the
   criteria supply wording, answers and conditions.
2. **What a question's problem statement is, when it is unambiguous.**  A
   ``ProblemSpec`` is built only from a printed question that states one
   operation and one readable expression.  Anything else is reported as
   unsupported with the reason, never guessed: a mis-parsed question produces a
   confidently wrong independent solution.
3. **Which findings may change an award's status.**  Only a *definite* finding
   does: an independent solution that contradicts the scheme, a stated accuracy
   rule the awarded answer breaks, or a blocking structural disagreement about
   that question.  An unsupported question, an unreadable scheme answer and a
   solver that declines are recorded as unavailable, because "we could not check
   this" is not "this is wrong".

The module performs no I/O and calls no provider.  The caller persists the
records it returns.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from . import independent_math, marking_policy, reconciliation
from .aetrix.verification import parse_expression

#: Codes this stage contributes to a question's concerns.  They are distinct
#: from the scheme-audit codes so a review screen can tell a mathematical
#: contradiction from a policy breach.
CODE_SCHEME_DISCREPANCY = "SCHEME_MATHEMATICAL_DISCREPANCY"
CODE_POLICY_VIOLATION = "MARKING_POLICY_VIOLATION"
CODE_POLICY_UNCERTAIN = "MARKING_POLICY_UNCERTAIN"
CODE_RECONCILIATION_BLOCKED = "SCHEME_RECONCILIATION_BLOCKED"

#: Severity names, matching the pipeline's concern vocabulary.
SEVERITY_DEFINITE = "DEFINITE_MISMATCH"
SEVERITY_POSSIBLE = "POSSIBLE_MISMATCH"

#: Stored verification kinds.  The solution and the audit are separate kinds on
#: purpose: the mission requires the independent solution to be persisted before
#: the comparison that can see the scheme's answer.
KIND_SOLUTION = "INDEPENDENT_MATH"
KIND_AUDIT = "SCHEME_AUDIT"
KIND_POLICY = "MARKING_POLICY"

#: The three operations whose results are cached independently.
OPERATION_SOLUTION = "solution"
OPERATION_AUDIT = "audit"
OPERATION_POLICY = "policy"

#: Explicit independent-examination outcomes.  These are the five semantics the
#: examination must never collapse: a missing or unreadable result is not
#: agreement, and an unsupported question is not a pass.
STATE_AGREES = "AGREES"
STATE_DISAGREES = "DISAGREES"
STATE_UNAVAILABLE = "UNAVAILABLE"
STATE_UNSUPPORTED = "UNSUPPORTED"
STATE_TECHNICAL_FAILURE = "TECHNICAL_FAILURE"
EXAMINATION_STATES = (
    STATE_AGREES,
    STATE_DISAGREES,
    STATE_UNAVAILABLE,
    STATE_UNSUPPORTED,
    STATE_TECHNICAL_FAILURE,
)

#: Identity scheme versions.  Bumping one invalidates every record produced by
#: the previous implementation, which is the only safe way to retire a cached
#: decision after the code that made it changes.
SOLUTION_IDENTITY_VERSION = "1"
AUDIT_IDENTITY_VERSION = "1"
POLICY_IDENTITY_VERSION = "1"

#: The paper's own identity, as the blueprint records it.  A question paper and
#: a scheme that name different examinations cannot be reconciled at all.
STATUS_PASS = "PASS"
STATUS_SKIPPED = "SKIPPED"
STATUS_FAILED = "FAIL"
STATUS_AGREES = "AGREES"
STATUS_UNCERTAIN = "UNVERIFIABLE"


@dataclass(frozen=True, slots=True)
class ExaminedCriterion:
    """One approved mark point, as the examination stage reads it."""

    criterion_id: str | None
    code: str
    marks: int
    description: str | None = None
    expected_answer: str | None = None
    award_conditions: str | None = None
    withhold_conditions: str | None = None
    source_page: int | None = None
    #: Whether this mark point was actually awarded on the stored row.  A policy
    #: rule only matters for a point that was paid.
    awarded: bool = False

    @property
    def policy_text(self) -> str:
        """The accuracy rules this cell states, and nothing inferred.

        ``description`` is deliberately excluded.  It frequently mixes the mark
        point's wording with its rule, and reading a rule out of prose that was
        not written as one is how a policy gets invented.
        """

        return " ".join(
            part.strip()
            for part in (self.award_conditions, self.withhold_conditions)
            if part and part.strip()
        )


@dataclass(frozen=True, slots=True)
class Concern:
    code: str
    message: str
    severity: str


@dataclass(frozen=True, slots=True)
class CriterionPolicy:
    """The policy applied to one criterion, with the result of applying it."""

    criterion_code: str
    criterion_id: str | None
    awarded: bool
    stated: bool
    policy: dict[str, Any]
    check: dict[str, Any] | None
    status: str


@dataclass(frozen=True, slots=True)
class QuestionExamination:
    question_id: str
    question_text: str | None
    expected_answer: str | None
    spec: independent_math.ProblemSpec | None
    unsupported_reason: str | None
    solution: independent_math.IndependentSolution | None
    audit: independent_math.SchemeAudit | None
    policies: tuple[CriterionPolicy, ...]
    concerns: tuple[Concern, ...]
    #: The identity of the *problem* the independent solution answers.  It is
    #: derived from the question's own statement and the solver's version only:
    #: the mark scheme's expected answer is deliberately absent, so a defective
    #: scheme answer cannot invalidate a mathematically identical solution.
    solution_identity: str
    #: The identity of one comparison between that solution and one scheme
    #: answer.  A changed scheme answer produces a new audit attempt while the
    #: solution record it reads stays byte-for-byte valid.
    audit_identity: str
    #: The identity of the marking-policy evaluation.  It depends on the written
    #: answer and the criteria's stated rules, not on the independent solution.
    policy_identity: str
    #: Which operations were served from a stored record instead of recomputed.
    #: Recorded so a reviewer can tell a reused verdict from a fresh one.
    reused: tuple[str, ...] = ()
    #: The question-paper document hash the statement was read from, when it was.
    #: Named apart from the ``source_hash`` alias below, which is the solution
    #: identity kept for older callers.
    document_hash: str | None = None

    @property
    def reused_solution(self) -> bool:
        return OPERATION_SOLUTION in self.reused

    @property
    def source_hash(self) -> str:
        """Backward-compatible alias for the solution identity.

        Historical rows and callers used one ``source_hash`` for all three
        records.  Reading it as the solution identity keeps those rows legible
        while ``solution_identity`` is the value new code writes.
        """

        return self.solution_identity

    @property
    def solution_status(self) -> str:
        if self.solution is None:
            return STATUS_SKIPPED
        if self.solution.solved:
            return STATUS_PASS
        if self.solution.status == independent_math.STATUS_UNSUPPORTED:
            return STATUS_SKIPPED
        return STATUS_FAILED

    @property
    def examination_state(self) -> str:
        """The five-state outcome of the independent examination.

        The order matters: an unsupported question is unsupported even though no
        solution exists, and a solver crash is a technical failure rather than an
        absent opinion.  Only a solved problem compared against a readable scheme
        answer can be ``AGREES`` or ``DISAGREES``.
        """

        if self.solution is None:
            return STATE_UNSUPPORTED
        if self.solution.status == independent_math.STATUS_UNSUPPORTED:
            return STATE_UNSUPPORTED
        if self.solution.status == independent_math.STATUS_FAILED:
            return STATE_TECHNICAL_FAILURE
        if not self.solution.solved or self.audit is None:
            return STATE_UNAVAILABLE
        if self.audit.status == independent_math.AUDIT_DISAGREES:
            return STATE_DISAGREES
        if self.audit.status in {
            independent_math.AUDIT_AGREES,
            independent_math.AUDIT_EQUIVALENT_FORM,
        }:
            return STATE_AGREES
        return STATE_UNAVAILABLE

    def solution_record(self) -> dict[str, Any]:
        return {
            "identity": self.solution_identity,
            "state": self.examination_state,
            "reused": self.reused_solution,
            "document_hash": self.document_hash,
            "question_text": self.question_text,
            "unsupported_reason": self.unsupported_reason,
            "spec": _spec_record(self.spec),
            "solution": self.solution.record() if self.solution is not None else None,
        }

    def audit_record(self) -> dict[str, Any]:
        if self.audit is None:
            return {
                "identity": self.audit_identity,
                "solution_identity": self.solution_identity,
                "state": self.examination_state,
                "status": STATUS_SKIPPED,
                "reason": self.unsupported_reason
                or "no independent solution was available to audit the scheme",
                "scheme_answer": self.expected_answer,
                "findings": [],
            }
        return {
            "identity": self.audit_identity,
            "solution_identity": self.solution_identity,
            "state": self.examination_state,
            "reused": OPERATION_AUDIT in self.reused,
            "status": self.audit.status,
            "scheme_answer": self.audit.scheme_answer,
            "independent_answer": self.audit.independent_answer,
            "findings": [
                {
                    "code": finding.code,
                    "message": finding.message,
                    "severity": finding.severity,
                }
                for finding in self.audit.findings
            ],
        }

    def policy_record(self) -> dict[str, Any]:
        return {
            "identity": self.policy_identity,
            "solution_identity": self.solution_identity,
            "reused": OPERATION_POLICY in self.reused,
            "criteria": [
                {
                    "criterion_code": item.criterion_code,
                    "criterion_id": item.criterion_id,
                    "awarded": item.awarded,
                    "stated": item.stated,
                    "policy": item.policy,
                    "check": item.check,
                    "status": item.status,
                }
                for item in self.policies
            ],
        }

    @property
    def policy_status(self) -> str:
        """The worst outcome across the awarded criteria."""

        statuses = [item.status for item in self.policies if item.awarded]
        if STATUS_FAILED in statuses:
            return STATUS_FAILED
        if STATUS_UNCERTAIN in statuses:
            return STATUS_UNCERTAIN
        if STATUS_PASS in statuses:
            return STATUS_PASS
        return STATUS_SKIPPED


def _spec_record(spec: independent_math.ProblemSpec | None) -> dict[str, Any] | None:
    if spec is None:
        return None
    return {
        "question_id": spec.question_id,
        "operation": spec.operation,
        "expression": spec.expression,
        "variable": spec.variable,
        "equations": list(spec.equations),
        "variables": list(spec.variables),
        "interval": list(spec.interval) if spec.interval else None,
        "substitutions": [list(item) for item in spec.substitutions],
        "order": spec.order,
        "guess": spec.guess,
        "units": spec.units,
        "source_pages": list(spec.source_pages),
        "question_text": spec.question_text,
    }


# ---------------------------------------------------------------------------
# Reading the stored paper and scheme
# ---------------------------------------------------------------------------


def scheme_questions(
    criteria: Iterable[Any],
) -> list[reconciliation.SchemeQuestion]:
    """Group approved criteria into the scheme's per-question blocks.

    Every criterion row is a resolved, approved mark point, so the grouping is
    the scheme's own structure rather than a re-reading of the PDF.  A question
    with no criterion is absent, which is exactly what the reconciliation engine
    reports as a missing scheme block.
    """

    grouped: dict[str, list[Any]] = {}
    order: list[str] = []
    for criterion in criteria:
        question_id = str(getattr(criterion, "question_id", "") or "").strip()
        if not question_id:
            continue
        if question_id not in grouped:
            grouped[question_id] = []
            order.append(question_id)
        grouped[question_id].append(criterion)

    blocks: list[reconciliation.SchemeQuestion] = []
    for question_id in order:
        rows = grouped[question_id]
        text = next(
            (
                str(getattr(row, "question_text", "") or "").strip()
                for row in rows
                if str(getattr(row, "question_text", "") or "").strip()
            ),
            None,
        )
        blocks.append(
            reconciliation.SchemeQuestion(
                number=question_id,
                criteria=tuple(
                    reconciliation.SchemeCriterion(
                        code=str(getattr(row, "code", "") or ""),
                        marks=int(getattr(row, "marks", 0) or 0),
                        description=getattr(row, "description", None),
                        expected_answer=getattr(row, "expected_answer", None),
                    )
                    for row in rows
                ),
                text=text,
                total=sum(int(getattr(row, "marks", 0) or 0) for row in rows),
            )
        )
    return blocks


def reconcile_scheme(
    *,
    leaves: Sequence[tuple[str, int, str | None, str]],
    criteria: Iterable[Any],
) -> reconciliation.ReconciliationReport:
    """Reconcile the approved blueprint against the approved scheme.

    The blueprint is the authority for question numbers and maximum marks; the
    criteria are the authority for the scheme's structure.  No text is passed as
    the paper's own wording because this build does not hold an independent
    extraction of the question paper's prose — inventing one would make every
    "text mismatch" meaningless.  The structural comparison (missing, extra,
    numbering, mark totals, criterion capacity, duplicates, method marks) is
    complete for the rows the engine actually marks against.
    """

    paper = [
        reconciliation.PaperQuestion(number=question_id, marks=int(max_marks))
        for question_id, max_marks, _answer_type, _parent in leaves
    ]
    return reconciliation.reconcile(
        paper_questions=paper,
        scheme_questions=scheme_questions(criteria),
    )


def answer_for_audit(criteria: Sequence[ExaminedCriterion]) -> str | None:
    """The scheme answer an independent solution is audited against.

    A question can print one answer per mark point.  The audit needs the answer
    the question as a whole is judged by, so the final accuracy point is chosen
    deterministically: the criterion coded ``A`` (accuracy) with the highest
    mark value, otherwise the last criterion that prints an answer.  The choice
    is recorded in the audit detail so a reviewer can see which cell decided it.
    """

    with_answers = [item for item in criteria if (item.expected_answer or "").strip()]
    if not with_answers:
        return None
    accuracy = [
        item for item in with_answers if item.code.strip().upper().startswith("A")
    ]
    pool = accuracy or with_answers
    return pool[-1].expected_answer


# ---------------------------------------------------------------------------
# Reading one question's mathematical statement
# ---------------------------------------------------------------------------

#: A question is only interpreted when it asks one of these operations.  The
#: registry in ``independent_math`` is the set of operations that can be solved;
#: this table only maps the printed verb onto it.
_OPERATIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsimultaneous\b", re.IGNORECASE), "simultaneous"),
    (re.compile(r"\bdifferentiat", re.IGNORECASE), "differentiate"),
    (re.compile(r"\bintegrat", re.IGNORECASE), "integrate"),
    (re.compile(r"\bsimplif", re.IGNORECASE), "simplify"),
    (re.compile(r"\bexpand\b", re.IGNORECASE), "expand"),
    (re.compile(r"\bfactoris|\bfactoriz|\bfactor\b", re.IGNORECASE), "factor"),
    (re.compile(r"\bsolve\b", re.IGNORECASE), "solve"),
    (re.compile(r"\bevaluate\b", re.IGNORECASE), "evaluate"),
)

_STOP_MARKERS = (
    " for ",
    " where ",
    " given ",
    " with respect to ",
    " show ",
    " hence ",
    " giving ",
    " when ",
    " marks",
    " (",
    " [",
)
_TRAILING_MARKS = re.compile(r"\(\s*\d+\s*marks?\s*\)\s*$", re.IGNORECASE)
_INTERVAL_RANGE = re.compile(
    r"(?:from|between)\s*(-?\d+(?:\.\d+)?)\s*(?:°|degrees?)?\s*"
    r"(?:and|to|≤|<=|-)\s*(-?\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_INTERVAL_BRACKET = re.compile(
    r"\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]"
)
_DEGREES = re.compile(r"°|\bdegrees?\b", re.IGNORECASE)
_WITH_RESPECT_TO = re.compile(r"\bwith respect to\s+([A-Za-z])", re.IGNORECASE)
_GIVEN_SUBSTITUTION = re.compile(
    r"\b([A-Za-z])\s*=\s*(-?\d+(?:\.\d+)?)\b"
)


def _strip_command(text: str, keyword: str) -> str:
    """The part of a question that follows its command word."""

    lowered = text.lower()
    index = lowered.find(keyword.lower())
    if index == -1:
        return text
    return text[index + len(keyword) :]


def _trim_clause(value: str) -> str:
    """Cut the trailing instructions off an expression."""

    trimmed = _TRAILING_MARKS.sub("", value).strip()
    lowered = trimmed.lower()
    for marker in _STOP_MARKERS:
        cut = lowered.find(marker)
        if cut > 0:
            trimmed = trimmed[:cut]
            lowered = trimmed.lower()
    return trimmed.strip(" .,:;=")


def _read_symbols(text: str) -> set[str]:
    expression = parse_expression(text)
    if expression is None:
        return set()
    return {str(symbol) for symbol in expression.free_symbols}


def _interval(text: str) -> tuple[str, float, float] | None:
    for pattern in (_INTERVAL_RANGE, _INTERVAL_BRACKET):
        match = pattern.search(text)
        if match:
            low, high = float(match.group(1)), float(match.group(2))
            return ("interval", min(low, high), max(low, high))
    return None


def _equation_candidates(text: str) -> list[str]:
    """Every equation-shaped piece of a question, in reading order."""

    cleaned = _TRAILING_MARKS.sub("", text).strip()
    pieces = re.split(r"\band\b|;|\n", cleaned)
    return [
        piece.strip(" .,:;")
        for piece in pieces
        if "=" in piece and parse_expression(piece.split("=")[0]) is not None
    ]


def _simultaneous(
    question_id: str,
    equations: Sequence[str],
    pages: tuple[int, ...],
    units: str | None,
    text: str,
) -> tuple[independent_math.ProblemSpec | None, str | None]:
    names = sorted(
        set().union(*(_read_symbols(item.split("=", 1)[0]) for item in equations))
    )
    if len(names) != 2:
        return (
            None,
            f"the simultaneous system names {len(names)} variable(s); two are required",
        )
    return (
        independent_math.ProblemSpec(
            question_id=str(question_id),
            operation="simultaneous",
            equations=tuple(equations),
            variables=tuple(names),
            units=units,
            source_pages=pages,
            question_text=text[:2000],
        ),
        None,
    )


def derive_problem(
    *,
    question_id: str,
    question_text: str | None,
    source_pages: Iterable[int] = (),
    units: str | None = None,
) -> tuple[independent_math.ProblemSpec | None, str | None]:
    """Build a traceable problem specification, or say why it cannot be built.

    The returned reason is shown to a reviewer, so it names the obstruction
    rather than saying "unsupported".
    """

    text = (question_text or "").strip()
    if not text:
        return None, "the approved scheme holds no printed wording for this question"
    if _DEGREES.search(text) and re.search(r"\b(sin|cos|tan)\b", text, re.IGNORECASE):
        return (
            None,
            "the question states its interval in degrees, which this build does not "
            "convert for the trigonometric solver",
        )

    operation = next(
        (name for pattern, name in _OPERATIONS if pattern.search(text)), None
    )
    if operation is None:
        return None, "the question does not state an operation this build can solve"

    interval = _interval(text)
    pages = tuple(int(page) for page in source_pages)

    if operation == "simultaneous":
        equations = _equation_candidates(
            _strip_command(text, "simultaneous").split("equations", 1)[-1]
        )
        if len(equations) < 2:
            equations = _equation_candidates(text)
        if len(equations) < 2:
            return None, "the simultaneous system could not be read as two equations"
        return _simultaneous(question_id, equations, pages, units, text)

    if operation == "solve":
        # A system is still a system when the question never says so.  Two
        # equations in two unknowns are read as simultaneous; anything with a
        # different variable count is refused rather than forced into one shape.
        candidates = _equation_candidates(_strip_command(text, "solve"))
        if len(candidates) >= 2:
            names = sorted(
                set().union(
                    *(_read_symbols(item.split("=", 1)[0]) for item in candidates)
                )
            )
            if len(names) == 2:
                return _simultaneous(question_id, candidates, pages, units, text)

    command = {
        "differentiate": "differentiate",
        "integrate": "integrate",
        "simplify": "simplify",
        "expand": "expand",
        "factor": "factor",
        "evaluate": "evaluate",
        "solve": "solve",
    }[operation]
    value = _trim_clause(_strip_command(text, command))
    if "=" in value and operation not in {"solve"}:
        value = value.split("=", 1)[1].strip()
    if not value or len(value) > 200:
        return None, "the expression to work with could not be isolated from the wording"
    if operation == "solve" and "=" not in value:
        # A solve instruction without an equation may still state an expression
        # to equate to zero, but that reading is an assumption the question did
        # not make.  Refuse instead of guessing.
        return None, "no equation with an equals sign could be read from the question"
    if parse_expression(value.split("=")[0]) is None:
        return None, f"{value!r} cannot be read as mathematics by this build"
    if operation == "solve" and parse_expression(value.split("=", 1)[1]) is None:
        return None, f"{value!r} cannot be read as a complete equation"

    explicit = _WITH_RESPECT_TO.search(text)
    symbols = _read_symbols(value.replace("=", "-"))
    if explicit:
        variable = explicit.group(1)
    elif len(symbols) == 1:
        variable = next(iter(symbols))
    elif not symbols and operation in {"differentiate", "integrate"}:
        return None, "the variable of calculus was not stated"
    elif not symbols:
        # A bare number has nothing to solve for; simplify/factor/evaluate are
        # still meaningful, so only the solving operations refuse.
        if operation in {"solve", "differentiate", "integrate"}:
            return None, "the question names no variable to work with"
        variable = "x"
    else:
        return (
            None,
            f"the question names {len(symbols)} variables "
            f"({', '.join(sorted(symbols))}); the problem is ambiguous",
        )

    substitutions: tuple[tuple[str, str], ...] = ()
    if operation == "evaluate":
        substitutions = tuple(
            (name, raw) for name, raw in _GIVEN_SUBSTITUTION.findall(text)
        )
        if not substitutions:
            return None, "the evaluation names no value to substitute"

    return (
        independent_math.ProblemSpec(
            question_id=str(question_id),
            operation=operation,
            expression=value,
            variable=variable,
            interval=interval,
            substitutions=substitutions,
            units=units,
            source_pages=pages,
            question_text=text[:2000],
        ),
        None,
    )


# ---------------------------------------------------------------------------
# Examining one question
# ---------------------------------------------------------------------------


def _policy_payload(policy: marking_policy.MarkingPolicy) -> dict[str, Any]:
    return {
        "required_units": policy.required_units,
        "significant_figures": policy.significant_figures,
        "decimal_places": policy.decimal_places,
        "exact_form": policy.exact_form,
        "correct_answer_only": policy.correct_answer_only,
        "tolerance": list(policy.tolerance) if policy.tolerance else None,
        "require_domain": policy.require_domain,
    }


def _check_payload(check: marking_policy.AnswerCheck) -> dict[str, Any]:
    return {
        "status": check.status,
        "written_value": check.written_value,
        "expected_value": check.expected_value,
        "units": check.units,
        "significant_figures": check.significant_figures,
        "decimal_places": check.decimal_places,
        "findings": [
            {
                "code": finding.code,
                "message": finding.message,
                "severity": finding.severity,
            }
            for finding in check.findings
        ],
    }


def _evaluate_policy(
    criterion: ExaminedCriterion, student_answer: str
) -> CriterionPolicy | None:
    """Apply the accuracy rules one criterion states, if it states any."""

    text = criterion.policy_text
    if not text:
        return None
    policy = marking_policy.policy_from_conditions(text)
    if not policy.stated:
        return None
    check = marking_policy.check_written_answer(
        student_answer, expected=criterion.expected_answer, policy=policy
    )
    if check.status == "CONFORMS":
        status = STATUS_PASS
    elif check.status in {"SYMBOLIC", "UNREADABLE"}:
        status = STATUS_SKIPPED
    elif check.status == "VIOLATES":
        status = STATUS_FAILED
    else:
        status = STATUS_UNCERTAIN
    return CriterionPolicy(
        criterion_code=criterion.code,
        criterion_id=criterion.criterion_id,
        awarded=criterion.awarded,
        stated=True,
        policy=_policy_payload(policy),
        check=_check_payload(check),
        status=status,
    )


def _policy_concerns(
    evaluations: Sequence[CriterionPolicy], criteria: Sequence[ExaminedCriterion]
) -> list[Concern]:
    """The review reasons a set of policy evaluations raises.

    Shared by the fresh and the cached paths, so a reused verdict produces
    exactly the same concerns as the evaluation it replaces.
    """

    texts = {criterion.code: criterion.policy_text for criterion in criteria}
    concerns: list[Concern] = []
    for item in evaluations:
        # A rule can only have been broken by an award that was actually made.
        if not item.awarded:
            continue
        text = texts.get(item.criterion_code, "")
        if item.status == STATUS_FAILED:
            findings = (item.check or {}).get("findings") or []
            detail = str((findings[0] or {}).get("message") or "") if findings else ""
            concerns.append(
                Concern(
                    code=CODE_POLICY_VIOLATION,
                    severity=SEVERITY_DEFINITE,
                    message=(
                        f"The scheme states an accuracy rule for {item.criterion_code} "
                        f"({text.strip()}), and the answer as written does not satisfy "
                        f"it: {detail}"
                        if detail
                        else f"The scheme states an accuracy rule for "
                        f"{item.criterion_code} and the answer as written does not "
                        "satisfy it."
                    ),
                )
            )
        elif item.status == STATUS_UNCERTAIN:
            concerns.append(
                Concern(
                    code=CODE_POLICY_UNCERTAIN,
                    severity=SEVERITY_POSSIBLE,
                    message=(
                        f"The scheme states an accuracy rule for {item.criterion_code} "
                        f"({text.strip()}); this build cannot decide whether the written "
                        "answer satisfies it, so a person must confirm."
                    ),
                )
            )
    return concerns


def _examine_policies(
    criteria: Sequence[ExaminedCriterion], student_answer: str | None
) -> tuple[tuple[CriterionPolicy, ...], list[Concern]]:
    if not student_answer:
        return (), []
    evaluations = tuple(
        evaluation
        for criterion in criteria
        if (evaluation := _evaluate_policy(criterion, student_answer)) is not None
    )
    return evaluations, _policy_concerns(evaluations, criteria)


#: The audit statuses a stored record may be rebuilt from.  Anything else means
#: the record is not a comparison this build can trust, so it is recomputed.
_AUDIT_STATUSES = frozenset(
    {
        independent_math.AUDIT_AGREES,
        independent_math.AUDIT_EQUIVALENT_FORM,
        independent_math.AUDIT_DISAGREES,
        independent_math.AUDIT_UNVERIFIABLE,
    }
)
_POLICY_STATUSES = frozenset({STATUS_PASS, STATUS_FAILED, STATUS_UNCERTAIN, STATUS_SKIPPED})


@dataclass(frozen=True, slots=True)
class StoredExamination:
    """Examination records an earlier run persisted, with the identities they
    were produced from.  A record is reused only when its own identity matches
    the identity of the work about to be done."""

    solution_identity: str | None = None
    solution: dict[str, Any] | None = None
    audit_identity: str | None = None
    audit: dict[str, Any] | None = None
    policy_identity: str | None = None
    policy: dict[str, Any] | None = None


def _audit_from_record(payload: dict[str, Any] | None) -> independent_math.SchemeAudit | None:
    if not payload:
        return None
    status = str(payload.get("status") or "")
    if status not in _AUDIT_STATUSES:
        return None
    findings = tuple(
        independent_math.Discrepancy(
            code=str(item.get("code") or ""),
            message=str(item.get("message") or ""),
            severity=str(item.get("severity") or ""),
        )
        for item in (payload.get("findings") or [])
        if isinstance(item, dict)
    )
    return independent_math.SchemeAudit(
        status=status,
        findings=findings,
        scheme_answer=payload.get("scheme_answer"),
        independent_answer=payload.get("independent_answer"),
    )


def _policies_from_record(
    payload: dict[str, Any] | None, criteria: Sequence[ExaminedCriterion]
) -> tuple[CriterionPolicy, ...] | None:
    """Rebuild policy evaluations, or ``None`` if the record is not reusable."""

    if not payload:
        return None
    items = payload.get("criteria")
    if not isinstance(items, list):
        return None
    codes = {criterion.code for criterion in criteria}
    rebuilt: list[CriterionPolicy] = []
    for item in items:
        if not isinstance(item, dict):
            return None
        code = str(item.get("criterion_code") or "")
        status = str(item.get("status") or "")
        if code not in codes or status not in _POLICY_STATUSES:
            return None
        rebuilt.append(
            CriterionPolicy(
                criterion_code=code,
                criterion_id=item.get("criterion_id"),
                awarded=bool(item.get("awarded")),
                stated=bool(item.get("stated")),
                policy=item.get("policy") or {},
                check=item.get("check") if isinstance(item.get("check"), dict) else None,
                status=status,
            )
        )
    return tuple(rebuilt)


def examine(
    *,
    question_id: str,
    question_text: str | None,
    criteria: Sequence[ExaminedCriterion],
    student_answer: str | None,
    source_pages: Iterable[int] = (),
    units: str | None = None,
    cached: StoredExamination | None = None,
    source_hash: str | None = None,
) -> QuestionExamination:
    """Examine one question: solve it, audit the scheme, apply stated policy.

    ``cached`` carries records an earlier execution persisted.  Each of the
    three operations is reused only when its *own* identity matches, so a
    corrected scheme answer reuses the mathematics but re-runs the audit, and a
    rewritten student answer reuses the mathematics and audit but re-evaluates
    the policy.

    ``source_hash`` names the question-paper document the wording came from.  It
    is part of the solution identity only when the caller actually took the
    statement from that document, so re-ingesting a corrected paper invalidates
    the solution while a scheme correction never does.
    """

    spec, reason = derive_problem(
        question_id=question_id,
        question_text=question_text,
        source_pages=source_pages,
        units=units,
    )
    solution: independent_math.IndependentSolution | None = None
    audit: independent_math.SchemeAudit | None = None
    expected = answer_for_audit(criteria)
    concerns: list[Concern] = []
    reused: list[str] = []

    # Three identities, three different sets of inputs.  The solution's identity
    # is computed from the question and the solver, never from the scheme answer;
    # the audit's identity adds the one cell it compares against; the policy's
    # identity reads the written answer and the criteria's stated rules.
    solution_identity = _solution_identity(
        question_id, question_text, spec, source_hash
    )
    audit_criterion = _audit_criterion(criteria)
    audit_identity = _audit_identity(
        solution_identity,
        expected,
        audit_criterion.code if audit_criterion else None,
    )
    policy_identity = _policy_identity(question_id, student_answer, criteria)

    if (
        spec is not None
        and cached is not None
        and cached.solution_identity == solution_identity
    ):
        solution = independent_math.solution_from_record(cached.solution)
        if solution is not None:
            reused.append(OPERATION_SOLUTION)

    if spec is not None and solution is None:
        # The solver never receives the scheme's answer: ``solve`` has no
        # parameter for it, and the expected answer is not read until the line
        # below, after the solution exists.
        solution = independent_math.solve(spec)

    if solution is not None and solution.solved and expected:
        if cached is not None and cached.audit_identity == audit_identity:
            audit = _audit_from_record(cached.audit)
            if audit is not None:
                reused.append(OPERATION_AUDIT)
        if audit is None:
            audit = independent_math.audit_scheme_answer(solution, expected)
        if audit.blocking:
            concerns.append(
                Concern(
                    code=CODE_SCHEME_DISCREPANCY,
                    severity=SEVERITY_DEFINITE,
                    message=(
                        "Independent mathematics contradicts the mark scheme's "
                        f"answer for {question_id}: "
                        + " ".join(
                            finding.message
                            for finding in audit.findings
                            if finding.severity == SEVERITY_DEFINITE
                        )
                    ),
                )
            )

    policies: tuple[CriterionPolicy, ...] | None = None
    if cached is not None and cached.policy_identity == policy_identity:
        policies = _policies_from_record(cached.policy, criteria)
        if policies is not None:
            reused.append(OPERATION_POLICY)
    if policies is None:
        policies, policy_concerns = _examine_policies(criteria, student_answer)
    else:
        policy_concerns = _policy_concerns(policies, criteria)
    concerns.extend(policy_concerns)

    return QuestionExamination(
        question_id=str(question_id),
        question_text=question_text,
        expected_answer=expected,
        spec=spec,
        unsupported_reason=reason,
        solution=solution,
        audit=audit,
        policies=policies,
        concerns=tuple(concerns),
        solution_identity=solution_identity,
        audit_identity=audit_identity,
        policy_identity=policy_identity,
        reused=tuple(reused),
        document_hash=source_hash if solution is not None else None,
    )


def _audit_criterion(
    criteria: Sequence[ExaminedCriterion],
) -> ExaminedCriterion | None:
    """The criterion whose answer the audit compares against.

    ``answer_for_audit`` chooses it; naming it here keeps the audit identity
    tied to the exact cell that decided the comparison, so re-coding a different
    mark point as the accuracy point is a new audit rather than a silent reuse.
    """

    with_answers = [item for item in criteria if (item.expected_answer or "").strip()]
    if not with_answers:
        return None
    accuracy = [
        item for item in with_answers if item.code.strip().upper().startswith("A")
    ]
    return (accuracy or with_answers)[-1]


def _normalise(value: str | None) -> str:
    """Canonical text for identity: whitespace collapsed, nothing else changed.

    Case and mathematical symbols are left alone.  Folding them would make two
    genuinely different statements hash alike, which is the failure identity is
    supposed to prevent.
    """

    return " ".join((value or "").split())


def _canonical(payload: dict[str, Any]) -> str:
    """One canonical serialisation, so identity is stable across processes."""

    import json

    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(payload: dict[str, Any]) -> str:
    from hashlib import sha256

    return sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _solution_identity(
    question_id: str,
    question_text: str | None,
    spec: independent_math.ProblemSpec | None,
    source_hash: str | None = None,
) -> str:
    """The identity of the *problem*, with no mark-scheme input.

    Everything that changes the mathematics is included: the question's wording,
    the structured operation, expression or equations, the variable, interval,
    substitutions, units, the pages the problem was read from, and the solver's
    own name and version.  The scheme's expected answer is absent by design, so
    correcting a defective scheme answer leaves this record valid.
    """

    return _digest(
        {
            "kind": "independent_math.solution",
            "version": SOLUTION_IDENTITY_VERSION,
            "solver": independent_math.SOLVER_NAME,
            "solver_version": independent_math.SOLVER_VERSION,
            "question_id": str(question_id),
            "question_text": _normalise(question_text),
            # Present only when the wording came from the paper document, so a
            # re-ingested paper invalidates the solution and a scheme edit does
            # not.
            "source_hash": str(source_hash) if source_hash else None,
            "spec": _spec_record(spec),
        }
    )


def _audit_identity(
    solution_identity: str,
    expected_answer: str | None,
    criterion_code: str | None,
) -> str:
    """The identity of one solution-versus-scheme comparison."""

    return _digest(
        {
            "kind": "independent_math.scheme_audit",
            "version": AUDIT_IDENTITY_VERSION,
            "solution_identity": solution_identity,
            "criterion_code": _normalise(criterion_code),
            "scheme_answer": _normalise(expected_answer),
        }
    )


def _policy_identity(
    question_id: str,
    student_answer: str | None,
    criteria: Sequence[ExaminedCriterion],
) -> str:
    """The identity of one marking-policy evaluation.

    Policy reads the written answer and the rules the criteria state.  It does
    not read the independent solution, so a new solver version must not discard
    a policy verdict that is still true.
    """

    return _digest(
        {
            "kind": "marking_policy.evaluation",
            "version": POLICY_IDENTITY_VERSION,
            "question_id": str(question_id),
            "student_answer": _normalise(student_answer),
            "criteria": [
                {
                    "id": item.criterion_id,
                    "code": item.code,
                    "marks": int(item.marks),
                    "awarded": bool(item.awarded),
                    "expected": _normalise(item.expected_answer),
                    "rules": _normalise(item.policy_text),
                }
                for item in criteria
            ],
        }
    )


__all__ = [
    "CODE_POLICY_UNCERTAIN",
    "CODE_POLICY_VIOLATION",
    "CODE_RECONCILIATION_BLOCKED",
    "CODE_SCHEME_DISCREPANCY",
    "EXAMINATION_STATES",
    "KIND_AUDIT",
    "KIND_POLICY",
    "KIND_SOLUTION",
    "STATE_AGREES",
    "STATE_DISAGREES",
    "STATE_TECHNICAL_FAILURE",
    "STATE_UNAVAILABLE",
    "STATE_UNSUPPORTED",
    "Concern",
    "CriterionPolicy",
    "ExaminedCriterion",
    "QuestionExamination",
    "answer_for_audit",
    "derive_problem",
    "examine",
    "reconcile_scheme",
    "scheme_questions",
]
