"""The Aetrix V5.5 question-level marking pipeline.

One job marks one submission against one approved blueprint.  The pipeline:

1. re-loads the job in its own session and refuses to touch a cancelled one;
2. proves it has renderable pages, an approved blueprint and an approved scheme;
3. marks each *leaf* question (a sub-question where the paper has them, the
   question itself otherwise) through the audited provider-call service, in the
   mode the job recorded: one whole-paper request, one request per question
   sequentially, or the same per-question requests executed concurrently in
   dependency-aware waves;
4. persists a question result, its components and its quoted evidence;
5. verifies each award and records uncertainty;
6. retries a bounded number of *unusable* responses, never re-running a question
   that already has a decision;
7. stops at ``REVIEW_REQUIRED`` when anything is unproven, otherwise
   ``FINALIZING`` so the runner can complete the job.

Nothing here invents a mark.  A malformed model response, a missing page, an
inconsistent award or a failed mathematical check produces a review item, not a
zero.  A provider outage raises ``RetryablePipelineError`` so the runner parks
the job with a truthful reason.

Three safeguards sit on top of the marking itself:

* every question records an explicit ``processing_state`` (marked, confirmed
  zero, unmarked, needs review) beside the status the API already exposes;
* the model's own award and raw reply are retained when normalisation changes
  anything, so the evidence survives the correction;
* before this run's marks could stand as the submission's result, the result
  guard compares them with the stored one and refuses to replace an approved or
  overridden result, or to replace a good total with a suspicious one.
"""

from __future__ import annotations

import threading
import uuid
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from ...audit.service import AuditService
from ...core.config import CORRECTION_ENGINE_VERSION, Settings
from ...core.errors import AppError, ErrorCode
from ...core.ids import sha256_hex, utcnow
from ...core.logging import get_logger
from ...core.marking_policy import (
    MARKING_MODELS,
    PRIMARY_MARKING_MODELS,
    PRODUCTION_MARKING_MODEL,
    assignment_problem,
    is_primary_marking_model,
    marking_group,
)
from ...db.models import (
    Assignment,
    CorrectionJob,
    CriterionResult,
    Document,
    DocumentPage,
    ExamBlueprintVersion,
    MarkingEvidence,
    MarkSchemeVersion,
    PageQuestionMapping,
    PromptVersion,
    ProviderResponse,
    ProviderUsage,
    QuestionResult,
    ReconciliationFindingRecord,
    VerificationResult,
)
from ...db.repositories import DocumentRepository, MarkSchemeRepository, ResultRepository
from ...jobs.pipeline import CorrectionPipeline, PipelineOutcome, RetryablePipelineError
from ...jobs.states import JobState
from ...prompts.registry import PromptRegistry
from ...providers.base import LLMInput, LLMProvider
from ...providers.factory import build_provider
from ...providers.json import parse_json_text
from ...schemas.blueprint import BlueprintQuestion, BlueprintStructure
from ...services import operation_budget
from ...services.operation_budget import BudgetExhausted
from ...services.provider_calls import ProviderCallService
from ...storage import build_storage
from ...storage.base import Storage, StorageError
from .. import (
    acceptance,
    criterion_adjudication,
    criterion_identity,
    evidence,
    evidence_check,
    evidence_support,
    examination,
    independent_math,
    ocr,
    page_coverage,
    page_images,
    paper_extraction,
    paper_reconciliation,
    provenance,
    reconciliation,
    recovery,
    resolutions,
    runs,
    sampling,
    scheme_check,
    scheme_extraction,
    transcription,
    transcription_batch,
    transcription_compare,
)
from .. import (
    verification_status as verification_completeness,
)
from ..findings import SEVERITY_DEFINITE, SEVERITY_POSSIBLE
from ..guard import (
    RESULT_SOURCE_AI,
    RESULT_SOURCE_REFUSED,
    PriorResult,
    evaluate_overwrite,
)
from ..integrity import check_mark
from ..processing import (
    ProcessingState,
    ensure_consistent,
    is_scoreable,
    review_for_confidence_only,
    state_for_mark,
    status_for,
)
from ..scheme_criteria import criteria_readiness
from . import parallel
from .parallel import MODE_PARALLEL
from .schema import (
    MARKING_RESPONSE_SCHEMA,
    MarkingResponseInvalid,
    QuestionMark,
    parse_question_mark,
)
from .verification import VerificationOutcome, VerificationRecord, verify_question
from .whole_paper import (
    MAX_WHOLE_PAPER_LEAVES,
    MODE_PER_QUESTION,
    MODE_WHOLE_PAPER,
    WHOLE_PAPER_RESPONSE_SCHEMA,
    WholePaperResponseInvalid,
    detect_truncation,
    paper_sha256,
    parse_whole_paper,
)

logger = get_logger("aetrix.correction.pipeline")

#: The page cap one question-level request carries.  It is the transcription
#: request ceiling by construction, so a configured page limit can never promise
#: more pages than the request builder will actually send.
MAX_PAGES_PER_QUESTION = transcription.TRANSCRIPTION_REQUEST_MAX_PAGES


def _coverage_page_cap(marking_mode: str, settings: Settings) -> int:
    """The page limit a request in this mode actually carries.

    Coverage reports a question whose answer spans more pages than one request
    holds.  Judging a whole-paper run against the per-question cap would report
    a truncation that never happened: the paper request carries the whole script
    up to its own, larger limit.  Both the finding and the message a person sees
    must name the limit the award was really read under.
    """

    if marking_mode == MODE_WHOLE_PAPER:
        return settings.marking.whole_paper_max_pages
    return MAX_PAGES_PER_QUESTION
#: The verification kinds a marking reply produces.  They are replaced as a set so
#: a retry cannot leave a verdict from a reply that no longer exists.
MARKING_VERIFICATION_KINDS = (
    "INTEGRITY",
    "MATHEMATICAL",
    "SCHEME_MATHEMATICAL",
    # Derived from the blind reading of the same pages, so it is replaced with
    # the marking verdicts when a reply that produced it is replaced.
    "EVIDENCE",
)
#: The prompt assets this engine uses.  The double check is a separate asset with
#: its own model role, so the second opinion is not the same request repeated.
PROMPT_MARKING = "aetrix_v5_5_marking"
#: The whole-paper asset is a separate identity: it asks for every leaf at once
#: and carries the bounded output contract, so it is not the same experiment as
#: the per-question prompt and must not share its provenance.
PROMPT_MARKING_WHOLE_PAPER = "aetrix_v5_5_marking_whole_paper"
PROMPT_DOUBLE_CHECK = "aetrix_v5_5_double_check"
PROMPT_TRANSCRIPTION = "aetrix_v5_5_transcription"
#: The asset that reads several questions answered on one page set in a single
#: request.  It is a separate identity, so a batched reading can never be
#: mistaken for the per-question prompt in the provenance of a verdict.
PROMPT_TRANSCRIPTION_BATCH = "aetrix_v5_5_transcription_batch"
#: The page-anchored criterion stage.  It is a separate identity from the blind
#: reading because it is a different question about the same page: the reader
#: says what the ink looks like, this stage says whether that ink earns the mark.
PROMPT_CRITERION_ADJUDICATION = criterion_adjudication.PROMPT_ID

#: The prompt versions whose reply contract asks for the page each quotation is
#: written on.  Requiring a page from a prompt that never offered one would
#: refuse a reply for something the model could not have supplied, so the
#: requirement belongs to the contract the reply was produced under and not to
#: this build.  A prompt version older than these still has its evidence stored
#: unlocated, which is a real gap but not a reply the model got wrong.
PAGE_ATTRIBUTION_PROMPTS = frozenset(
    {f"{PROMPT_MARKING}:v4", f"{PROMPT_MARKING_WHOLE_PAPER}:v2"}
)


def pending_mapping_documents(
    session: Session, tenant_id: uuid.UUID, document_ids: list[uuid.UUID]
) -> list[uuid.UUID]:
    """Which of these documents still need a page-to-question mapping.

    Only ``MAPPED`` is final.  ``PARTIAL`` and ``UNVERIFIED`` mean pages were
    never located — usually because the image mapper could not read them on that
    attempt — and treating those as done would freeze the paper's coverage gap:
    every later attempt would report the same unmapped pages and none could close
    them.  The answer comes from the document's own recorded status, in one query.
    """

    if not document_ids:
        return []
    statuses = dict(
        session.execute(
            select(Document.id, Document.mapping_status).where(
                Document.tenant_id == tenant_id,
                Document.id.in_(document_ids),
            )
        ).all()
    )
    return [
        document_id
        for document_id in document_ids
        if statuses.get(document_id) != "MAPPED"
    ]


def page_attribution_required(prompt_version: str | None) -> bool:
    """Whether the prompt that produced this reply asked for a page."""

    return str(prompt_version or "") in PAGE_ATTRIBUTION_PROMPTS

#: The transcription reply is small and fixed-shape; asking for a marking-sized
#: response would pay for tokens it cannot use.
TRANSCRIPTION_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "question_id": {"type": "STRING"},
        # The reader states whether it found writing, no writing, or writing it
        # cannot read.  An empty reply is then a finding about the page rather
        # than an absence of a finding, and illegible work is never recorded as
        # an empty answer.
        "evidence_status": {
            "type": "STRING",
            "enum": ["WRITTEN", "ABSENT", "ILLEGIBLE"],
        },
        "transcript": {"type": "STRING", "nullable": True},
        "confidence": {"type": "NUMBER"},
        "review_reasons": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": ["question_id", "transcript", "confidence"],
}
#: A batch reply carries one reading per question that was asked.  Each entry has
#: the shape of a single-question reply, so the comparison that follows a reading
#: never depends on which request shape carried it.
TRANSCRIPTION_BATCH_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "readings": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "question_id": {"type": "STRING"},
                    "evidence_status": {
                        "type": "STRING",
                        "enum": ["WRITTEN", "ABSENT", "ILLEGIBLE"],
                    },
                    "transcript": {"type": "STRING", "nullable": True},
                    "confidence": {"type": "NUMBER"},
                    "review_reasons": {"type": "ARRAY", "items": {"type": "STRING"}},
                },
                "required": ["question_id", "transcript", "confidence"],
            },
        }
    },
    "required": ["readings"],
}
#: What a blind reader may say it found: writing, no writing, or writing it
#: cannot read.  Illegible is not an empty answer.
_EVIDENCE_STATUSES = transcription_batch.EVIDENCE_STATUSES
_RETRYABLE = {
    ErrorCode.PROVIDER_UNAVAILABLE,
    ErrorCode.SERVICE_NOT_READY,
    ErrorCode.CONFIGURATION_ERROR,
}


def _leaf_questions(structure: BlueprintStructure) -> list[tuple[str, int, str | None, str]]:
    """Return (question_id, max_marks, answer_type, parent_id) for scoreable leaves."""

    leaves: list[tuple[str, int, str | None, str]] = []
    for question in structure.questions:
        if question.excluded:
            continue
        if question.subquestions:
            for sub in question.subquestions:
                if sub.excluded:
                    continue
                leaves.append(
                    (sub.question_id, sub.max_marks, sub.answer_type, question.question_id)
                )
            continue
        leaves.append(
            (question.question_id, question.max_marks, question.answer_type, question.question_id)
        )
    return leaves


def _question_context(
    question_id: str,
    max_marks: int,
    answer_type: str | None,
    blueprint_question: BlueprintQuestion | None,
) -> str:
    lines = [
        f"Question: {question_id}",
        f"Maximum marks: {max_marks}",
        f"Answer type: {answer_type or 'not specified'}",
    ]
    if blueprint_question is not None:
        if blueprint_question.special_instructions:
            lines.append("Special instructions:")
            lines.extend(f"- {item}" for item in blueprint_question.special_instructions)
        if blueprint_question.criteria_refs:
            lines.append(f"Scheme references: {', '.join(blueprint_question.criteria_refs)}")
    return "\n".join(lines)


def _criterion_lines(criteria: list[Any]) -> list[str]:
    """Every field of a criterion that decides or scopes a mark.

    A code, a mark count and a description are not the scheme.  The model also
    has to see the answer the scheme prints, the evidence it demands, which mark
    point a dependent mark needs first, the alternative routes with the criteria
    they replace, and the conditions under which a mark is awarded or withheld.
    Sending the description alone invites an award the scheme does not support,
    and the run would still report the whole paper as marked against it.

    Kept deliberately plain text: the request is one text part, the model reads
    it alongside the pages, and no field is dropped to save tokens.
    """

    lines: list[str] = []
    for position, criterion in enumerate(criteria):
        # The stable identity comes first: two mark points can print the same
        # code, and a reply that can only quote the code cannot say which of
        # them it awarded.  ``M1#2`` names one row and nothing else.
        ordinal = getattr(criterion, "ordinal", None)
        reference = criterion_identity.criterion_reference(
            str(criterion.code), position if ordinal is None else int(ordinal)
        )
        lines.append(
            f"- {reference} ({criterion.marks} mark(s)): {criterion.description}"
        )
        answer = getattr(criterion, "expected_answer", None)
        if answer:
            lines.append(f"    scheme answer: {answer}")
        evidence = getattr(criterion, "required_evidence", None)
        if evidence:
            lines.append(f"    must show: {evidence}")
        dependencies = getattr(criterion, "dependencies", None) or []
        if dependencies:
            lines.append(
                "    only after: " + ", ".join(str(item) for item in dependencies)
            )
        for alternative in getattr(criterion, "alternatives", None) or []:
            if not isinstance(alternative, dict):
                continue
            code = alternative.get("code")
            if code:
                replaces = alternative.get("replaces") or []
                scope = (
                    " replaces " + ", ".join(str(item) for item in replaces)
                    if replaces
                    else ""
                )
                marks = alternative.get("marks")
                counted = f" ({marks} mark(s))" if marks is not None else ""
                rule = alternative.get("rule") or alternative.get("description") or ""
                lines.append(f"    alternative {code}{counted}{scope}: {rule}")
            else:
                method = alternative.get("method") or "alternative"
                expression = alternative.get("expression") or ""
                lines.append(f"    alternative method: {method}: {expression}")
            threshold = alternative.get("term_count")
            if isinstance(threshold, dict):
                lines.append(
                    "    term count: "
                    f"{threshold.get('count')} of a maximum of "
                    f"{threshold.get('required')} terms in "
                    f"{threshold.get('expression')}"
                )
        award = getattr(criterion, "award_conditions", None)
        if award:
            lines.append(f"    award when: {award}")
        withhold = getattr(criterion, "withhold_conditions", None)
        if withhold:
            lines.append(f"    withhold when: {withhold}")
    return lines


def _reconciliation_identity(
    session: Session,
    current: CorrectionJob,
    *,
    code: str,
    subject: str,
    paper_hash: str | None,
) -> str:
    """The exact inputs one finding depends on, as resolutions defines them."""

    from ...db.models import ExamBlueprintVersion as _Blueprint
    from ...db.models import MarkSchemeVersion as _Scheme

    scheme = session.get(_Scheme, current.scheme_version_id)
    blueprint = session.get(_Blueprint, current.blueprint_version_id)
    return resolutions.source_identity(
        scheme_version_id=current.scheme_version_id,
        blueprint_version_id=current.blueprint_version_id,
        scheme_content_hash=getattr(scheme, "content_hash", None),
        blueprint_content_hash=getattr(blueprint, "content_hash", None),
        paper_content_hash=paper_hash,
        code=code,
        subject=subject,
    )


def _content_hash(value: Any) -> str | None:
    raw = getattr(value, "content_hash", None)
    return str(raw) if raw else None


def _budget_description(
    session: Session, budget_id: uuid.UUID | None
) -> dict[str, Any] | None:
    """The durable allowance this stage reserved against, as readers see it.

    Module-level on purpose: the job detail is assembled by ``AetrixPipeline``
    while the budget ids live on ``_MarkingRun``.  As a method of only one of
    those classes, the other called an attribute that did not exist and every
    run died at finalisation with ``AttributeError``.
    """

    if budget_id is None:
        return None
    row = session.get(operation_budget.CorrectionOperation, budget_id)
    return operation_budget.describe(row) if row is not None else None


def _paper_targets(
    leaves: list[tuple[str, int, str | None, str]],
    results: ResultRepository,
    job_id: uuid.UUID,
) -> list[tuple[str, int, str | None, str]]:
    """The leaves a whole-paper request may cover.

    A question this job already decided is never re-sent: the paper request
    answers the open questions, and the fallback loop answers whatever the paper
    could not.  Re-asking a decided question would replace a decision with a
    second opinion nobody requested.
    """

    targets: list[tuple[str, int, str | None, str]] = []
    for leaf in leaves:
        found = results.get_question(job_id, leaf[0])
        if found is None or _retryable(found):
            targets.append(leaf)
    return targets


def _audit_status(exam: examination.QuestionExamination) -> str:
    """The stored verdict for a scheme audit, in the vocabulary the table holds."""

    if exam.audit is None:
        return "SKIPPED"
    return {
        independent_math.AUDIT_AGREES: "AGREES",
        independent_math.AUDIT_EQUIVALENT_FORM: "EQUIVALENT",
        independent_math.AUDIT_DISAGREES: "DIFFERS",
        independent_math.AUDIT_UNVERIFIABLE: "UNVERIFIABLE",
    }.get(exam.audit.status, "UNKNOWN")


def _with_concern(
    row: QuestionResult, *, code: str, message: str, severity: str
) -> None:
    """Replace one concern code on a row, leaving every other finding alone."""

    concerns = [
        concern for concern in (row.scheme_concerns or []) if concern.get("code") != code
    ]
    concerns.append({"code": code, "message": message, "severity": severity})
    row.scheme_concerns = concerns


def _evidence_failure(
    assessment: evidence_support.EvidenceAssessment,
) -> tuple[str, str, str]:
    """``(concern code, counter key, message)`` for a failed evidence layer.

    The three failures are not interchangeable.  Unsupported evidence means the
    quoted mathematics contradicts the scheme's own answer, which is a wrong
    mark; a quotation belonging to another question means the page mapping or the
    extraction is wrong; a quotation that is simply absent means the award cites
    text the script does not contain.
    """

    layer = assessment.failed_layer
    if layer == evidence_support.LAYER_ATTRIBUTION:
        return (
            "EVIDENCE_WRONG_QUESTION",
            "evidence_wrong_question",
            (
                "A quotation this question awarded marks against is written for a "
                "different question on the same page, so the award is attributed to "
                "the wrong answer. The award was not changed; a person must confirm "
                "which question the evidence belongs to."
            ),
        )
    if layer == evidence_support.LAYER_SUPPORT:
        return (
            "EVIDENCE_UNSUPPORTED",
            "evidence_unsupported",
            (
                "A quotation the award rests on states mathematics that contradicts "
                "the answer the scheme prints for that mark point, so the quotation "
                "exists but does not support the mark. The award was not changed; a "
                "person must confirm the mark."
            ),
        )
    return (
        "EVIDENCE_NOT_FOUND",
        "evidence_failures",
        (
            "At least one quotation this question awarded marks against was not "
            "found in the independent reading of its page. The award was not "
            "changed; a person must confirm the evidence or the mark."
        ),
    )


def _evidence_unverified_reason(
    assessment: evidence_support.EvidenceAssessment,
) -> str:
    """Why an unverifiable evidence verdict could not be decided."""

    layer = assessment.unverifiable_layer
    if layer == evidence_support.LAYER_EXISTENCE:
        reasons = {
            item.reason
            for item in assessment.layers
            if item.layer == evidence_support.LAYER_EXISTENCE
        }
        if evidence_support.REASON_CONTESTED_READING in reasons:
            return (
                "The two readings of the page disagree, so the quotation can be "
                "neither confirmed nor excluded from them."
            )
        return "The reading of the page could not be used to locate the quotation."
    if layer == evidence_support.LAYER_SUPPORT:
        return (
            "The quotation could not be read as mathematics, so it could not be "
            "compared with the scheme's answer."
        )
    if layer == evidence_support.LAYER_ATTRIBUTION:
        return "The quotation could not be attributed to a question."
    return "The evidence could not be decided."


def _transcription_concern(
    code: str,
    *,
    awarded: int,
    kinds: str,
    recorded: list[str],
    transcript: str | None,
    source: str,
) -> tuple[str, str]:
    """The severity and message a reviewer sees for one transcription concern.

    Kept beside the outcome policy so the wording and the decision cannot drift:
    every concern this stage can raise is explained here, and each one says that
    the award was not changed.
    """

    if code == transcription.CONCERN_DIFFERS:
        return (
            SEVERITY_DEFINITE,
            "An independent reading of the script disagrees with this run's "
            f"transcription ({kinds}). This run read {recorded!r} and the "
            f"independent reading is {transcript!r}. The award was not changed; a "
            "person decides which reading the mark rests on.",
        )
    if code == transcription.CONCERN_UNVERIFIED:
        if awarded:
            return (
                SEVERITY_POSSIBLE,
                "The independent transcription for this question could not be used, "
                f"so the {awarded} mark(s) awarded were not verified. The award was "
                "not changed; a person decides.",
            )
        return (
            SEVERITY_POSSIBLE,
            "The independent transcription for this question could not be used, so "
            "the zero it rests on is unverified.",
        )
    if code == transcription.CONCERN_NO_READING:
        return (
            SEVERITY_POSSIBLE,
            "Neither this run's marking pass nor the independent reading recorded "
            f"any answer for a question awarded {awarded} mark(s), so the award has "
            "no transcription behind it. The award was not changed; a person "
            "decides.",
        )
    return (
        SEVERITY_POSSIBLE,
        "The page for this reading was taken from the marking pass's own "
        f"{source.lower()} attribution rather than from an independent mapping, so "
        "agreement confirms what was read on that page, not that the page is the "
        "right one. A person must confirm the page and the reading.",
    )


def sync_coverage_concerns(
    row: QuestionResult,
    coverage_messages: list[str],
    *,
    integrity_passed: bool,
    min_confidence: float,
) -> dict[str, Any]:
    """Reconcile one row's coverage concerns with the current findings.

    Only concerns with the ``PAGE_COVERAGE`` code are added or removed, so a
    transcription or scheme reason is never disturbed.  A flag that existed
    only because of a coverage gap is cleared only when the integrity verdict
    still passes; if anything else flagged the row, the row stays in review.
    """

    current = {f"PAGE_COVERAGE: {message}" for message in coverage_messages}
    concerns = [
        concern for concern in (row.scheme_concerns or []) if isinstance(concern, dict)
    ]
    coverage = [concern for concern in concerns if concern.get("code") == "PAGE_COVERAGE"]
    others = [concern for concern in concerns if concern.get("code") != "PAGE_COVERAGE"]
    kept = [concern for concern in coverage if concern.get("message") in current]
    present = {concern.get("message") for concern in kept}
    added = sorted(current - present)
    removed = [
        concern.get("message") for concern in coverage if concern.get("message") not in current
    ]
    if not added and not removed:
        return {"added": [], "removed": [], "changed": False}

    row.scheme_concerns = others + kept + [
        {"code": "PAGE_COVERAGE", "message": message} for message in added
    ]
    if added:
        row.review_required = True
        row.status = status_for(ProcessingState.NEEDS_REVIEW)
        row.processing_state = ProcessingState.NEEDS_REVIEW.value
    elif not others and not kept and row.review_required and integrity_passed:
        state = state_for_mark(
            awarded=int(row.awarded_marks or 0),
            review_required=False,
            integrity_failed=False,
            confidence=row.confidence,
            min_confidence=min_confidence,
        )
        row.review_required = state is ProcessingState.NEEDS_REVIEW
        row.status = status_for(state)
        row.processing_state = state.value
    return {"added": added, "removed": removed, "changed": True}


def _sync_coverage(
    session: Session,
    job_id: uuid.UUID,
    rows: list[QuestionResult],
    coverage_messages: list[str],
    *,
    min_confidence: float,
    question_coverage: Mapping[str, tuple[str, ...]] | None = None,
) -> list[dict[str, Any]]:
    """Apply the current coverage findings to rows written by an earlier run.

    ``coverage_messages`` are the paper-scoped findings, and they are deliberately
    **not** applied to rows: a paper-level gap is recorded on the job as a paper
    hold, because holding the result and flagging each answer are different
    claims.  Only a finding about a question reaches that question's row, through
    ``question_coverage``.
    """

    if not rows:
        return []
    per_question = question_coverage or {}
    integrity = {
        str(item.question_id): str(item.status)
        for item in session.scalars(
            select(VerificationResult).where(
                VerificationResult.job_id == job_id,
                VerificationResult.kind == "INTEGRITY",
            )
        )
    }
    changes: list[dict[str, Any]] = []
    for row in rows:
        change = sync_coverage_concerns(
            row,
            list(per_question.get(str(row.question_id), ())),
            integrity_passed=integrity.get(str(row.question_id)) == "PASS",
            min_confidence=min_confidence,
        )
        if change["changed"]:
            changes.append({"question_id": str(row.question_id), **change})
    return changes


def coverage_detail(coverage: list[Any]) -> list[dict[str, Any]]:
    """The recorded shape of every coverage finding, including who it is about.

    The scope is stored rather than inferred later: a reader of the run must be
    able to tell a held paper from a withheld question without re-running the
    assessment against page rows that may since have changed.
    """

    return [
        {
            "code": finding.code,
            "blocking": finding.blocking,
            "scope": finding.scope,
            "question_ids": list(finding.question_ids),
        }
        for finding in coverage
    ]


def review_reasons_for(rows: list[QuestionResult]) -> list[str]:
    """An actionable reason for every flagged row, even one that lost its text.

    ``review_required`` is the engine's promise that a person must look.  The
    final state is derived from this list, so deriving it only from stored
    concerns would let a flag with no concern be ignored — the failure would be
    silent, which is the one thing a review flag must never be.  A row with no
    reason gets an explicit one instead of disappearing.
    """

    reasons: list[str] = []
    for row in rows:
        if not row.review_required:
            continue
        concerns = [
            concern
            for concern in (row.scheme_concerns or [])
            if isinstance(concern, dict)
        ]
        if not concerns:
            reasons.append(
                f"Question {row.question_id}: flagged for review without a recorded "
                "reason, so a person must decide it."
            )
            continue
        for concern in concerns:
            reasons.append(
                f"Question {row.question_id}: "
                f"{concern.get('message') or concern.get('code') or 'requires review'}"
            )
    return list(dict.fromkeys(reasons))


def validation_failed_for(
    rows: list[QuestionResult], integrity_findings: list[str]
) -> bool:
    """Whether this run's own validation rejected part of its output.

    A reply the pipeline could not parse, or an award that failed an integrity
    check, means the run did not validate.  The guard must see that instead of
    judging the run on aggregate marks alone.
    """

    if integrity_findings:
        return True
    return any(
        row.normalisation_anomaly == evidence.MODEL_RESPONSE_INVALID for row in rows
    )


def omitted_leaves(
    leaves: list[tuple[str, int, str | None, str]], rows: list[QuestionResult]
) -> list[str]:
    """Scoreable leaves this job wrote no row for.

    A missing row is neither a zero nor a review item: it is part of the paper
    that was never decided.  A run must not present marks as a complete paper
    while the leaves it claims to have marked do not all have a row.
    """

    present = {str(row.question_id) for row in rows}
    return sorted(str(leaf[0]) for leaf in leaves if str(leaf[0]) not in present)


def _mark_point_key(component: Any) -> str:
    """The printed mark point a reply named, without its occurrence suffix.

    A reply may name the stable reference (``M1#2``) or only the printed code
    (``M1``); both mean a mark point on the scheme's ``M1`` criterion, so the
    comparison between two examiners is made on the code they share.
    """

    raw = str(getattr(component, "reference", None) or getattr(component, "code", "") or "")
    return raw.split("#", 1)[0].strip().upper()


def _criterion_award_diff(
    first: dict[str, bool], second: dict[str, bool]
) -> list[str]:
    """The mark points two examiners awarded differently.

    Only a point **both** examiners expressed is a disagreement.  A second
    examiner that reports only the points it awarded is not contradicting the
    points it did not mention — treating silence as a contradiction would turn
    every concise second opinion into a review item, which is the opposite of
    what the second opinion is for.
    """

    return sorted(
        code
        for code in set(first) & set(second)
        if first[code] != second[code]
    )


def _retryable(row: QuestionResult) -> bool:
    """Whether a stored row is an unusable response worth another attempt.

    Only a row the engine itself recorded as unusable is retried.  A question
    that was marked, or sent to review for a reason about the student's work, is
    never re-run — that would replace a decision with a second opinion the
    teacher did not ask for.
    """

    if is_scoreable(row.processing_state):
        return False
    return row.normalisation_anomaly == evidence.MODEL_RESPONSE_INVALID


@dataclass
class PaperOutcome:
    """What one whole-paper request produced and what it left to the fallback."""

    #: Question id -> the row written for it, in the order the paper listed it.
    rows: dict[str, QuestionResult] = field(default_factory=dict)
    #: What the stage did, recorded with the run so the request is auditable even
    #: when nothing could be stored.
    detail: dict[str, Any] = field(default_factory=dict)


def _parse_blind_reply(text: str) -> tuple[str | None, str, float | None]:
    """One single-question transcription reply, normalised.

    A reply that is not an object, names an unknown evidence status or states a
    transcript that is not text is unreadable, and unreadable is recorded as
    ``ILLEGIBLE`` rather than as an empty answer.  A reader that says nothing is
    written and then transcribes something, or says work is written and returns
    nothing, has contradicted itself and is illegible too.
    """

    try:
        payload = parse_json_text(text)
        if not isinstance(payload, dict):
            raise ValueError("the transcription reply is not a JSON object")
        evidence_status = "WRITTEN"
        declared = payload.get("evidence_status")
        if declared is not None:
            if str(declared).strip().upper() not in _EVIDENCE_STATUSES:
                raise ValueError("the transcription reply's evidence_status is unknown")
            evidence_status = str(declared).strip().upper()
        raw = payload.get("transcript")
        if raw is not None and not isinstance(raw, str):
            raise ValueError("the transcription reply's transcript is not text")
        transcript = raw
        confidence: float | None = float(payload.get("confidence") or 0.0)
    except (TypeError, ValueError):
        transcript, evidence_status, confidence = None, "ILLEGIBLE", None
    if evidence_status == "ABSENT" and (transcript or "").strip():
        evidence_status = "ILLEGIBLE"
    if evidence_status == "WRITTEN" and not (transcript or "").strip():
        evidence_status = "ILLEGIBLE"
    return transcript, evidence_status, confidence


def _select_transcription_pages(
    question_id: str,
    *,
    pages: list[DocumentPage],
    mapped: dict[str, list[str]],
    citations: dict[str, list[str]],
    owners: dict[str, set[str]],
    page_limit: int,
) -> transcription.PageSelection:
    """Resolve one question's pages, refusing a cap the request cannot carry.

    Configuration validation already rejects a configured limit above the
    request ceiling; a deployment that bypassed it must still not be served by
    silently dropping pages, so the question is recorded as unavailable.
    """

    request_cap = transcription.TRANSCRIPTION_REQUEST_MAX_PAGES
    if page_limit > request_cap:
        return transcription.PageSelection(
            page_ids=(),
            page_indices=(),
            source=transcription.PAGE_SOURCE_UNAVAILABLE,
            reason=f"CONFIGURATION_EXCEEDS_REQUEST_CAP:{page_limit}>{request_cap}",
        )
    return transcription.resolve_transcription_pages(
        question_id,
        pages=pages,
        mapped=mapped,
        citations=citations,
        owners=owners,
        max_pages=page_limit,
    )


@dataclass(frozen=True, slots=True)
class _BlindReading:
    """One question's reading, and the provenance of the request that took it.

    ``batch`` names the other questions that were read in the same request and is
    empty for a single-question reading, so the verdict records how the reading
    was bought and a shared request can never look like a decision of its own.
    """

    transcript: str | None
    evidence_status: str
    confidence: float | None
    model: str | None
    usage_id: uuid.UUID | None
    raw_text: str
    prompt_version: str | None
    images: dict[str, object] = field(default_factory=dict)
    batch: tuple[str, ...] = ()


@dataclass
class _MarkingRun:
    """The state one execution needs, passed explicitly (the pipeline is shared)."""

    session: Session
    #: The claimed job, or a read-only snapshot of it on a parallel worker, where
    #: touching the orchestrating thread's ORM entity would not be safe.
    job: CorrectionJob | SimpleNamespace
    settings: Settings
    structure: BlueprintStructure
    criteria_by_question: dict[str, list[Any]]
    readable: list[DocumentPage]
    calls: ProviderCallService
    storage: Storage
    quality: list[str]
    engine_version: str
    policy: sampling.ReviewPolicy
    #: A pinned marking prompt version for a controlled experiment; ``None`` uses
    #: the newest manifest version.
    marking_prompt_version: int | None = None
    #: How this paper is marked: one request per question or one for the paper.
    marking_mode: str = MODE_PER_QUESTION
    #: The page limit a request in this mode carries, for truncation messages.
    page_cap: int = MAX_PAGES_PER_QUESTION
    #: The identity of the prompt that produced the most recent reply.
    prompt_version: str | None = None
    #: Every prompt identity this execution called, in order.
    prompt_versions: list[str] = field(default_factory=list)
    integrity_findings: list[str] = field(default_factory=list)
    scheme_findings: list[str] = field(default_factory=list)
    coverage_messages: list[str] = field(default_factory=list)
    #: Coverage findings about specific decisions.  A finding scoped to one
    #: question flags that row and no other; the paper-scoped list above never
    #: reaches a row, because it is a fact about the submission, not about any
    #: answer in it.
    question_coverage: dict[str, tuple[str, ...]] = field(default_factory=dict)
    leaf_by_question: dict[str, tuple[str, int, str | None, str]] = field(default_factory=dict)
    #: Page numbers of the original student documents, for evidence attribution.
    page_index: provenance.PageIndex = field(default_factory=provenance.PageIndex)
    #: The models that answered this run's marking requests.  A transcription
    #: from one of these verifies the prompt, not the reading.
    marking_models: set[str] = field(default_factory=set)
    #: The encoded form of each page, once per execution: the same page is read
    #: for several questions and re-encoding it is work nobody pays for.
    page_image_cache: page_images.EncodedPageCache = field(
        default_factory=page_images.EncodedPageCache
    )
    #: The rendered bytes of each page, so a page set shared by several readings
    #: is read from storage once rather than once per question.
    page_bytes: dict[str, bytes] = field(default_factory=dict)
    #: Durable request allowances.  Marking and verification are separate
    #: operations, so a checker can never consume a marking model's only slot and
    #: a restart continues the allowance instead of opening a fresh one.
    marking_budget_id: uuid.UUID | None = None
    verification_budget_id: uuid.UUID | None = None
    #: The planned verification tasks, before any request was bought.
    verification_manifest_detail: dict[str, Any] = field(default_factory=dict)

    # -- helpers ---------------------------------------------------------
    def assert_marking_prompt_stable(self, rows: list[QuestionResult]) -> None:
        """Refuse to add marks from a different prompt than the job already used.

        A retry is a continuation, not a new experiment.  If an operator changes
        the prompt pin (or a new version is released) while a job has stored
        marks, resuming would put two prompt versions in one job and make every
        downstream comparison ambiguous.  The job fails closed instead.
        """

        if not rows:
            return
        allowed = self._allowed_marking_prompts()
        recorded = {str(row.prompt_version) for row in rows}
        unexpected = sorted(version for version in recorded if version not in allowed)
        if unexpected:
            raise AppError(
                ErrorCode.CONFIGURATION_ERROR,
                "This job already contains marks from a different marking prompt "
                "version; refusing to mix prompt versions in one job.",
                details={"expected": sorted(allowed), "found": unexpected},
            )

    def assert_marking_mode_stable(self, rows: list[QuestionResult]) -> None:
        """Refuse to continue a paper in a mode its marks were not produced in.

        The mode is fixed on a job's first marking execution.  A deployment that
        changes ``marking_mode`` afterwards applies it to new jobs; a job that
        already carries rows keeps its recorded mode, and a resumed execution
        that disagrees with those rows fails closed rather than mixing request
        shapes in one paper.
        """

        recorded = {row.response_source for row in rows if row.response_source}
        # ``PER_QUESTION`` is the shape of an individual per-question request, not
        # a second job mode: a whole-paper fallback and every in-run recovery use
        # it while the job keeps its selected mode.  Any other recorded source is
        # a real mode mismatch and still fails closed.
        unexpected = recorded - {self.marking_mode, MODE_PER_QUESTION}
        if unexpected:
            raise AppError(
                ErrorCode.CONFIGURATION_ERROR,
                "This job's marks were produced in a different marking mode; "
                "refusing to continue the paper in another one.",
                details={
                    "job_mode": self.marking_mode,
                    "recorded": sorted(recorded),
                },
            )

    def _allowed_marking_prompts(self) -> set[str]:
        """The marking identities a job may legitimately contain.

        Two assets mark a paper: the per-question prompt and the whole-paper
        prompt.  A job that uses both is normal — the second only ever fills in
        questions the first could not answer — so the stability check compares
        against the set rather than a single expected identity.
        """

        allowed: set[str] = set()
        for prompt_id in (PROMPT_MARKING, PROMPT_MARKING_WHOLE_PAPER):
            pinned = self.marking_prompt_version if prompt_id == PROMPT_MARKING else None
            try:
                asset = self.calls.registry.load(prompt_id, pinned)
            except (AppError, ValueError):
                # A deployment whose manifest predates the whole-paper asset may
                # still resume a per-question job; the missing identity simply
                # cannot appear in its rows.
                continue
            allowed.add(f"{prompt_id}:v{asset.version}")
        return allowed

    def assert_prompt_versions_stable(self, rows: list[QuestionResult]) -> None:
        """Refuse to resume a job whose provider calls used other prompt versions.

        The marking rows carry their version, but double-check and transcription
        verdicts do not.  The append-only usage ledger does: every provider call
        names the prompt version it used.  Comparing those versions with the ones
        this execution would load catches a release (or a pin change) between
        attempts, so no job can silently mix prompt generations.
        """

        self.assert_marking_prompt_stable(rows)
        used = self.session.execute(
            select(PromptVersion.prompt_id, PromptVersion.version)
            .join(ProviderUsage, ProviderUsage.prompt_version_id == PromptVersion.id)
            .where(ProviderUsage.job_id == self.job.id)
            .distinct()
        ).all()
        mismatches: dict[str, dict[str, int]] = {}
        for prompt_id, version in used:
            pinned = self.marking_prompt_version if prompt_id == PROMPT_MARKING else None
            expected = self.calls.registry.load(prompt_id, pinned).version
            if int(version) != expected:
                mismatches[prompt_id] = {"expected": expected, "found": int(version)}
        if mismatches:
            raise AppError(
                ErrorCode.CONFIGURATION_ERROR,
                "This job already used a different prompt version; refusing to mix "
                "prompt generations in one job.",
                details={"prompts": mismatches},
            )

    def _mapped_pages(self, question_id: str) -> list[DocumentPage] | None:
        """The pages explicitly mapped to this question, or ``None`` when none are.

        ``None`` is not the same as an empty list: it means the approved mapping
        says nothing about this question, so the request falls back to the whole
        script and may be truncated.  ``withheld_pages`` reports that.
        """

        tenant_id = self.job.tenant_id
        document_ids = {
            document.id
            for document in DocumentRepository(self.session).list_for_submission(
                tenant_id, self.job.submission_id
            )
        }
        if not document_ids:
            return None
        mapped = set(
            self.session.scalars(
                select(PageQuestionMapping.page_id).where(
                    PageQuestionMapping.tenant_id == tenant_id,
                    PageQuestionMapping.document_id.in_(document_ids),
                    PageQuestionMapping.blueprint_version_id == self.job.blueprint_version_id,
                    PageQuestionMapping.question_id == question_id,
                )
            )
        )
        if not mapped:
            return None
        selected = [page for page in self.readable if page.id in mapped]
        return selected or None

    def _question_pages(self, question_id: str) -> list[DocumentPage]:
        mapped = self._mapped_pages(question_id)
        return mapped if mapped is not None else self.readable

    def withheld_pages(self, question_id: str, *, cap: int | None = None) -> int:
        """How many of this question's pages its request cannot carry.

        A request is capped at ``MAX_PAGES_PER_QUESTION``.  When the pages this
        question needs — its mapped pages, or the whole script when the mapping
        says nothing about it — exceed that cap, the model reads a partial script,
        which is exactly how an answer that is present gets recorded as absent.
        The award is kept as evidence, but it is never presented without a person.
        """

        limit = MAX_PAGES_PER_QUESTION if cap is None else cap
        return max(0, len(self._question_pages(question_id)) - limit)

    def _dependency_context(self, leaf: tuple[str, int, str | None, str]) -> str:
        """The stored decisions of the earlier parts of the same question.

        A later sub-question can carry method marks that follow through from an
        earlier part.  Blocking its dispatch until the earlier part is stored
        keeps the order; this block is what makes the order useful.  Only the
        student's own answer and working are quoted beside the award — the
        earlier part's criteria are not, because this question is marked
        against its own.
        """

        question_id, _max_marks, _answer_type, parent_id = leaf
        if not parent_id or question_id == parent_id:
            return ""
        earlier: list[str] = []
        for question in self.structure.questions:
            if question.question_id != parent_id:
                continue
            for sub in question.subquestions:
                if sub.excluded:
                    continue
                if sub.question_id == question_id:
                    break
                earlier.append(sub.question_id)
            break
        if not earlier:
            return ""
        stored = {
            row.question_id: row
            for row in self.session.scalars(
                select(QuestionResult).where(
                    QuestionResult.job_id == self.job.id,
                    QuestionResult.question_id.in_(earlier),
                )
            )
        }
        lines: list[str] = []
        for earlier_id in earlier:
            row = stored.get(earlier_id)
            if row is None or not is_scoreable(row.processing_state):
                continue
            lines.append(
                f"- Part {earlier_id}: {row.awarded_marks} of {row.max_marks}."
            )
            if (row.student_answer or "").strip():
                lines.append(f"  Student answer: {row.student_answer.strip()[:400]}")
            if (row.working_summary or "").strip():
                lines.append(f"  Working: {row.working_summary.strip()[:400]}")
        if not lines:
            return ""
        return (
            "Earlier parts of this question are already marked. Later parts may "
            "carry method marks that follow through from that work; use it as "
            "context for this part, and do not re-award the earlier part's marks "
            "here.\n" + "\n".join(lines)
        )

    def _blueprint_question(
        self, parent_id: str, question_id: str
    ) -> BlueprintQuestion | None:
        for question in self.structure.questions:
            if question.question_id == question_id:
                return question
            if question.question_id == parent_id:
                for sub in question.subquestions:
                    if sub.question_id == question_id:
                        return BlueprintQuestion(
                            question_id=sub.question_id,
                            label=sub.label,
                            max_marks=sub.max_marks,
                            answer_type=sub.answer_type,
                            special_instructions=sub.special_instructions,
                            criteria_refs=sub.criteria_refs,
                        )
        return None

    # -- model call ------------------------------------------------------
    def _inputs(
        self,
        leaf: tuple[str, int, str | None, str],
        *,
        include_dependencies: bool = False,
    ) -> tuple[LLMInput, ...]:
        """The question, its pages, its criteria and, for marking, earlier parts.

        ``include_dependencies`` is true only for the primary marking request.
        A blind reader and the independent examiner must not be told what the
        first pass decided, and an earlier part's award would anchor them.
        """

        question_id, max_marks, answer_type, parent_id = leaf
        question_pages = self._question_pages(question_id)
        blueprint_question = self._blueprint_question(parent_id, question_id)
        inputs: list[LLMInput] = [
            LLMInput.text_part(
                _question_context(question_id, max_marks, answer_type, blueprint_question)
            )
        ]
        inputs.extend(self._page_inputs(question_pages))

        if include_dependencies:
            earlier = self._dependency_context(leaf)
            if earlier:
                inputs.append(LLMInput.text_part(earlier))

        described = _criterion_lines(self.criteria_by_question.get(question_id) or [])
        if described:
            inputs.append(
                LLMInput.text_part(
                    "Mark scheme criteria for this question. Each line starts with "
                    "the mark point's reference (for example M1#2): that reference, "
                    "not the bare code, identifies the mark point.\n"
                    + "\n".join(described)
                )
            )
        return tuple(inputs)

    def _page_inputs(
        self, pages: list[DocumentPage], *, cap: int | None = None
    ) -> tuple[LLMInput, ...]:
        """The page images, each labelled with the page's own number.

        An image on its own carries no identity: a model shown eight images
        cannot say which one it read, so every quotation it returns is
        unlocatable.  The label states the page's number in the original student
        document, which is what the stored evidence is resolved against — not
        the position of the image inside this request.
        """

        inputs: list[LLMInput] = []
        limit = MAX_PAGES_PER_QUESTION if cap is None else cap
        shown = pages[:limit]
        for page in shown:
            try:
                image = self.storage.read(page.storage_key)
            except StorageError as error:
                raise AppError(
                    ErrorCode.SERVICE_NOT_READY,
                    f"A rendered page is missing from storage (page {page.page_index}).",
                ) from error
            inputs.append(
                LLMInput.text_part(
                    f"Page {page.page_index} of {len(shown)} supplied. This is the "
                    "page's number in the student's own document; cite it as the "
                    "component's page."
                )
            )
            inputs.append(LLMInput.image_part(image, "image/png"))
        return tuple(inputs)

    def _transcription_inputs(
        self, leaf: tuple[str, int, str | None, str], *, pages: list[DocumentPage]
    ) -> tuple[tuple[LLMInput, ...], dict[str, object]]:
        """Pages and the question only — no marks, scheme, award or expected answer.

        The header is built by ``transcription.blind_question_context``, which is
        an allowlist of question id and answer type rather than the marking header
        with fields removed: ``_question_context`` prints maximum marks, special
        instructions and scheme references, and none of that may reach a second
        reader of the page.  The pages are passed in explicitly by the caller, so
        this request can never fall back to the whole script.

        The page set is carried whole: the cap is the number of pages supplied, so
        the builder cannot thin a request the caller decided to send.  A set over
        the request ceiling is refused here rather than silently truncated, which
        is what makes ``TRANSCRIPTION_REQUEST_MAX_PAGES`` true rather than
        advisory, and the rendered pages are re-encoded to fit the request's
        image budget rather than refused, always with every page still present.
        """

        question_id, _max_marks, answer_type, _parent_id = leaf
        ceiling = transcription.TRANSCRIPTION_REQUEST_MAX_PAGES
        if len(pages) > ceiling:
            raise AppError(
                ErrorCode.CONFIGURATION_ERROR,
                "A transcription request cannot carry this many pages; the "
                "question must be reported as unavailable instead of being sent "
                "a truncated script.",
                details={"pages": len(pages), "max_pages": ceiling},
            )
        fitted = self._fitted_pages(pages)
        parts: list[LLMInput] = [
            LLMInput.text_part(
                transcription.blind_question_context(question_id, answer_type)
            )
        ]
        for page, image in zip(pages, fitted.images, strict=True):
            parts.append(
                LLMInput.text_part(
                    f"Page {page.page_index} of {len(pages)} supplied. This is the "
                    "page's number in the student's own document; cite it as the "
                    "component's page."
                )
            )
            parts.append(LLMInput.image_part(image, fitted.mime))
        return tuple(parts), fitted.describe()

    def _page_image(self, page: DocumentPage) -> bytes:
        """One rendered page, read from storage at most once per execution."""

        cached = self.page_bytes.get(page.storage_key)
        if cached is not None:
            return cached
        try:
            data = self.storage.read(page.storage_key)
        except StorageError as error:
            raise AppError(
                ErrorCode.SERVICE_NOT_READY,
                f"A rendered page is missing from storage (page {page.page_index}).",
            ) from error
        self.page_bytes[page.storage_key] = data
        return data

    def _fitted_pages(self, pages: list[DocumentPage]) -> page_images.FittedImages:
        """Every page of one request, encoded to fit the image budget.

        The rendered bytes are read once per page per execution and the JPEG
        encode is memoised, so two questions answered on the same page encode and
        transmit it once.  A set that cannot be made to fit raises, and the caller
        records that question as unavailable: no page is ever dropped.
        """

        try:
            return page_images.fit_page_images(
                [self._page_image(page) for page in pages],
                budget_bytes=int(self.settings.marking.transcription_max_image_bytes),
                keys=[page.storage_key for page in pages],
                cache=self.page_image_cache,
            )
        except page_images.ImageBudgetError as error:
            raise AppError(
                ErrorCode.CONFIGURATION_ERROR,
                "The pages of this reading cannot be sent within the image "
                f"budget: {error}",
                details={
                    "reason": "IMAGE_BUDGET",
                    "pages": [page.page_index for page in pages],
                    "budget_bytes": int(
                        self.settings.marking.transcription_max_image_bytes
                    ),
                },
            ) from error

    def _transcription_batch_inputs(
        self, questions: list[tuple[str, str | None]], *, pages: list[DocumentPage]
    ) -> tuple[tuple[LLMInput, ...], dict[str, object]]:
        """One page set carrying several blind questions, and no marks anywhere.

        Each question's header comes from the same allowlist the single reading
        uses, so a shared request cannot tell the reader anything a single request
        would not: no maximum marks, no scheme reference, no expected answer and no
        earlier reading.  The page set is carried whole, and a set above the
        request ceiling is refused rather than truncated.
        """

        ceiling = transcription.TRANSCRIPTION_REQUEST_MAX_PAGES
        if len(pages) > ceiling:
            raise AppError(
                ErrorCode.CONFIGURATION_ERROR,
                "A transcription request cannot carry this many pages; the "
                "question must be reported as unavailable instead of being sent "
                "a truncated script.",
                details={"pages": len(pages), "max_pages": ceiling},
            )
        fitted = self._fitted_pages(pages)
        parts: list[LLMInput] = [
            LLMInput.text_part(
                "These questions were answered on the supplied pages. Read each "
                "one from its own writing and return one entry per question."
            )
        ]
        for question_id, answer_type in questions:
            parts.append(
                LLMInput.text_part(
                    transcription.blind_question_context(question_id, answer_type)
                )
            )
        for page, image in zip(pages, fitted.images, strict=True):
            parts.append(
                LLMInput.text_part(
                    f"Page {page.page_index} of {len(pages)} supplied. This is the "
                    "page's number in the student's own document; cite it as the "
                    "component's page."
                )
            )
            parts.append(LLMInput.image_part(image, fitted.mime))
        return tuple(parts), fitted.describe()

    def _adjudication_inputs(
        self,
        leaf: tuple[str, int, str | None, str],
        *,
        claims: list[criterion_adjudication.CriterionClaim],
        pages: list[DocumentPage],
        region: tuple[DocumentPage, dict[str, Any]] | None = None,
    ) -> tuple[tuple[LLMInput, ...], dict[str, Any]]:
        """The original pages, the criteria and the claim — never the transcript.

        The marking pass's *reading* is what this stage exists to test, so its
        transcription is not sent: only its award and the script text it quotes
        as justification, explicitly labelled as claims.  The whole page is
        always sent.  A cited region may be added as a zoom, but the page stays
        authoritative, so a wrong box or an answer written elsewhere cannot hide
        the writing under test.
        """

        question_id, _max_marks, answer_type, _parent_id = leaf
        ceiling = transcription.TRANSCRIPTION_REQUEST_MAX_PAGES
        if len(pages) > ceiling:
            raise AppError(
                ErrorCode.CONFIGURATION_ERROR,
                "A criterion request cannot carry this many pages; the question "
                "must be recorded as unverified instead of being sent a "
                "truncated script.",
                details={"pages": len(pages), "max_pages": ceiling},
            )
        fitted = self._fitted_pages(pages)
        note: str | None = None
        crop_meta: dict[str, Any] | None = None
        if region is not None:
            page, bbox = region
            note = criterion_adjudication.region_note(page.page_index, bbox)
        parts: list[LLMInput] = [
            LLMInput.text_part(criterion_adjudication.instructions()),
            LLMInput.text_part(
                criterion_adjudication.task_text(
                    question_id=question_id,
                    answer_type=answer_type,
                    claims=claims,
                    region_note=note,
                )
            ),
        ]
        for page, image in zip(pages, fitted.images, strict=True):
            parts.append(
                LLMInput.text_part(
                    f"Page {page.page_index} of {len(pages)} supplied. This is the "
                    "page's number in the student's own document; cite it as the "
                    "page you read."
                )
            )
            parts.append(LLMInput.image_part(image, fitted.mime))
        if region is not None and self.settings.marking.criterion_adjudication_region_zoom:
            page, bbox = region
            zoom = criterion_adjudication.crop_region(self._page_image(page), bbox)
            if zoom is not None:
                parts.append(
                    LLMInput.text_part(
                        f"Zoom of the region the marking pass cited on page "
                        f"{page.page_index}. It may be the wrong region; the full "
                        "page above is authoritative."
                    )
                )
                parts.append(LLMInput.image_part(zoom, "image/jpeg"))
                crop_meta = {"page": page.page_index, "bbox": dict(bbox)}
        meta = {**fitted.describe(), "zoom": crop_meta}
        return tuple(parts), meta

    def _prompt_identity(self, call: Any, prompt_id: str) -> str:
        """The identity of the prompt that actually answered, not the newest one."""

        version = getattr(getattr(call, "prompt", None), "version", None)
        return f"{prompt_id}:v{version}" if version is not None else prompt_id

    def read_blind(
        self, leaf: tuple[str, int, str | None, str], *, pages: list[DocumentPage]
    ) -> _BlindReading:
        """One question, one request: the reading this engine has always bought."""

        inputs, images = self._transcription_inputs(leaf, pages=pages)
        call = self.call_model(
            leaf,
            prompt_id=PROMPT_TRANSCRIPTION,
            purpose="transcription",
            inputs=inputs,
            response_schema=TRANSCRIPTION_RESPONSE_SCHEMA,
            max_output_tokens=2048,
        )
        transcript, evidence_status, confidence = _parse_blind_reply(call.response.text)
        return _BlindReading(
            transcript=transcript,
            evidence_status=evidence_status,
            confidence=confidence,
            model=call.response.model,
            usage_id=call.usage_id,
            raw_text=call.response.text,
            prompt_version=self._prompt_identity(call, PROMPT_TRANSCRIPTION),
            images=images,
        )

    def read_blind_batch(
        self, batch: transcription_batch.ReadingBatch, *, pages: list[DocumentPage]
    ) -> tuple[dict[str, _BlindReading], transcription_batch.BatchReply]:
        """One request for every question answered on this page set.

        The reply is accepted one question at a time by
        ``transcription_batch.parse_batch_reply``.  A question it did not cover is
        absent from the returned mapping, and the caller buys that question its own
        request: one bad entry costs one request, never the group.
        """

        questions: list[tuple[str, str | None]] = []
        for question_id in batch.question_ids:
            leaf = self.leaf_by_question.get(question_id)
            questions.append((question_id, leaf[2] if leaf else None))
        inputs, images = self._transcription_batch_inputs(questions, pages=pages)
        call = self.call_model(
            (batch.question_ids[0], 0, None, batch.question_ids[0]),
            prompt_id=PROMPT_TRANSCRIPTION_BATCH,
            purpose="transcription",
            inputs=inputs,
            response_schema=TRANSCRIPTION_BATCH_RESPONSE_SCHEMA,
            max_output_tokens=min(8192, 1024 + 768 * len(batch.question_ids)),
        )
        try:
            payload: object = parse_json_text(call.response.text)
        except ValueError:
            payload = None
        reply = transcription_batch.parse_batch_reply(
            payload, expected=batch.question_ids
        )
        prompt_version = self._prompt_identity(call, PROMPT_TRANSCRIPTION_BATCH)
        readings = {
            question_id: _BlindReading(
                transcript=reading.transcript,
                evidence_status=reading.evidence_status,
                confidence=reading.confidence,
                model=call.response.model,
                usage_id=call.usage_id,
                raw_text=call.response.text,
                prompt_version=prompt_version,
                images=images,
                batch=batch.question_ids,
            )
            for question_id, reading in reply.readings.items()
        }
        return readings, reply

    def _transcription_page_maps(
        self, rows: list[QuestionResult]
    ) -> tuple[dict[str, list[str]], dict[str, list[str]], dict[str, set[str]]]:
        """Which pages each question is mapped to, and which pages it cited.

        Two *sources of evidence*, not two independent sources: a mapping was
        approved before this run, while a citation is the marking pass naming the
        page it read.  A citation can be the only attribution a paper has, and it
        is useful — but it is the attribution of the very reading under test, so
        it can never make page selection independent of that reading.
        ``owners`` says which question claims a page, so a continuation page is
        only ever added when nobody else claims it.  Page ids are strings and
        ordering is the document's own page order.
        """

        position = {str(page.id): page.page_index for page in self.readable}

        def ordered(page_ids: Any) -> list[str]:
            return sorted(
                {str(page_id) for page_id in page_ids if page_id},
                key=lambda page_id: position.get(page_id, -1),
            )

        tenant_id = self.job.tenant_id
        document_ids = {
            document.id
            for document in DocumentRepository(self.session).list_for_submission(
                tenant_id, self.job.submission_id
            )
        }
        mapped: dict[str, list[str]] = {}
        if document_ids:
            for mapping in self.session.scalars(
                select(PageQuestionMapping).where(
                    PageQuestionMapping.tenant_id == tenant_id,
                    PageQuestionMapping.document_id.in_(document_ids),
                    PageQuestionMapping.blueprint_version_id == self.job.blueprint_version_id,
                )
            ):
                mapped.setdefault(str(mapping.question_id), []).append(
                    str(mapping.page_id)
                )
        cited: dict[str, list[str]] = {}
        row_ids = [row.id for row in rows]
        if row_ids:
            for item in self.session.scalars(
                select(MarkingEvidence).where(
                    MarkingEvidence.question_result_id.in_(row_ids),
                    MarkingEvidence.page_id.is_not(None),
                )
            ):
                owner = next(
                    (row for row in rows if row.id == item.question_result_id), None
                )
                if owner is not None:
                    cited.setdefault(str(owner.question_id), []).append(
                        str(item.page_id)
                    )
        mapped = {question_id: ordered(ids) for question_id, ids in mapped.items()}
        cited = {question_id: ordered(ids) for question_id, ids in cited.items()}
        owners: dict[str, set[str]] = {}
        for source in (mapped, cited):
            for question_id, page_ids in source.items():
                for page_id in page_ids:
                    owners.setdefault(page_id, set()).add(question_id)
        return mapped, cited, owners

    def marking_model_identities(
        self, rows: list[QuestionResult]
    ) -> tuple[set[str], dict[str, str]]:
        """Every model that actually answered a marking request for this job.

        Three sources, because a job is not one execution and a paper is not one
        model:

        * the models that answered in this execution (in memory);
        * the model persisted on the job, which is what a resumed execution sees;
        * the append-only usage ledger, which records the model of every attempt —
          the only source that still knows about a provider fallback that happened
          before a resume.

        A double check re-marks the question with another model, so its model is
        included too: a ``blind`` reading answered by the model that gave the
        second opinion is not a third reader.  The second return value is the model
        that produced each question's *accepted* marking reply, taken from that
        row's own usage record; an attempt that failed is never reported as the
        reader.
        """

        models = set(
            transcription.marking_model_set(
                self.marking_models,
                [self.job.primary_model] if self.job.primary_model else [],
            )
        )
        ledger = list(
            self.session.scalars(
                select(ProviderUsage.model).where(
                    ProviderUsage.job_id == self.job.id,
                    ProviderUsage.purpose.in_(("marking", "double_check")),
                    ProviderUsage.success.is_(True),
                )
            )
        )
        models.update(transcription.marking_model_set(ledger))

        by_question: dict[str, str] = {}
        usage_ids = {
            row.provider_usage_id: row.question_id
            for row in rows
            if row.provider_usage_id is not None
        }
        if usage_ids:
            for usage_id, model in self.session.execute(
                select(ProviderUsage.id, ProviderUsage.model).where(
                    ProviderUsage.id.in_(set(usage_ids))
                )
            ):
                reader = str(model or "").strip()
                if reader:
                    by_question[usage_ids[usage_id]] = reader
        return models, by_question

    def call_model(
        self,
        leaf: tuple[str, int, str | None, str],
        *,
        prompt_id: str,
        purpose: str,
        inputs: tuple[LLMInput, ...] | None = None,
        response_schema: dict | None = None,
        max_output_tokens: int = 8192,
    ):
        """One audited provider call for this question.

        A provider outage becomes ``RetryablePipelineError`` so the runner parks
        the job; a refusal the provider would repeat is raised unchanged.

        A marking request names its model explicitly, so the call has one
        entry and no fallback.  The second opinion and the blind transcription
        keep their own review role and are not marking requests.
        """

        try:
            call = self.calls.call(
                tenant_id=self.job.tenant_id,
                purpose=purpose,
                prompt_id=prompt_id,
                inputs=(
                    inputs
                    if inputs is not None
                    else self._inputs(
                        leaf, include_dependencies=purpose == "marking"
                    )
                ),
                job_id=self.job.id,
                prompt_version=(
                    self.marking_prompt_version if prompt_id == PROMPT_MARKING else None
                ),
                response_schema=response_schema or MARKING_RESPONSE_SCHEMA,
                max_output_tokens=max_output_tokens,
                model=(
                    self._marking_model() if purpose == "marking" else None
                ),
                # Reserving against the durable operation means one ceiling
                # covers the whole job, not one worker call.
                budget_id=(
                    self.marking_budget_id
                    if purpose == "marking"
                    else self.verification_budget_id
                ),
            )
        except AppError as error:
            if error.code in _RETRYABLE:
                raise RetryablePipelineError(str(error)) from error
            raise
        if purpose == "marking":
            self._remember_marking_model(call)
        # The identity of the prompt that actually answered, not the one this
        # class last used: a whole-paper row and a fallback row in one job must
        # each name their own source.
        version = getattr(getattr(call, "prompt", None), "version", None)
        if version is not None:
            identity = f"{prompt_id}:v{version}"
            self.prompt_version = identity
            if identity not in self.prompt_versions:
                self.prompt_versions.append(identity)
        return call

    # -- one question ----------------------------------------------------
    def _marking_model(self) -> str:
        """The model this paper was *assigned* to, where the route starts.

        The assignment is recorded on the job before the first paid request, so a
        resumed job keeps the model it was created for.  With no recorded
        assignment the configured default (the highest priority primary) applies,
        and it is stamped here so the audit has one.

        This is the start of the walk, not its only entry: a recoverable provider
        failure moves on through the declared route, and the model that actually
        answers is what ``_remember_marking_model`` records.
        """

        assigned = (getattr(self.job, "primary_model", None) or "").strip()
        candidate = assigned or PRODUCTION_MARKING_MODEL
        if not is_primary_marking_model(candidate):
            raise AppError(
                ErrorCode.CONFIGURATION_ERROR,
                f"This paper is assigned to {candidate!r}, which is not a "
                "verified primary marking model. Nothing was sent to the "
                "provider.",
                details={
                    "assigned_model": candidate,
                    "assignable_models": list(PRIMARY_MARKING_MODELS),
                },
            )
        if not assigned:
            self.job.primary_model = candidate
        return candidate

    def _remember_marking_model(self, call: Any) -> None:
        """Record which model actually read this paper's script.

        The answering model is not always the assigned one: a recoverable provider
        failure walks the marking route, and a later entry can answer.  Every
        answering model is accumulated in ``marking_models`` so the blind
        transcription can tell whether its reading is genuinely independent of
        the marking, and the append-only usage ledger records the same fact for a
        resumed job.

        The job's ``primary_model`` is the *assignment* and is deliberately not
        overwritten by a fallback: it is what the job was created for, and a
        resumed operation starts the walk there again.  Which model actually
        answered is read from the usage rows, which is the only source that stays
        true across a resume.

        A reply from a model outside the route, or from one *before* the
        assignment, is a provider or configuration contradiction and is refused
        rather than attributed.
        """

        model = (getattr(call.response, "model", None) or "").strip()
        if not model:
            return
        assigned = (getattr(self.job, "primary_model", None) or "").strip()
        route = list(MARKING_MODELS)
        if model not in route:
            raise AppError(
                ErrorCode.CONFIGURATION_ERROR,
                f"A marking request for this paper was answered by {model!r}, "
                "which is not on the marking route. Nothing from that reply was "
                "stored.",
                details={"answered_by": model, "marking_route": route},
            )
        if assigned in route and route.index(model) < route.index(assigned):
            raise AppError(
                ErrorCode.CONFIGURATION_ERROR,
                f"A marking request for this paper was answered by {model!r}, "
                f"which is earlier on the marking route than the paper's "
                f"assignment {assigned!r}. Nothing from that reply was stored.",
                details={
                    "answered_by": model,
                    "assigned_model": assigned,
                    "marking_route": route,
                },
            )
        self.marking_models.add(model)
        # A fallback is a real, recorded fact about this call.  It is surfaced
        # rather than silently accepted: the attempt is in the ledger, and this
        # log line names the group so an operator reading the worker log sees the
        # tier that answered.
        if assigned and model != assigned:
            logger.info(
                "marking fallback answered job %s: %s (%s) after assignment %s",
                getattr(self.job, "id", None),
                model,
                marking_group(model) or "UNKNOWN",
                assigned,
            )

    def mark(
        self,
        leaf: tuple[str, int, str | None, str],
        *,
        existing: QuestionResult | None = None,
        source: str = MODE_PER_QUESTION,
    ) -> tuple[QuestionResult | None, str | None]:
        """Mark one leaf; return the row and, when the reply was unusable, why."""

        call = self.call_model(leaf, prompt_id=PROMPT_MARKING, purpose="marking")
        return self.accept(leaf=leaf, call=call, existing=existing, source=source)

    def accept(
        self,
        *,
        leaf: tuple[str, int, str | None, str],
        call: Any,
        existing: QuestionResult | None,
        source: str,
        prompt_version: str | None = None,
    ) -> tuple[QuestionResult | None, str | None]:
        """Parse, validate and persist one paid marking reply.

        Kept separate from ``mark`` so parallel correction can obtain the reply
        on a worker thread and run exactly this single-threaded acceptance on the
        orchestrating thread: one parsed reply, one row, no shared transaction.
        An unusable reply is still a stored, reviewable row, never a zero.
        """

        question_id = leaf[0]
        self._remember_marking_model(call)
        if prompt_version:
            self.prompt_version = prompt_version
            if prompt_version not in self.prompt_versions:
                self.prompt_versions.append(prompt_version)

        captured = evidence.capture_raw_response(call.response.text)
        try:
            mark = parse_question_mark(call.response.text, question_id=question_id)
        except MarkingResponseInvalid as error:
            row = self._persist_invalid(
                question_id,
                leaf[1],
                str(error),
                captured=captured,
                existing=existing,
                usage_id=call.usage_id,
                source=source,
            )
            return row, str(error)

        row = self._persist_mark(
            mark,
            captured=captured,
            max_marks=leaf[1],
            existing=existing,
            withheld_pages=self.withheld_pages(question_id),
            usage_id=call.usage_id,
            source=source,
        )
        return row, None

    def replica(self, session: Session, calls: ProviderCallService) -> _MarkingRun:
        """A worker thread's own view of this run's immutable context.

        Only the session and call service differ, so the provider call writes its
        usage row on the worker's connection.  The accumulators start empty and
        the job is a read-only snapshot: a worker must not mutate the findings or
        the ORM entity the orchestrating thread owns.
        """

        # Every job field the request path reads, because inputs are now built
        # on the worker thread (dependent context must see the stored earlier
        # part).  The snapshot is why no worker touches the orchestrating
        # thread's ORM entity.
        snapshot = SimpleNamespace(
            id=self.job.id,
            tenant_id=self.job.tenant_id,
            submission_id=self.job.submission_id,
            blueprint_version_id=self.job.blueprint_version_id,
            scheme_version_id=self.job.scheme_version_id,
            primary_model=self.job.primary_model,
        )
        return _MarkingRun(
            session=session,
            job=snapshot,
            settings=self.settings,
            structure=self.structure,
            criteria_by_question=self.criteria_by_question,
            readable=self.readable,
            calls=calls,
            storage=self.storage,
            quality=self.quality,
            engine_version=self.engine_version,
            policy=self.policy,
            marking_prompt_version=self.marking_prompt_version,
            marking_mode=self.marking_mode,
            page_cap=self.page_cap,
            leaf_by_question=self.leaf_by_question,
            page_index=self.page_index,
            # A parallel worker spends against the same durable allowance, so it
            # must reserve the same rows rather than get a private count.
            marking_budget_id=self.marking_budget_id,
            verification_budget_id=self.verification_budget_id,
        )

    # -- one paper -------------------------------------------------------
    def _paper_context(self, leaves: list[tuple[str, int, str | None, str]]) -> str:
        """Every question of the paper, with its marks and its scheme criteria.

        The paper request carries the whole script, so it must also carry the
        whole scheme.  Asking for 39 awards while naming one question's criteria
        would invite the model to invent the other 38.
        """

        lines = [
            "This request carries one complete student paper.",
            f"Questions to mark: {len(leaves)}",
            "Mark every question listed below and return every one of them, in "
            "this order.",
            "",
        ]
        for question_id, max_marks, answer_type, parent_id in leaves:
            blueprint_question = self._blueprint_question(parent_id, question_id)
            lines.append(
                _question_context(question_id, max_marks, answer_type, blueprint_question)
            )
            criteria = _criterion_lines(self.criteria_by_question.get(question_id) or [])
            if criteria:
                lines.append(
                    "Mark scheme criteria (each line starts with the mark point's "
                    "reference, e.g. M1#2; the reference identifies the point):"
                )
                lines.extend(criteria)
            lines.append("")
        return "\n".join(lines)

    def _paper_inputs(
        self, leaves: list[tuple[str, int, str | None, str]]
    ) -> tuple[LLMInput, ...] | None:
        """The paper's context and pages, or ``None`` when it cannot be sent whole.

        A script with more pages than one request may carry is refused, not
        thinned: ``run`` turns this into ``REVIEW_REQUIRED`` before any provider
        call.  Dropping pages here would turn an answer nobody read into an
        apparent blank, and marking the rest question by question would report a
        whole paper that was never sent.
        """

        cap = self.settings.marking.whole_paper_max_pages
        if len(self.readable) > cap:
            return None
        return (
            LLMInput.text_part(self._paper_context(leaves)),
            *self._page_inputs(self.readable, cap=cap),
        )

    def mark_paper(
        self,
        leaves: list[tuple[str, int, str | None, str]],
        *,
        existing: dict[str, QuestionResult | None],
    ) -> PaperOutcome:
        """Mark every leaf in one audited request and persist the reply atomically.

        All rows land in one transaction: a paper either lands whole or not at
        all.  A leaf the reply did not answer — missing, invalid, duplicated or
        lost to truncation — keeps no row here, so the caller's per-question
        loop marks exactly those and never repeats the questions this reply
        already decided.
        """

        question_ids = [leaf[0] for leaf in leaves]
        detail: dict[str, Any] = {
            "mode": MODE_WHOLE_PAPER,
            "questions": len(question_ids),
            "output_token_cap": self.settings.marking.whole_paper_max_output_tokens,
        }
        if len(question_ids) > MAX_WHOLE_PAPER_LEAVES:
            detail.update(
                status="SKIPPED",
                reason="TOO_MANY_QUESTIONS",
                leaves=len(question_ids),
                max_leaves=MAX_WHOLE_PAPER_LEAVES,
            )
            return PaperOutcome(detail=detail)
        inputs = self._paper_inputs(leaves)
        if inputs is None:
            detail.update(
                status="SKIPPED",
                reason="PAGES_EXCEED_REQUEST_CAP",
                pages=len(self.readable),
                max_pages=self.settings.marking.whole_paper_max_pages,
            )
            return PaperOutcome(detail=detail)

        # A paper request may already have been paid for by an execution that
        # died before its rows landed.  Its archived reply is reused before any
        # new request, and a paid call with no recoverable archive refuses this
        # execution rather than buying the same paper twice.  The provider offers
        # no idempotency key, so this narrows — it does not eliminate — the window
        # in which an answered request can be lost: a process that dies after the
        # provider replies and before the usage row is committed leaves no trace.
        recovered = self._recoverable_paper_reply(question_ids)
        if recovered is not None:
            archive_row, body, parsed = recovered
            usage_id = archive_row.provider_usage_id
            truncated = detect_truncation(archive_row.finish_reason)
            detail.update(
                status="PARSED",
                recovered_from_archive=True,
                provider_response_id=str(archive_row.id),
                paper_sha256=archive_row.content_sha256,
                finish_reason=archive_row.finish_reason,
                truncated=truncated,
                provider_usage_id=str(usage_id) if usage_id else None,
            )
        else:
            if self._paid_paper_attempt():
                detail.update(
                    status="SKIPPED",
                    reason="PAID_ATTEMPT_UNRECOVERABLE",
                    message=(
                        "A whole-paper request for this job has already been paid for, "
                        "and its reply cannot be recovered from the archive. It is not "
                        "sent again; the unmarked questions are marked individually."
                    ),
                )
                return PaperOutcome(detail=detail)

            call = self.call_model(
                leaves[0],
                prompt_id=PROMPT_MARKING_WHOLE_PAPER,
                purpose="marking",
                inputs=inputs,
                response_schema=WHOLE_PAPER_RESPONSE_SCHEMA,
                max_output_tokens=self.settings.marking.whole_paper_max_output_tokens,
            )
            body = call.response.text or ""
            truncated = detect_truncation(call.response.finish_reason)
            digest = paper_sha256(body)
            # The complete reply is archived once, before anything is parsed, and
            # committed on its own.  The reply is paid for: losing the question
            # rows must not also lose the evidence a retry needs to rebuild them
            # without another request.
            archived = evidence.capture_provider_response(body)
            detail.update(
                status="REQUESTED",
                finish_reason=call.response.finish_reason,
                truncated=truncated,
                output_tokens=call.response.usage.output_tokens,
                paper_sha256=digest,
                provider_usage_id=str(call.usage_id),
                provider_request_id=call.response.provider_request_id,
                # The reply itself lives once, in ``provider_responses``, addressed
                # by ``paper_sha256``.  Copying the body into the run record as well
                # would store every paid reply twice and let the two copies drift.
                archived_response_truncated=archived.truncated,
            )
            try:
                archive_row = self._archive_response(
                    body=body,
                    digest=digest or "",
                    captured=archived,
                    call=call,
                    source=MODE_WHOLE_PAPER,
                )
                self.session.commit()
            except SQLAlchemyError:
                # The paid reply could not be kept at all.  Parking the job is
                # honest; nothing was marked and nothing is re-requested here.
                self.session.rollback()
                detail.update(
                    status="ARCHIVE_FAILED",
                    error="The paid reply could not be archived.",
                )
                return PaperOutcome(detail=detail)
            usage_id = call.usage_id
            detail["provider_response_id"] = str(archive_row.id)
            try:
                parsed = parse_whole_paper(
                    body, expected_ids=question_ids, truncated=truncated
                )
            except WholePaperResponseInvalid as error:
                # The reply is already archived, so a person can read exactly
                # what the model said; the questions fall back individually.
                detail.update(status="UNREADABLE", error=str(error)[:500])
                return PaperOutcome(detail=detail)
            detail.update(status="PARSED", **parsed.describe())
        if parsed.invalid:
            detail["invalid_questions"] = dict(sorted(parsed.invalid.items())[:20])
        if parsed.unknown_ids:
            detail["unknown_ids"] = sorted(set(parsed.unknown_ids))[:20]

        cap = self.settings.marking.whole_paper_max_pages
        rows: dict[str, QuestionResult] = {}
        try:
            # The archive is written inside the same transaction as the rows: a
            # paper whose marks could not be stored leaves no orphan document.
            for sequence, question_id in enumerate(
                item for item in question_ids if item in parsed.marks
            ):
                mark = parsed.marks[question_id]
                leaf = self.leaf_by_question[question_id]
                rows[question_id] = self._persist_mark(
                    mark,
                    captured=evidence.CapturedResponse(
                        value={
                            "format": "WHOLE_PAPER_SLICE",
                            "paper_sha256": archive_row.content_sha256,
                            "provider_usage_id": str(usage_id) if usage_id else None,
                            "sequence": sequence,
                            "question_id": question_id,
                            "item": mark.model_dump(mode="json"),
                        },
                        truncated=False,
                    ),
                    max_marks=leaf[1],
                    existing=existing.get(question_id),
                    withheld_pages=self.withheld_pages(question_id, cap=cap),
                    usage_id=usage_id,
                    source=MODE_WHOLE_PAPER,
                    sequence=sequence,
                    commit=False,
                )
            self.session.commit()
        except SQLAlchemyError as error:
            # Atomic or nothing: a paper that could not be stored whole is not
            # half-stored, and the paid reply stays in the usage ledger.
            self.session.rollback()
            detail.update(
                status="PERSIST_FAILED",
                persisted=0,
                error=f"{type(error).__name__}",
            )
            return PaperOutcome(detail=detail)
        detail["persisted"] = len(rows)
        return PaperOutcome(rows=rows, detail=detail)

    # -- recovery --------------------------------------------------------
    @staticmethod
    def _archived_text(body: Any) -> str | None:
        """The reply text an archived body holds, or ``None`` if it is unusable.

        An archive stores the reply decoded as JSON when it was JSON, and a
        wrapper object when it was not.  A wrapper marked ``TEXT_TRUNCATED`` was
        clipped for storage, so it cannot be re-parsed faithfully.
        """

        if isinstance(body, str):
            return body
        if isinstance(body, dict):
            if body.get("format") == "TEXT_TRUNCATED":
                return None
            text = body.get("text")
            if body.get("format") == "UNPARSEABLE_TEXT" and isinstance(text, str):
                return text
            import json

            return json.dumps(body)
        return None

    def _recoverable_paper_reply(
        self, question_ids: list[str]
    ) -> tuple[ProviderResponse, str, Any] | None:
        """An archived paper reply that still yields marks for these questions.

        Newest first: a job may have archived more than one reply, and only one
        that parses to a mark for a still-missing question is worth reusing.
        """

        rows = self.session.scalars(
            select(ProviderResponse)
            .where(
                ProviderResponse.job_id == self.job.id,
                ProviderResponse.response_source == MODE_WHOLE_PAPER,
            )
            .order_by(
                ProviderResponse.created_at.desc(), ProviderResponse.sequence.desc()
            )
        ).all()
        for row in rows:
            text = self._archived_text(row.body)
            if not text:
                continue
            try:
                parsed = parse_whole_paper(
                    text,
                    expected_ids=question_ids,
                    truncated=detect_truncation(row.finish_reason),
                )
            except WholePaperResponseInvalid:
                continue
            if parsed.marks:
                return row, text, parsed
        return None

    def _paid_paper_attempt(self) -> bool:
        """Whether this job already has a successful whole-paper provider call.

        The usage ledger is append-only and committed when the call returns, so a
        paid request leaves a durable trace even when its reply and rows were
        lost.  That trace is what forbids paying for the same paper twice.
        """

        versions = select(PromptVersion.id).where(
            PromptVersion.prompt_id == PROMPT_MARKING_WHOLE_PAPER
        )
        count = self.session.scalar(
            select(func.count())
            .select_from(ProviderUsage)
            .where(
                ProviderUsage.job_id == self.job.id,
                ProviderUsage.success.is_(True),
                ProviderUsage.prompt_version_id.in_(versions),
            )
        )
        return bool(count)

    # -- persistence -----------------------------------------------------
    def _write_provenance(
        self,
        row: QuestionResult,
        *,
        usage_id: uuid.UUID | None = None,
        source: str | None = None,
        sequence: int | None = None,
    ) -> None:
        row.engine_version = self.engine_version
        row.prompt_version = self.prompt_version
        row.response_source = source
        row.response_sequence = sequence
        row.provider_usage_id = usage_id

    def _archive_response(
        self,
        *,
        body: str,
        digest: str,
        captured: evidence.CapturedResponse,
        call: Any,
        source: str,
        sequence: int = 0,
    ) -> ProviderResponse:
        """Keep one complete reply per audited call and return the archived row.

        The body is addressed by its own SHA-256 and by the audited call that
        received it, so every question row it produced can be traced back to the
        document it came from.  One archive row per call: a retry that receives
        a byte-identical reply stores its own copy, so the archive never claims a
        call is linked to a body it did not receive.
        """

        usage_id = getattr(call, "usage_id", None)
        existing = (
            self.session.scalar(
                select(ProviderResponse).where(
                    ProviderResponse.job_id == self.job.id,
                    ProviderResponse.provider_usage_id == usage_id,
                )
            )
            if usage_id is not None
            else None
        )
        if existing is not None:
            return existing
        row = ProviderResponse(
            tenant_id=self.job.tenant_id,
            job_id=self.job.id,
            provider_usage_id=usage_id,
            prompt_version_id=getattr(call, "prompt_version_id", None),
            response_source=source,
            sequence=sequence,
            content_sha256=digest,
            content_length=len(body),
            body=captured.value,
            body_truncated=captured.truncated,
            finish_reason=getattr(call.response, "finish_reason", None),
            model=getattr(call.response, "model", None),
        )
        self.session.add(row)
        self.session.flush()
        return row

    def _persist_invalid(
        self,
        question_id: str,
        max_marks: int,
        message: str,
        *,
        captured: evidence.CapturedResponse,
        existing: QuestionResult | None,
        usage_id: uuid.UUID | None = None,
        source: str | None = None,
        sequence: int | None = None,
    ) -> QuestionResult:
        row = existing or QuestionResult(
            tenant_id=self.job.tenant_id,
            job_id=self.job.id,
            question_id=question_id,
            max_marks=max_marks,
        )
        if existing is not None:
            # An unusable reply replaces whatever the question carried before: the
            # component, evidence and verification records of an earlier attempt
            # must not outlive it.
            self.session.query(CriterionResult).filter(
                CriterionResult.question_result_id == row.id
            ).delete(synchronize_session=False)
            self.session.query(MarkingEvidence).filter(
                MarkingEvidence.question_result_id == row.id
            ).delete(synchronize_session=False)
            self._clear_marking_verifications(question_id)
        row.max_marks = max_marks
        row.awarded_marks = 0
        row.status = status_for(ProcessingState.NEEDS_REVIEW)
        row.processing_state = ProcessingState.NEEDS_REVIEW.value
        row.student_answer = None
        row.working_summary = None
        row.confidence = None
        row.review_required = True
        row.raw_awarded_marks = None
        row.normalised_awarded_marks = 0
        row.normalisation_anomaly = evidence.MODEL_RESPONSE_INVALID
        row.normalisation_detail = {"reason": message[:1000]}
        row.raw_response = captured.value
        row.raw_response_truncated = captured.truncated
        row.scheme_concerns = [{"code": "MODEL_RESPONSE_INVALID", "message": message}]
        self._write_provenance(
            row, usage_id=usage_id, source=source, sequence=sequence
        )
        if existing is None:
            self.session.add(row)
        self.session.flush()
        self.session.commit()
        return row

    def _persist_mark(
        self,
        mark: QuestionMark,
        *,
        captured: evidence.CapturedResponse,
        max_marks: int,
        existing: QuestionResult | None,
        withheld_pages: int = 0,
        usage_id: uuid.UUID | None = None,
        source: str | None = None,
        sequence: int | None = None,
        commit: bool = True,
    ) -> QuestionResult:
        normalised = evidence.normalise_award(mark.awarded_marks, max_marks=max_marks)
        awarded = normalised.normalised
        findings = check_mark(
            awarded=awarded,
            max_marks=max_marks,
            components=mark.components,
            student_answer=mark.student_answer,
            confidence=mark.confidence,
        )
        verification = verify_question(
            mark,
            max_marks=max_marks,
            min_confidence=self.settings.marking.min_confidence,
            page_quality=self.quality,
        )
        concerns = list(verification.reasons)

        # The approved scheme is independent of the model's reply.  Comparing the
        # two catches an award built on a mark point the scheme does not define, a
        # mark point never considered, an award larger than the scheme's capacity,
        # a dependent mark without its prerequisite, and a final answer that the
        # scheme's stated answer contradicts.
        criteria = self.criteria_by_question.get(mark.question_id, [])
        scheme_findings = scheme_check.check_against_scheme(
            awarded=awarded,
            components=mark.components,
            criteria=criteria,
            question_id=mark.question_id,
            max_marks=max_marks,
        )
        scheme_math = scheme_check.check_answer_against_scheme(
            student_expression=(
                mark.answer_check.student_expression
                if mark.answer_check is not None
                else mark.student_answer
            ),
            criteria=criteria,
        )
        scheme_findings.extend(
            scheme_check.scheme_math_findings(
                scheme_math,
                awarded=awarded,
                max_marks=max_marks,
                components=mark.components,
                criteria=criteria,
                question_id=mark.question_id,
            )
        )
        # A printed term threshold is checked only when the route was awarded and
        # the approved data records the expression and the count.  An expression
        # the check cannot read is reported as unverified, never as satisfied.
        scheme_findings.extend(
            scheme_check.term_count_findings(
                components=mark.components,
                criteria=criteria,
                student_expression=(
                    mark.answer_check.student_expression
                    if mark.answer_check is not None
                    else mark.student_answer
                ),
                question_id=mark.question_id,
            )
        )
        # Every component must name one approved mark point, and every quotation
        # must be attributable to a page of the original student document.  The
        # resolutions are what the stored rows carry as provenance; the findings
        # describe what could not be attributed.
        identity_resolutions, identity_findings = criterion_identity.check_components(
            components=mark.components,
            criteria=criteria,
            question_id=mark.question_id,
            scheme_version_id=self.job.scheme_version_id,
        )
        attributions, evidence_findings = provenance.attribute(
            components=mark.components,
            index=self.page_index,
            question_id=mark.question_id,
            require_page=page_attribution_required(self.prompt_version),
        )
        scheme_findings.extend(identity_findings)
        scheme_findings.extend(evidence_findings)
        scheme_records: list[VerificationRecord] = []
        if scheme_math.status != "SKIPPED":
            scheme_records.append(
                VerificationRecord(
                    kind="SCHEME_MATHEMATICAL",
                    status=scheme_math.status,
                    detail={
                        "student_expression": scheme_math.student_expression,
                        "expected_expression": scheme_math.expected_expression,
                        "expected_criterion": scheme_math.expected_criterion,
                        "awarded_marks": awarded,
                        "max_marks": max_marks,
                    },
                )
            )
        # A definite mismatch is a contradiction with the approved scheme and is
        # always reviewed.  A possible mismatch costs an operator's attention, so
        # ECONOMY records it as evidence without stopping the paper; the wider
        # modes act on it.
        reviewable = [
            finding
            for finding in scheme_findings
            if finding.definite or self.policy.mode != sampling.MODE_ECONOMY
        ]
        for finding in reviewable:
            concerns.append(f"{finding.code}: {finding.message}")
        for finding in scheme_findings:
            self.scheme_findings.append(
                f"{mark.question_id}: {finding.code} ({finding.severity})"
            )
        recorded_only = [finding for finding in scheme_findings if finding not in reviewable]
        for message in self.question_coverage.get(str(mark.question_id), ()):
            concerns.append(f"PAGE_COVERAGE: {message}")
        if normalised.anomaly == evidence.OVER_MAX_AWARD:
            # The model's claim is kept in raw_awarded_marks; the stored award is
            # zero and a person decides.  Clamping would invent a mark.
            concerns.append(
                f"The model awarded {normalised.raw} of {max_marks}; the award was not applied."
            )
        for finding in findings:
            concerns.append(f"{finding.code}: {finding.message}")
            self.integrity_findings.append(f"{mark.question_id}: {finding.code}")
        if withheld_pages:
            # The model read a partial script for this question.  Its award is
            # kept as evidence, but it must not be presented as if the whole
            # script had been read.
            concerns.append(
                f"PAGE_LIMIT_TRUNCATED: {withheld_pages} page(s) belonging to this "
                f"question were not supplied because a request carries at most "
                f"{self.page_cap}. The award covers only the pages read, so a "
                "person decides it."
            )

        state = state_for_mark(
            awarded=awarded,
            review_required=bool(concerns),
            integrity_failed=bool(findings),
            confidence=mark.confidence,
            min_confidence=self.settings.marking.min_confidence,
        )
        status = status_for(state)
        ensure_consistent(status, state)

        row = existing or QuestionResult(
            tenant_id=self.job.tenant_id,
            job_id=self.job.id,
            question_id=mark.question_id,
            max_marks=max_marks,
        )
        if existing is not None:
            # Recovery replaces an unusable reply, never a decided question:
            # its dependent rows are cleared so the record has one story.
            self.session.query(CriterionResult).filter(
                CriterionResult.question_result_id == row.id
            ).delete(synchronize_session=False)
            self.session.query(MarkingEvidence).filter(
                MarkingEvidence.question_result_id == row.id
            ).delete(synchronize_session=False)

        row.question_id = mark.question_id
        row.max_marks = max_marks
        row.awarded_marks = awarded
        row.status = status
        row.processing_state = state.value
        row.student_answer = mark.student_answer
        row.working_summary = mark.notes
        row.confidence = mark.confidence
        row.review_required = state is ProcessingState.NEEDS_REVIEW
        row.raw_awarded_marks = normalised.raw
        row.normalised_awarded_marks = awarded
        row.normalisation_anomaly = normalised.anomaly
        row.normalisation_detail = normalised.detail
        row.raw_response = captured.value
        row.raw_response_truncated = captured.truncated
        # Coverage findings keep their own code so a later execution can remove
        # a gap that has since closed without disturbing any other reason.
        coverage_reasons = [
            reason for reason in concerns if reason.startswith("PAGE_COVERAGE: ")
        ]
        other_reasons = [reason for reason in concerns if reason not in coverage_reasons]
        row.scheme_concerns = [
            {"code": "REVIEW", "message": reason} for reason in other_reasons
        ] + [
            {"code": "PAGE_COVERAGE", "message": reason}
            for reason in coverage_reasons
        ] + [
            {
                "code": finding.code,
                "message": finding.message,
                "severity": finding.severity,
            }
            for finding in recorded_only
        ]
        # The acceptance decision is recorded beside the award it is about: the
        # stored confidence, the threshold it was judged against and every reason
        # it did not pass, so a reader can reconstruct why this question either
        # stood without a person or was sent to one.  This is the decision as the
        # marking pass left it; the verification stages may add concerns later,
        # and the job's own summary records the final counts.
        acceptance_decision = acceptance.evaluate(mark.confidence, row.scheme_concerns)
        normalisation_detail = dict(row.normalisation_detail or {})
        normalisation_detail["acceptance"] = {
            **acceptance_decision.describe(),
            "stage": "MARKING",
            "provisional": True,
        }
        row.normalisation_detail = normalisation_detail
        self._write_provenance(
            row, usage_id=usage_id, source=source, sequence=sequence
        )
        if existing is None:
            self.session.add(row)
        self.session.flush()

        # One resolution and one attribution per component, in the reply's own
        # order, so the stored row says which mark point it credited and where
        # the quotation it credited it from is written.
        credited: set[uuid.UUID] = set()
        for component, resolution, attribution in zip(
            mark.components, identity_resolutions, attributions, strict=True
        ):
            criterion = resolution.criterion
            criterion_id = resolution.criterion_id
            if resolution.resolved and criterion_id in credited:
                # The same mark point claimed twice: the scheme check reports
                # it and the row keeps no link, so the store cannot claim one
                # mark point was earned by two awards.
                criterion_id = None
            elif resolution.resolved:
                credited.add(criterion_id)
            quoted = (component.evidence or "").strip()
            located: dict[str, Any] = {}
            if component.reference:
                located["reference"] = component.reference
            if attribution.claimed_page is not None:
                located["page"] = attribution.claimed_page
            if attribution.page_id is not None:
                located["page_resolved"] = attribution.page_number
            if component.bbox_invalid:
                located["bbox_rejected"] = component.bbox_invalid
            self.session.add(
                CriterionResult(
                    tenant_id=self.job.tenant_id,
                    question_result_id=row.id,
                    criterion_id=criterion_id,
                    # The approved code the mark point prints, not the reply's
                    # decorated label: the stored component names the scheme.
                    code=(
                        str(getattr(criterion, "code", component.code)).strip()
                        if criterion_id is not None
                        else component.code
                    ),
                    awarded=component.awarded,
                    reason=component.reason,
                    evidence=(
                        [{"quote": quoted, **located}] if quoted else []
                    ),
                )
            )
            if quoted:
                self.session.add(
                    MarkingEvidence(
                        tenant_id=self.job.tenant_id,
                        question_result_id=row.id,
                        criterion_id=criterion_id,
                        page_id=attribution.page_id,
                        bbox=attribution.bbox,
                        kind="QUOTE",
                        quote=component.evidence,
                    )
                )

        # Replace the marking verdicts wholesale.  Upserting only the kinds this
        # reply produced would leave a stale verdict from an earlier attempt (a
        # mathematical comparison the new reply never made) attached to the
        # current result, and the review screen would show a conclusion the
        # current evidence does not support.
        self._clear_marking_verifications(mark.question_id)
        self._persist_verifications(mark.question_id, verification, scheme_records)
        # A whole-paper reply writes every row in one transaction; a failure part
        # way through must leave no question behind, so the commit is the
        # caller's to make when it persists a paper.
        if commit:
            self.session.commit()
        return row

    def _clear_marking_verifications(self, question_id: str) -> None:
        """Remove the verdicts a marking reply owns, before writing new ones."""

        for existing in self.session.scalars(
            select(VerificationResult).where(
                VerificationResult.job_id == self.job.id,
                VerificationResult.question_id == question_id,
                VerificationResult.kind.in_(MARKING_VERIFICATION_KINDS),
            )
        ):
            self.session.delete(existing)

    def _persist_verifications(
        self,
        question_id: str,
        verification: VerificationOutcome,
        extra: list[VerificationRecord] | None = None,
    ) -> None:
        for record in list(verification.records) + list(extra or []):
            existing = self.session.scalar(
                select(VerificationResult).where(
                    VerificationResult.job_id == self.job.id,
                    VerificationResult.question_id == question_id,
                    VerificationResult.kind == record.kind,
                )
            )
            if existing is not None:
                existing.status = record.status
                existing.detail = record.detail
                continue
            self.session.add(
                VerificationResult(
                    tenant_id=self.job.tenant_id,
                    job_id=self.job.id,
                    question_id=question_id,
                    kind=record.kind,
                    status=record.status,
                    detail=record.detail,
                )
            )


class AetrixPipeline(CorrectionPipeline):
    name = "aetrix_v5_5"

    def __init__(
        self,
        *,
        provider: LLMProvider | None = None,
        registry: PromptRegistry | None = None,
        storage: Storage | None = None,
    ) -> None:
        self._provider = provider
        self._registry = registry
        self._storage = storage

    # -- entry point -----------------------------------------------------
    def run(
        self, job: CorrectionJob, session: Session, settings: Settings
    ) -> PipelineOutcome:
        current = session.get(CorrectionJob, job.id)
        if current is None:
            raise RuntimeError("the claimed job disappeared before marking started")
        if current.cancel_requested:
            return PipelineOutcome(JobState.CANCELLED, {"reason": "cancelled before marking"})

        tenant_id = current.tenant_id
        blueprint = session.get(ExamBlueprintVersion, current.blueprint_version_id)
        scheme = session.get(MarkSchemeVersion, current.scheme_version_id)
        if blueprint is None or scheme is None:
            raise RuntimeError("the job references a missing blueprint or scheme version")
        if blueprint.tenant_id != tenant_id or scheme.tenant_id != tenant_id:
            raise RuntimeError("the job references a version from another workspace")
        if blueprint.status != "APPROVED":
            return PipelineOutcome(
                JobState.REVIEW_REQUIRED,
                {"reason": "BLUEPRINT_NOT_APPROVED", "blueprint_status": blueprint.status},
            )
        if scheme.status != "APPROVED":
            return PipelineOutcome(
                JobState.REVIEW_REQUIRED,
                {"reason": "SCHEME_NOT_APPROVED", "scheme_status": scheme.status},
            )
        if current.primary_model and not is_primary_marking_model(current.primary_model):
            # A job stamped before this policy still names a Lite model, and a
            # job with an unknown id could never be resumed safely.  Continuing
            # would mark it with a different model while the job claimed the old
            # one, so it stops for a person instead of being re-assigned.
            detail = {
                "reason": "MODEL_POLICY_MISMATCH",
                "recorded_model": current.primary_model,
                "verified_marking_models": list(PRIMARY_MARKING_MODELS),
                "message": (
                    assignment_problem(current.primary_model)
                    or (
                        f"This job records {current.primary_model!r} as its marking "
                        "model, which is not a verified primary marking model. It "
                        "was not marked. Re-create the job to mark this paper with "
                        f"one of {', '.join(PRIMARY_MARKING_MODELS)}."
                    )
                ),
            }
            runs.record_run(
                session,
                job=current,
                stage=runs.STAGE_MARKING,
                outcome=runs.OUTCOME_REVIEW,
                detail=detail,
            )
            session.commit()
            return PipelineOutcome(JobState.REVIEW_REQUIRED, detail)

        structure = BlueprintStructure.model_validate(blueprint.structure)
        pages = self._pages(session, tenant_id, current.submission_id)
        readable = [
            page for page in pages if page.quality_status not in {"UNREADABLE", "EMPTY"}
        ]
        if not readable:
            return PipelineOutcome(
                JobState.REVIEW_REQUIRED,
                {
                    "reason": "NO_RENDERABLE_PAGES",
                    "page_count": len(pages),
                    "message": "No page of this submission can be read, so nothing was marked.",
                },
            )

        storage = self._storage or build_storage(settings)
        calls = ProviderCallService(
            session,
            settings,
            self._provider or build_provider(settings),
            self._registry or PromptRegistry(settings.provider.prompt_root),
        )
        scheme_criteria = MarkSchemeRepository(session).list_criteria(tenant_id, scheme.id)
        criteria_by_question: dict[str, list[Any]] = defaultdict(list)
        for criterion in scheme_criteria:
            criteria_by_question[criterion.question_id].append(criterion)

        leaves = _leaf_questions(structure)
        if not leaves:
            return PipelineOutcome(
                JobState.REVIEW_REQUIRED,
                {
                    "reason": "NO_SCOREABLE_QUESTIONS",
                    "message": "The blueprint has no scoreable questions.",
                },
            )

        # Imported criteria are inert until a person approves them against this
        # blueprint, and the scheme being APPROVED says nothing about them: an
        # approved scheme whose rows were never imported would otherwise be marked
        # with no criteria at all, silently.  The gate runs before anything is
        # paid for, and it is the only thing standing between "rows exist" and
        # "these rows decide marks".
        prepared = criteria_readiness(
            scheme_criteria,
            structure,
            blueprint_version_id=current.blueprint_version_id,
            approved_against=scheme.criteria_blueprint_version_id,
            approved_at=scheme.criteria_approved_at,
            approved_rules_hash=scheme.criteria_rules_hash,
        )
        if not prepared.ready:
            runs.record_run(
                session,
                job=current,
                stage=runs.STAGE_MARKING,
                outcome=runs.OUTCOME_REVIEW,
                detail={
                    "reason": prepared.reason,
                    "problems": list(prepared.problems)[:10],
                    "criteria_marks": prepared.total_marks,
                    "questions": prepared.questions,
                },
            )
            session.commit()
            return PipelineOutcome(
                JobState.REVIEW_REQUIRED,
                {
                    "reason": prepared.reason,
                    "problems": list(prepared.problems)[:10],
                    "questions": prepared.questions,
                    "message": (
                        "This scheme's imported criteria are not approved and complete for "
                        "this blueprint, so nothing was marked and no provider request was "
                        "made."
                    ),
                },
            )

        # The review mode is a property of the assignment, so the job reads it
        # from the tenant-scoped row rather than from a request body.
        assignment = session.get(Assignment, current.assignment_id)
        if assignment is not None and assignment.tenant_id != tenant_id:
            raise RuntimeError("the job references an assignment from another workspace")
        # The assignment is the authority; the configured mode is the fallback
        # for a submission whose assignment row predates review modes.  Without
        # this, `settings.marking.review_mode` would be a second, dead source of
        # truth that silently disagreed with the row.
        policy = sampling.policy_for(
            getattr(assignment, "review_mode", None) or settings.marking.review_mode,
            settings=settings,
        )

        submission_documents = DocumentRepository(session).list_for_submission(
            tenant_id, current.submission_id
        )
        processed_documents = [
            document for document in submission_documents if document.status == "PROCESSED"
        ]
        # A document that failed or never finished processing is not part of the
        # marked script at all.  Reading only the processed pages would turn its
        # answers into apparent blanks, so it is a blocking coverage gap.
        unprocessed_documents = [
            document for document in submission_documents if document.status != "PROCESSED"
        ]
        document_ids = [document.id for document in processed_documents]
        mapping_rows = (
            list(
                session.scalars(
                    select(PageQuestionMapping).where(
                        PageQuestionMapping.tenant_id == tenant_id,
                        PageQuestionMapping.document_id.in_(document_ids),
                        PageQuestionMapping.blueprint_version_id
                        == current.blueprint_version_id,
                    )
                )
            )
            if document_ids
            else []
        )
        # The mode is fixed on the job's first marking execution, and it decides
        # how much of the script one request can carry, so it is resolved before
        # coverage is judged.  A later configuration change applies to new papers
        # only: a resumed paper keeps the mode its rows were produced in, so one
        # paper can never switch strategies half way through.
        configured_mode = settings.marking.marking_mode
        if current.marking_mode is None:
            current.marking_mode = configured_mode
            session.commit()
        marking_mode = current.marking_mode
        coverage = page_coverage.assess_coverage(
            documents=processed_documents,
            pages=pages,
            mappings=mapping_rows,
            question_ids=[leaf[0] for leaf in leaves],
            page_cap=_coverage_page_cap(marking_mode, settings),
            unprocessed_documents=unprocessed_documents,
        )
        blocking_coverage = [finding for finding in coverage if finding.blocking]
        # A coverage finding is about the paper or about named decisions; it is
        # never a fact about every answer.  A paper-scoped finding holds the whole
        # result on the job, and a question-scoped one withholds only the decisions
        # it names.  Stamping a paper-level gap onto every row was how one
        # ambiguous page used to turn thirty-nine sound decisions into manual work.
        coverage_messages = [
            finding.message
            for finding in coverage
            if finding.review and finding.scope == page_coverage.SCOPE_PAPER
        ]
        question_coverage: dict[str, tuple[str, ...]] = {}
        for finding in coverage:
            if not finding.review or finding.scope != page_coverage.SCOPE_QUESTION:
                continue
            for question_id in finding.question_ids:
                question_coverage.setdefault(str(question_id), ())
                question_coverage[str(question_id)] = (
                    *question_coverage[str(question_id)],
                    finding.message,
                )
        if blocking_coverage:
            # A page the document declares but storage does not hold may carry the
            # answer to a question.  Marking the pages that did arrive would turn a
            # missing page into an apparent blank, so nothing is marked and nothing
            # is charged to the provider.
            current.paper_hold = page_coverage.PAPER_HOLD_PAGE_COVERAGE
            current.paper_hold_reason = "; ".join(
                finding.message for finding in blocking_coverage
            )[:2000]
            runs.record_run(
                session,
                job=current,
                stage=runs.STAGE_MARKING,
                outcome=runs.OUTCOME_REVIEW,
                detail={
                    "review_mode": policy.mode,
                    "blocked": blocking_coverage[0].code,
                    "messages": [finding.message for finding in blocking_coverage][:10],
                },
            )
            session.commit()
            return PipelineOutcome(
                JobState.REVIEW_REQUIRED,
                {
                    "reason": "PAGE_COVERAGE_INCOMPLETE",
                    "review_mode": policy.mode,
                    "paper_hold": current.paper_hold,
                    "review_reasons": [
                        finding.message for finding in blocking_coverage
                    ][:10],
                    "page_coverage": coverage_detail(coverage),
                },
            )

        results = ResultRepository(session)
        quality = [page.quality_status for page in pages]
        working = _MarkingRun(
            session=session,
            job=current,
            settings=settings,
            structure=structure,
            criteria_by_question=criteria_by_question,
            readable=readable,
            calls=calls,
            storage=storage,
            quality=quality,
            engine_version=current.engine_version or CORRECTION_ENGINE_VERSION,
            policy=policy,
            marking_prompt_version=settings.marking.marking_prompt_version,
            marking_mode=marking_mode,
            page_cap=_coverage_page_cap(marking_mode, settings),
            coverage_messages=coverage_messages,
            question_coverage=question_coverage,
            leaf_by_question={leaf[0]: leaf for leaf in leaves},
            page_index=provenance.PageIndex.build(pages, processed_documents),
        )
        # Prompt provenance is per result row, so a mixed job cannot be detected
        # later by a single job field.  Check it before the first new request.
        working.assert_prompt_versions_stable(
            results.list_for_job(tenant_id, current.id)
        )
        working.assert_marking_mode_stable(results.list_for_job(tenant_id, current.id))

        # -- durable request allowances --------------------------------------
        # Opened once per job and reused by every later execution, so a reclaimed
        # lease or a duplicate delivery continues the same ceiling.  A fresh
        # allowance is only opened by an explicit, authorised retry.
        working.marking_budget_id = operation_budget.open_or_resume(
            session,
            current,
            kind=operation_budget.KIND_MARKING,
            max_requests=operation_budget.marking_allowance(settings),
            attempt_number=current.attempts,
        ).id
        working.verification_manifest_detail = operation_budget.verification_manifest(
            settings,
            question_count=len(leaves),
            double_check_budget=policy.double_check_budget,
        )
        working.verification_budget_id = operation_budget.open_or_resume(
            session,
            current,
            kind=operation_budget.KIND_VERIFICATION,
            max_requests=working.verification_manifest_detail["maximum_requests"],
            attempt_number=current.attempts,
        ).id

        # Coverage is re-evaluated on every execution.  A gap discovered since
        # the rows were written must reach those rows; a gap that has since
        # closed must stop flagging them, or a stale review would follow the
        # paper forever.  Only coverage concerns are touched.
        coverage_sync = _sync_coverage(
            session,
            current.id,
            results.list_for_job(tenant_id, current.id),
            coverage_messages,
            min_confidence=settings.marking.min_confidence,
            question_coverage=question_coverage,
        )
        # A paper-scoped gap holds the whole result: nothing is refused, but the
        # job cannot be approved until the paper's own integrity is sound.  It is
        # cleared on the next execution, so a fixed mapping releases the paper
        # instead of a stale hold following it forever.
        current.paper_hold = (
            page_coverage.PAPER_HOLD_PAGE_COVERAGE if coverage_messages else None
        )
        current.paper_hold_reason = "; ".join(coverage_messages)[:2000] or None
        if coverage_sync or coverage_messages:
            session.commit()

        # -- paper/scheme reconciliation ------------------------------------
        # The blueprint and the scheme are the two documents every award rests
        # on.  If they disagree about what the paper is — a question the scheme
        # forgot, a mark total that does not match, a criterion capacity above
        # the question's maximum — the questions that depend on the disagreement
        # are withheld, and a document-wide disagreement holds the paper.  A
        # local gap never touches another question.  The comparison is
        # deterministic, so it runs before any request is paid for.
        reconciliation = self._reconcile(
            working,
            leaves=leaves,
            criteria=scheme_criteria,
        )
        if reconciliation is not None and reconciliation.paper_hold:
            # The coverage hold is about the submission's own pages; this one is
            # about the document pair.  The page hold is the more specific fact,
            # so it is kept when both apply.
            if not current.paper_hold:
                current.paper_hold = page_coverage.PAPER_HOLD_SCHEME_RECONCILIATION
                blocking = [
                    finding.message for finding in reconciliation.blocking
                ]
                current.paper_hold_reason = "; ".join(blocking)[:2000] or None
            session.commit()

        current.scheme_hash = _content_hash(scheme)
        current.submission_hash = self._submission_hash(session, tenant_id, current.submission_id)
        session.commit()

        created: list[uuid.UUID] = []
        unresolved: list[tuple[str, int, str | None, str]] = []

        # -- one request for the whole paper, when the deployment asks for it --
        # Only leaves without a decision are sent: a question this job already
        # decided keeps its award, so a resumed execution neither re-asks it nor
        # pays for it again.
        paper_detail: dict[str, Any] | None = None
        parallel_detail: dict[str, Any] | None = None
        if working.marking_mode == MODE_WHOLE_PAPER:
            targets = _paper_targets(leaves, results, current.id)
            if targets and self._cancelled(session, current.id):
                return PipelineOutcome(
                    JobState.CANCELLED, {"reason": "cancelled before marking"}
                )
            if targets:
                outcome = working.mark_paper(
                    targets,
                    existing={
                        leaf[0]: results.get_question(current.id, leaf[0])
                        for leaf in targets
                    },
                )
                paper_detail = outcome.detail
                created.extend(row.id for row in outcome.rows.values())
                paper_status = paper_detail.get("status")
                if paper_status == "SKIPPED" and paper_detail.get("reason") in {
                    "PAGES_EXCEED_REQUEST_CAP",
                    "TOO_MANY_QUESTIONS",
                }:
                    # The job is configured for whole-paper marking and this paper
                    # cannot be sent as one request.  It is refused here rather
                    # than quietly marked question by question: a run that fell
                    # back for this reason would report a complete paper that was
                    # never actually sent as one, and no rule asks for that.  No
                    # request has been made, so nothing is paid for or lost.
                    return PipelineOutcome(
                        JobState.REVIEW_REQUIRED,
                        {
                            "reason": paper_detail.get("reason"),
                            "message": (
                                "This paper does not fit one whole-paper request, so "
                                "it was refused before any provider call instead of "
                                "being marked per question under a whole-paper job."
                            ),
                            "questions": paper_detail.get("questions"),
                            "constraint": {
                                key: paper_detail.get(key)
                                for key in ("pages", "max_pages", "leaves", "max_leaves")
                                if paper_detail.get(key) is not None
                            },
                        },
                    )
                if paper_status == "PERSIST_FAILED":
                    # The reply is archived, so a retry rebuilds the rows from it
                    # without buying the paper again.
                    raise RetryablePipelineError(
                        "The whole-paper marking could not be stored; the reply is "
                        "archived, so a retry rebuilds it without another request."
                    )
                if paper_status == "ARCHIVE_FAILED":
                    # The paid reply is gone and the usage ledger remembers it, so
                    # this execution stops instead of silently paying twice.
                    raise RetryablePipelineError(
                        "The whole-paper reply could not be archived, so none of its "
                        "marks were kept; the paid attempt is recorded and is not "
                        "repeated."
                    )
                current.progress = 0.55
                session.commit()
                if self._cancelled(session, current.id):
                    self._discard(session, current.id, created)
                    return PipelineOutcome(
                        JobState.CANCELLED, {"reason": "cancelled during marking"}
                    )

        # -- independent questions corrected concurrently ------------------
        # The same per-question request and contract as the sequential path, with
        # the questions that share no dependency dispatched together.  Decided
        # questions are never re-sent: a resumed paper keeps its awards.
        if working.marking_mode == MODE_PARALLEL:
            parallel_targets = _paper_targets(leaves, results, current.id)
            if parallel_targets and self._cancelled(session, current.id):
                return PipelineOutcome(
                    JobState.CANCELLED, {"reason": "cancelled before marking"}
                )
            if parallel_targets:
                (
                    parallel_detail,
                    parallel_created,
                    parallel_unresolved,
                ) = self._mark_parallel(
                    session=session,
                    working=working,
                    results=results,
                    targets=parallel_targets,
                    current=current,
                )
                created.extend(parallel_created)
                unresolved.extend(parallel_unresolved)
                if parallel_detail.get("cancelled"):
                    self._discard(session, current.id, created)
                    return PipelineOutcome(
                        JobState.CANCELLED, {"reason": "cancelled during marking"}
                    )
                current.progress = 0.55
                session.commit()

        # The parallel pass has already addressed every open question, so the
        # sequential loop would only repeat its work — and would silently turn a
        # refused question into a second, non-parallel attempt.  It therefore runs
        # for the two sequential paths only (whole-paper uses it for the leaves
        # its reply did not decide).
        if working.marking_mode != MODE_PARALLEL:
            for index, leaf in enumerate(leaves):
                if self._cancelled(session, current.id):
                    self._discard(session, current.id, created)
                    return PipelineOutcome(
                        JobState.CANCELLED, {"reason": "cancelled during marking"}
                    )

                question_id = leaf[0]
                existing = results.get_question(current.id, question_id)
                if existing is not None and not _retryable(existing):
                    # A question with a decision keeps it: the (job, question)
                    # pair is the idempotency key, and re-marking a decided
                    # question would replace a decision with a second opinion.
                    continue

                row, failure = working.mark(leaf, existing=existing)
                if row is not None and row.id is not None:
                    created.append(row.id)
                if failure is not None:
                    unresolved.append(leaf)

                current.progress = min(
                    0.9, 0.55 + (index + 1) / max(len(leaves), 1) * 0.35
                )
                session.commit()

        recovery_detail = self._recover(
            session=session,
            working=working,
            results=results,
            leaves=leaves,
            unresolved=unresolved,
        )

        runs.record_run(
            session,
            job=current,
            stage=runs.STAGE_MARKING,
            outcome=runs.OUTCOME_OK,
            prompt_version=working.prompt_version,
            detail={
                "questions": len(leaves),
                "marked_rows": len(created),
                "unresolved": len(unresolved),
                "review_mode": policy.mode,
                "integrity_findings": list(dict.fromkeys(working.integrity_findings))[:20],
                "scheme_findings": list(dict.fromkeys(working.scheme_findings))[:20],
                "page_coverage": coverage_detail(coverage),
                "prompt_versions": working.prompt_versions,
                "marking_mode": working.marking_mode,
                "configured_marking_mode": configured_mode,
                # The complete reply is archived here, once per paper, so the
                # request can be re-read after the per-row slices are normalised.
                "whole_paper": paper_detail,
                # The parallel pass records its plan, waves, concurrency and every
                # failed question, so the run is auditable without the workers.
                "parallel": parallel_detail,
            },
        )
        if recovery_detail is not None:
            runs.record_run(
                session,
                job=current,
                stage=runs.STAGE_RECOVERY,
                outcome=(
                    runs.OUTCOME_OK
                    if recovery_detail["still_unresolved"] == 0
                    else runs.OUTCOME_REVIEW
                ),
                prompt_version=working.prompt_version,
                detail=recovery_detail,
            )
        session.commit()

        runs.record_run(
            session,
            job=current,
            stage=runs.STAGE_INTEGRITY,
            outcome=(
                runs.OUTCOME_REVIEW
                if working.integrity_findings
                or working.scheme_findings
                or working.coverage_messages
                else runs.OUTCOME_OK
            ),
            prompt_version=working.prompt_version,
            detail={
                "count": len(working.integrity_findings),
                "findings": list(dict.fromkeys(working.integrity_findings))[:20],
                "scheme_findings": list(dict.fromkeys(working.scheme_findings))[:20],
                "page_coverage": coverage_detail(coverage),
            },
        )
        session.commit()

        if self._cancelled(session, current.id):
            self._discard(session, current.id, created)
            return PipelineOutcome(JobState.CANCELLED, {"reason": "cancelled during marking"})

        mapping_detail = self._map_pages(working)
        if self._cancelled(session, current.id):
            self._discard(session, current.id, created)
            return PipelineOutcome(
                JobState.CANCELLED, {"reason": "cancelled during page mapping"}
            )
        rows = results.list_for_job(tenant_id, current.id)
        verification_budget_stop: dict[str, Any] | None = None
        try:
            transcription_detail = self._transcribe(working, rows)
        except BudgetExhausted as spent:
            # The allowance is spent, not the paper.  Stored readings and their
            # verdicts stay; the checks that could not be bought stay unfinished
            # and the aggregation below cannot present them as passed.
            verification_budget_stop = spent.describe()
            runs.record_run(
                session,
                job=current,
                stage=runs.STAGE_TRANSCRIPTION,
                outcome=runs.OUTCOME_SKIPPED,
                detail={"reason": "VERIFICATION_BUDGET_EXHAUSTED", **verification_budget_stop},
            )
            session.commit()
            transcription_detail = None
        if transcription_detail is not None:
            rows = results.list_for_job(tenant_id, current.id)
        # The page-anchored stage runs after the blind reading it complements:
        # the reading establishes what is on the page, and this stage decides
        # whether that writing earns the awarded mark point.  It is a separate
        # request, a separate prompt and a separate record.
        try:
            adjudication_detail = self._adjudicate(working, rows)
        except BudgetExhausted as spent:
            verification_budget_stop = verification_budget_stop or spent.describe()
            runs.record_run(
                session,
                job=current,
                stage=runs.STAGE_ADJUDICATION,
                outcome=runs.OUTCOME_SKIPPED,
                detail={"reason": "VERIFICATION_BUDGET_EXHAUSTED", **spent.describe()},
            )
            session.commit()
            adjudication_detail = None
        if adjudication_detail is not None:
            rows = results.list_for_job(tenant_id, current.id)
        # Cancellation must be observed between verification stages too: a
        # cancelled job may not keep spending requests, and the rows it produced
        # are discarded exactly as they are during marking.
        if self._cancelled(session, current.id):
            self._discard(session, current.id, created)
            return PipelineOutcome(
                JobState.CANCELLED, {"reason": "cancelled during verification"}
            )
        try:
            double_check = self._double_check(working, rows)
        except BudgetExhausted as spent:
            verification_budget_stop = verification_budget_stop or spent.describe()
            runs.record_run(
                session,
                job=current,
                stage=runs.STAGE_DOUBLE_CHECK,
                outcome=runs.OUTCOME_SKIPPED,
                detail={"reason": "VERIFICATION_BUDGET_EXHAUSTED", **spent.describe()},
            )
            session.commit()
            double_check = {
                "enabled": True,
                "checked": 0,
                "already_checked": 0,
                "disagreements": 0,
                "unverifiable": 0,
                "budget_exhausted": True,
            }
        if self._cancelled(session, current.id):
            self._discard(session, current.id, created)
            return PipelineOutcome(
                JobState.CANCELLED, {"reason": "cancelled during verification"}
            )
        if double_check is not None:
            rows = results.list_for_job(tenant_id, current.id)

        # -- deterministic examination --------------------------------------
        # Every award is examined against its own mathematics and against the
        # policy the scheme states.  Nothing here calls a provider: the solution
        # is derived from the question, the scheme's answer is audited only
        # afterwards, and a definite contradiction keeps that question in review
        # while every other decision stands.
        examination_detail = self._examine(
            working,
            rows,
            reconciliation_report=reconciliation,
        )
        if self._cancelled(session, current.id):
            self._discard(session, current.id, created)
            return PipelineOutcome(
                JobState.CANCELLED, {"reason": "cancelled during examination"}
            )
        if examination_detail.get("enabled"):
            rows = results.list_for_job(tenant_id, current.id)

        # -- evidence gate ----------------------------------------------------
        # A mark whose evidence was never compared with the script is not a
        # verified mark.  The comparison is bought only for the questions the
        # review mode selects, so without this gate a run can finish with every
        # award resting on an unread page — which is how a full-marks award for
        # an answer that was not on the page reached a teacher as an unflagged
        # result (STUDENT_02, Q37b).  Nothing is deducted and no award is
        # changed: the question is sent to a person instead of being presented
        # as decided.
        ungrounded = (
            verification_completeness.awards_without_evidence(
                rows,
                verification_completeness.records_from_rows(
                    results.verifications(current.id)
                ),
            )
            if settings.marking.require_evidence_for_award
            else ()
        )
        if ungrounded:
            by_question = {str(row.question_id): row for row in rows}
            for question_id in ungrounded:
                row = by_question.get(question_id)
                if row is None:
                    continue
                _with_concern(
                    row,
                    code=verification_completeness.CODE_EVIDENCE_NOT_CHECKED,
                    severity=SEVERITY_POSSIBLE,
                    message=(
                        f"{int(row.awarded_marks or 0)} mark(s) are recorded here and "
                        "no check has compared this question's quoted evidence with "
                        "the script, so the award rests on an unverified reading. "
                        "The award was not changed; a person must confirm what is "
                        "written on the page."
                    ),
                )
                row.review_required = True
                row.status = status_for(ProcessingState.NEEDS_REVIEW)
                row.processing_state = ProcessingState.NEEDS_REVIEW.value
            session.commit()
        evidence_gate = {
            "enabled": settings.marking.require_evidence_for_award,
            "questions": len(rows),
            "unverified_awards": len(ungrounded),
            "ungrounded": list(ungrounded)[:20],
        }

        # -- criterion gate ---------------------------------------------------
        # Evidence existence is not criterion satisfaction, and a record the run
        # never wrote is not a passed check.  This gate re-reads the stored
        # verdicts per question at the point of aggregation, so a missing,
        # NOT_RUN, unverifiable or contradicted criterion keeps that question in
        # review even if the stage's own loop failed to flag it.  It never
        # changes an award and never touches another question's verdict.
        criterion_gate = self._criterion_gate(working, rows, results)

        # Every scoreable leaf must have a row.  A leaf with no row is not a zero
        # and not a review item: it is an omission, and a paper whose marks do
        # not add up to the leaves it claims to have marked must not present
        # itself as complete.
        # -- deterministic paper aggregation --------------------------------
        # Parallel execution makes per-question completion observable, so the
        # totals are recomputed from the stored rows in blueprint order.  A paper
        # is complete only when every scoreable leaf has exactly one row and no
        # award exceeds its validated maximum; a total that does not add up is
        # never presented as a finished correction.
        parallel_totals = (
            parallel.aggregate(parallel.build_plan(leaves), rows)
            if working.marking_mode == MODE_PARALLEL
            else None
        )
        missing = omitted_leaves(leaves, rows)
        inconsistency = parallel_totals is not None and not parallel_totals.complete
        if missing or inconsistency:
            reason = (
                "MISSING_SCOREABLE_LEAF"
                if missing
                else "PARALLEL_AGGREGATION_INCOMPLETE"
            )
            detail = {
                "questions": len(leaves),
                "omitted": missing[:20],
                "omitted_count": len(missing),
                "review_mode": policy.mode,
                "marking_mode": working.marking_mode,
                "parallel": parallel_detail,
                "parallel_aggregation": (
                    parallel_totals.describe() if parallel_totals is not None else None
                ),
            }
            runs.record_run(
                session,
                job=current,
                stage=runs.STAGE_INTEGRITY,
                outcome=runs.OUTCOME_REVIEW,
                detail={"reason": reason, **detail},
            )
            session.commit()
            return PipelineOutcome(
                JobState.REVIEW_REQUIRED,
                {
                    "reason": reason,
                    "message": (
                        "Part of the paper has no stored decision, so the marks "
                        "cannot be presented as a complete paper."
                        if missing
                        else "The stored decisions do not aggregate into a "
                        "consistent paper, so no total was presented."
                    ),
                    **detail,
                },
            )
        review_reasons = review_reasons_for(rows)

        marked = sum(1 for row in rows if is_scoreable(row.processing_state))
        detail = {
            "questions": len(leaves),
            "marked": marked,
            # Why each decision either stands without a person or needs one.
            # Derived from the stored rows, so it describes what the database
            # holds rather than what this run meant to store.
            "acceptance": acceptance.summarise(
                rows, floor=settings.marking.min_confidence
            ),
            "unmarked": sum(1 for row in rows if not is_scoreable(row.processing_state)),
            "review_mode": policy.mode,
            "review_reasons": review_reasons[:20],
            "scheme_findings": list(dict.fromkeys(working.scheme_findings))[:20],
            "page_mapping": mapping_detail,
            "transcription": transcription_detail,
            "criterion_adjudication": adjudication_detail,
            "criterion_gate": criterion_gate,
            "double_check": double_check,
            "reconciliation": (
                reconciliation.record() if reconciliation is not None else None
            ),
            "examination": examination_detail,
            "verification_budget": {
                **working.verification_manifest_detail,
                "stopped": verification_budget_stop,
                "operation": _budget_description(
                    session, working.verification_budget_id
                ),
            },
            "marking_budget": _budget_description(
                session, working.marking_budget_id
            ),
            "evidence_gate": evidence_gate,
            "marking_mode": working.marking_mode,
            "parallel": parallel_detail,
            "parallel_aggregation": (
                parallel_totals.describe() if parallel_totals is not None else None
            ),
            "page_coverage": coverage_detail(coverage),
            "coverage_sync": coverage_sync,
        }

        # A reply the pipeline could not parse, or a mark that failed its
        # integrity check, means this run did not validate its own output.  The
        # guard must see that instead of judging the run on totals alone.
        # A transcription disagreement is a failure of this run's own reading, so
        # it fails validation exactly as an integrity finding does: a later stage
        # that happens to balance arithmetically cannot hide it.
        # Only this run's own output can invalidate it: an integrity finding, or a
        # reply the pipeline could not parse.  A *disagreement* is different in
        # kind.  It is a question-level check result that already keeps that one
        # question in review, and folding it into run-level validation let a single
        # disputed reading refuse the whole paper: every question the engine had
        # decided would disappear from the submission's result because another
        # question's reading differed.  Those questions still go to a person; the
        # rest are presented.
        validation_failed = validation_failed_for(rows, working.integrity_findings)
        # A teacher can cancel while the last stage is finishing.  The guard is the
        # point after which the run would start presenting itself, so a cancelled
        # job must not reach it: its rows are discarded like every other stage's.
        if self._cancelled(session, current.id):
            self._discard(session, current.id, created)
            return PipelineOutcome(
                JobState.CANCELLED, {"reason": "cancelled before the result guard"}
            )
        guard = self._apply_guard(
            session=session,
            current=current,
            rows=rows,
            validation_failed=validation_failed,
        )

        # Verification completeness is derived from what was actually recorded,
        # independently of whether the paper's marks are complete.  It is stored
        # on the job so a later reader cannot mistake "completed" for "fully
        # verified".
        paper_verification = verification_completeness.summarise(
            rows,
            verification_completeness.records_from_rows(results.verifications(current.id)),
            # A paper marked while criterion verification was required may not
            # report itself as verified when that check never ran.
            criterion_required=bool(settings.marking.criterion_adjudication_enabled),
        )
        detail["verification"] = paper_verification.describe()
        current.verification_status = paper_verification.status
        if guard is not None:
            # The guard refused to present this run.  The marks may be fully
            # verified, but the result is not the paper's result, so a person
            # decides; presenting it as verified would be false.  A run whose
            # verification already failed keeps that stronger, more specific
            # fact: refusing the marks does not make the contradiction go away.
            if (
                current.verification_status
                != verification_completeness.STATUS_VERIFICATION_FAILED
            ):
                current.verification_status = (
                    verification_completeness.STATUS_REVIEW_REQUIRED
                )
            detail["verification"]["status"] = current.verification_status
            session.commit()
            detail["guard"] = guard
            detail["guard_reason"] = guard_reason_summary(guard)
            return PipelineOutcome(JobState.REVIEW_REQUIRED, detail)
        session.commit()

        if current.paper_hold:
            # The paper itself could not be trusted (its pages are unreadable,
            # duplicated or unprocessed).  That is a paper-level stop even when
            # every question in isolation was accepted: the run presents the
            # accepted decisions as evidence, but it does not finalise, so no
            # reader can treat the paper as corrected.
            detail["paper_hold"] = current.paper_hold
            detail["paper_hold_reason"] = current.paper_hold_reason
            detail["reason"] = "PAPER_HELD"
            return PipelineOutcome(JobState.REVIEW_REQUIRED, detail)
        if review_reasons:
            return PipelineOutcome(JobState.REVIEW_REQUIRED, detail)
        return PipelineOutcome(JobState.FINALIZING, detail)

    # -- stages ----------------------------------------------------------
    def _recover(
        self,
        *,
        session: Session,
        working: _MarkingRun,
        results: ResultRepository,
        leaves: list[tuple[str, int, str | None, str]],
        unresolved: list[tuple[str, int, str | None, str]],
    ) -> dict[str, Any] | None:
        """Retry unusable replies within a bounded, recorded budget."""

        if not unresolved:
            return None
        current = working.job
        missing = [leaf[0] for leaf in unresolved]
        allowed, refusal = recovery.need_recovery(
            missing=missing,
            already_attempted=current.recovery_rounds,
            max_rounds=working.policy.recovery_rounds,
        )
        plan = recovery.plan_recovery(
            missing=missing,
            already_attempted=current.recovery_rounds,
            scheme_questions=len(leaves),
        )
        blocked = refusal or plan.blocked_reason

        recovered = 0
        covered = 0
        chunks_run = 0
        last_error: str | None = None

        if allowed:
            for chunk in plan.chunks:
                if self._cancelled(session, current.id):
                    break
                current.recovery_rounds += 1
                chunks_run += 1
                covered += len(chunk.questions)
                for question_id in chunk.questions:
                    leaf = next(item for item in unresolved if item[0] == question_id)
                    existing = results.get_question(current.id, question_id)
                    try:
                        # The job's selected mode is the provenance of the row;
                        # a recovery request is one sequential per-question call,
                        # which the recovery run record states separately.
                        row, failure = working.mark(
                            leaf, existing=existing, source=working.marking_mode
                        )
                    except RetryablePipelineError:
                        # A provider outage during recovery is the same outage:
                        # the runner parks the job and the budget is intact.
                        raise
                    if failure is not None:
                        last_error = failure
                        continue
                    if row is not None and is_scoreable(row.processing_state):
                        recovered += 1
                session.commit()

        still_unresolved = 0
        for question_id in missing:
            row = results.get_question(current.id, question_id)
            if row is None or is_scoreable(row.processing_state):
                continue
            still_unresolved += 1
            reason = recovery.unresolved_reason(
                chunks_run=chunks_run,
                questions_covered=covered,
                recovered=recovered,
                blocked_reason=blocked,
                error=last_error,
            )
            concerns = [
                concern
                for concern in (row.scheme_concerns or [])
                if concern.get("code") != "RECOVERY_EXHAUSTED"
            ]
            concerns.append({"code": "RECOVERY_EXHAUSTED", "message": reason})
            row.scheme_concerns = concerns
            row.status = status_for(ProcessingState.NEEDS_REVIEW)
            row.processing_state = ProcessingState.NEEDS_REVIEW.value
            row.review_required = True
        session.flush()
        session.commit()

        return {
            "missing": len(missing),
            "chunks": chunks_run,
            "questions_covered": covered,
            "recovered": recovered,
            "still_unresolved": still_unresolved,
            "blocked_reason": blocked,
            "deferred": list(plan.deferred),
            # The job's mode and the mechanism of these requests are different
            # facts: the paper is still the mode it was created for, while each
            # recovery request is a sequential per-question call.
            "mode": working.marking_mode,
            "execution": "SEQUENTIAL",
            "request_source": working.marking_mode,
        }

    # -- parallel mode ----------------------------------------------------
    def _mark_parallel(
        self,
        *,
        session: Session,
        working: _MarkingRun,
        results: ResultRepository,
        targets: list[tuple[str, int, str | None, str]],
        current: CorrectionJob,
    ) -> tuple[dict[str, Any], list[uuid.UUID], list[tuple[str, int, str | None, str]]]:
        """Correct the open questions concurrently, persisting on this thread.

        The shape is deliberate:

        * inputs are built by each worker from its own replica, at the moment the
          task is dispatched, so a dependent sub-question sees the earlier part
          that was accepted in the previous wave;
        * each worker opens its own session and call service, so the provider's
          usage row and credential lease are written on its own connection;
        * the reply comes back to this thread, where ``accept`` parses, validates
          and persists it — one question at a time, in blueprint order — so
          concurrent replies cannot interleave inside one transaction.

        Concurrency is bounded and the same credential pool, project cooldown and
        append-only ledger apply to every request.  A question that fails is
        recorded as failed and does not cancel the rest of the paper.
        """

        plan = parallel.build_plan(targets)
        detail: dict[str, Any] = {"plan": plan.describe()}
        if plan.duplicates:
            raise AppError(
                ErrorCode.CONFIGURATION_ERROR,
                "The blueprint names the same question more than once, so a "
                "parallel pass could persist two decisions for it.",
                details={"duplicates": list(plan.duplicates)},
            )
        if not plan.tasks:
            return detail, [], []

        leaf_by_id = {leaf[0]: leaf for leaf in targets}
        existing = {
            task.question_id: results.get_question(current.id, task.question_id)
            for task in plan.tasks
        }

        # One prompt-version row is created on this thread before any worker
        # starts: concurrent workers would otherwise race to insert the same
        # (prompt, version) pair and one of them would fail on the unique key.
        asset = working.calls.registry.load(
            PROMPT_MARKING, working.marking_prompt_version
        )
        working.calls.prompt_versions.get_or_create(
            prompt_id=asset.prompt_id,
            version=asset.version,
            content_hash=asset.content_hash,
            path=asset.path,
            model_role=asset.model_role,
        )
        session.commit()

        bind = session.get_bind()
        if not isinstance(bind, Engine):
            raise AppError(
                ErrorCode.CONFIGURATION_ERROR,
                "Parallel correction needs a job session bound to a database "
                "engine; a session bound to one shared connection would run the "
                "questions sequentially while reporting them as parallel.",
            )
        factory = sessionmaker(bind=bind, expire_on_commit=False)
        # Quota is counted in the database; this lock makes the read-and-reserve
        # of one lease atomic across this process's worker threads.
        acquire_lock = threading.Lock()
        provider = working.calls.provider
        registry = working.calls.registry
        settings = working.settings
        created: list[uuid.UUID] = []
        unresolved: list[tuple[str, int, str | None, str]] = []

        def request(task: parallel.QuestionTask) -> Any:
            worker_session = factory()
            try:
                calls = ProviderCallService(
                    worker_session,
                    settings,
                    provider,
                    registry,
                    acquire_lock=acquire_lock,
                )
                replica = working.replica(worker_session, calls)
                try:
                    call = replica.call_model(
                        leaf_by_id[task.question_id],
                        prompt_id=PROMPT_MARKING,
                        purpose="marking",
                    )
                except RetryablePipelineError as error:
                    return parallel.RequestFailure(
                        "RetryablePipelineError",
                        str(error),
                        retryable=True,
                    )
                except AppError as error:
                    return parallel.RequestFailure(
                        type(error).__name__,
                        str(error),
                        retryable=error.code in _RETRYABLE,
                    )
                return call, replica.prompt_version
            finally:
                worker_session.close()

        def accept(task: parallel.QuestionTask, reply: Any) -> parallel.TaskOutcome:
            if isinstance(reply, parallel.RequestFailure):
                # Only a retryable failure is offered to the recovery budget.
                # A refusal the provider would repeat is not retried: the run
                # records it, the question stays undecided, and the paper cannot
                # be presented as complete.
                if reply.retryable:
                    unresolved.append(leaf_by_id[task.question_id])
                return parallel.TaskOutcome(
                    question_id=task.question_id,
                    status=parallel.STATUS_FAILED,
                    detail={
                        "error_class": reply.error_class,
                        "message": reply.message,
                        "retryable": reply.retryable,
                    },
                )
            call, prompt_version = reply
            try:
                row, failure = working.accept(
                    leaf=leaf_by_id[task.question_id],
                    call=call,
                    existing=existing[task.question_id],
                    source=MODE_PARALLEL,
                    prompt_version=prompt_version,
                )
            except Exception:
                # Leave the session usable for the remaining questions.  A failed
                # transaction here must not cascade into every later acceptance.
                session.rollback()
                raise
            if row is not None and row.id is not None:
                created.append(row.id)
            if failure is not None:
                # The reply was paid for and stored as unusable; recovery decides
                # later whether another attempt is within its budget.
                unresolved.append(leaf_by_id[task.question_id])
                return parallel.TaskOutcome(
                    question_id=task.question_id,
                    status=parallel.STATUS_UNUSABLE,
                    detail={"reason": failure[:200]},
                )
            session.commit()
            return parallel.TaskOutcome(
                question_id=task.question_id,
                status=parallel.STATUS_ACCEPTED,
                detail={
                    "awarded": int(row.awarded_marks or 0) if row else None,
                    # Per-question cost evidence: the provider's own time and the
                    # time this question waited for a lease.  Both are also stored
                    # on the append-only usage row the call produced.
                    "latency_ms": getattr(call.response, "latency_ms", None),
                    "queue_wait_ms": getattr(call, "queue_wait_ms", None),
                },
            )

        execution = parallel.execute(
            plan,
            request=request,
            accept=accept,
            max_concurrency=max(1, int(settings.marking.parallel_max_concurrency)),
            should_stop=lambda: self._cancelled(session, current.id),
        )
        detail.update(execution.describe())
        detail["concurrency"] = max(1, int(settings.marking.parallel_max_concurrency))
        detail["cancelled"] = execution.cancelled
        accepted = [
            outcome for outcome in execution.outcomes.values() if outcome.accepted
        ]
        detail["provider_latency_ms_total"] = sum(
            int(outcome.detail.get("latency_ms") or 0) for outcome in accepted
        )
        detail["queue_wait_ms_total"] = sum(
            int(outcome.detail.get("queue_wait_ms") or 0) for outcome in accepted
        )

        if not execution.cancelled and execution.requested and not created:
            # Nothing at all reached the database: the paper is not marked, so the
            # job parks honestly instead of presenting an empty run.
            failures = execution.failures()
            if failures and all(failure.detail.get("retryable") for failure in failures):
                raise RetryablePipelineError(
                    "Every parallel question request failed before a reply could be "
                    "stored; nothing was marked and the paper is retried later."
                )
            raise AppError(
                ErrorCode.PROVIDER_UNAVAILABLE,
                "No question of this paper could be corrected: every request "
                "failed and nothing was stored.",
                details={"failures": [failure.detail for failure in failures][:10]},
            )

        return detail, created, unresolved

    # -- page mapping ------------------------------------------------------
    def _map_pages(self, working: _MarkingRun) -> dict[str, Any] | None:
        """Map this script's pages to the approved blueprint before reading it.

        A blind reading is independent only if the *page* it reads was chosen
        without asking the marking pass.  With no stored mapping the selector
        falls back to the pages this run's own quotations cite, and the reading is
        recorded as circular: it confirms what is on that page, not that the page
        is the one the question is on, which is enough to keep every question in
        front of a person.  Mapping is deterministic when the page carries text
        labels and one model call per page when it does not, and it is a property
        of the document and blueprint version, so it is taken once and reused.

        Nothing here changes an award and nothing here blocks the paper: a mapping
        that cannot be taken leaves the questions to the citation fallback exactly
        as they were.
        """

        from ...documents.mapping import PageQuestionMapper

        current = working.job
        settings = working.settings
        session = working.session
        pages = list(working.readable)
        if not pages:
            return None
        if (
            not settings.marking.require_evidence_for_award
            or int(settings.marking.evidence_check_max_questions) <= 0
        ):
            return None
        tenant_id = current.tenant_id
        document_ids = sorted({page.document_id for page in pages})
        # A mapping is only reused when the document records itself fully mapped.
        # A partial mapping means some pages were never located — usually because
        # the image mapper failed on them — and treating that as final would freeze
        # the paper's coverage gap forever: every later attempt would report the
        # same unmapped pages and no attempt could close them.
        document_ids = pending_mapping_documents(session, tenant_id, document_ids)
        if not document_ids:
            return {"status": "ALREADY_MAPPED", "documents": 0}

        mapper = PageQuestionMapper(
            session, settings, working.storage, provider_calls=working.calls
        )
        outcomes: list[dict[str, Any]] = []
        for document_id in document_ids:
            try:
                result = mapper.map(tenant_id, document_id, current.blueprint_version_id)
            except AppError as error:
                # A mapping the mapper refuses is recorded, never guessed; the
                # marking pass's own attribution stays the only page source.
                session.rollback()
                outcomes.append(
                    {
                        "document_id": str(document_id),
                        "status": "UNAVAILABLE",
                        "reason": error.code.value,
                    }
                )
                continue
            outcomes.append(
                {
                    "document_id": str(document_id),
                    "status": result.status,
                    "mappings": len(result.mappings),
                    "reasons": list(result.reasons)[:10],
                }
            )
        session.commit()
        unavailable = [item for item in outcomes if item["status"] == "UNAVAILABLE"]
        runs.record_run(
            session,
            job=current,
            stage=runs.STAGE_MAPPING,
            outcome=runs.OUTCOME_REVIEW if unavailable else runs.OUTCOME_OK,
            detail={"documents": len(document_ids), "results": outcomes},
        )
        session.commit()
        return {"documents": len(document_ids), "results": outcomes}

    def _read_blind(
        self,
        working: _MarkingRun,
        *,
        target: transcription.TranscriptionTarget,
        leaf: tuple[str, int, str | None, str],
        pages: list[DocumentPage],
        batch: transcription_batch.ReadingBatch | None,
        incoming: dict[str, _BlindReading],
        attempted: set[tuple[str, ...]],
        batch_log: list[dict[str, Any]],
        counts: dict[str, Any],
    ) -> _BlindReading:
        """This question's reading, sharing a request when the page set allows.

        A group is attempted once per execution.  Every member's reading is left
        in ``incoming``; a member the reply did not cover keeps no entry and is
        given its own request when the loop reaches it, so one unusable entry
        costs one request rather than the group.  A group of one is the
        single-question request this stage has always made, unchanged.
        """

        question_id = target.question_id
        if batch is not None and batch.shared and batch.question_ids not in attempted:
            attempted.add(batch.question_ids)
            readings, reply = working.read_blind_batch(batch, pages=pages)
            counts["batch_requests"] += 1
            counts["batch_questions"] += len(readings)
            counts["batch_fallbacks"] += len(reply.retry)
            batch_log.append({**batch.describe(), **reply.describe()})
            incoming.update(readings)
            reading = incoming.pop(question_id, None)
            if reading is not None:
                return reading
        return working.read_blind(leaf, pages=pages)

    # -- independent double check -----------------------------------------
    def _transcribe(
        self, working: _MarkingRun, rows: list[QuestionResult]
    ) -> dict[str, Any] | None:
        """A blind second reading of selected answers.  It never re-marks.

        The reader sees the pages and the question, not the marks, the scheme or
        the answer the first pass extracted.  A difference is evidence that the
        extraction is unproven; the award stays as recorded and a person decides.
        A question whose pages cannot be established — or whose images would
        exceed the request budget — is recorded as unavailable rather than sent
        an arbitrary page or the whole script.  An unavailable reading is never
        agreement: the zero it would have checked goes to a person.
        """

        settings = working.settings
        policy = working.policy
        session = working.session
        current = working.job
        # The evidence promise ("no award is decided until its quotations were
        # compared with the script") is not a review mode's sample: it needs a
        # reading per awarded question, bounded by the operator's coverage budget.
        # A mode's ``transcription_budget`` still buys the extra readings its risk
        # signals ask for.
        coverage_budget = (
            int(settings.marking.evidence_check_max_questions)
            if settings.marking.require_evidence_for_award
            else 0
        )
        if not settings.marking.transcription_enabled or (
            policy.transcription_budget <= 0 and coverage_budget <= 0
        ):
            # A skipped stage is recorded, not merely absent: an auditor must be
            # able to tell "not bought" from "crashed before recording".
            runs.record_run(
                session,
                job=current,
                stage=runs.STAGE_TRANSCRIPTION,
                outcome=runs.OUTCOME_SKIPPED,
                detail={
                    "reason": (
                        "transcription is disabled by configuration"
                        if not settings.marking.transcription_enabled
                        else f"review mode {policy.mode} buys no independent reading"
                    ),
                    "evidence_coverage_budget": coverage_budget,
                    **policy.describe(),
                },
            )
            session.commit()
            return None
        existing = set(
            session.scalars(
                select(VerificationResult.question_id).where(
                    VerificationResult.job_id == current.id,
                    VerificationResult.kind == "TRANSCRIPTION",
                )
            )
        )
        # What the marking pass claims to have read, per question: its recorded
        # answer and every quotation it awarded against.  A question with no
        # answer line has only quotations, which is exactly the shape of the Q6
        # defect.  Built before selection because those readings are themselves
        # risk evidence: a bare number quoted as the final answer of a zero, or a
        # long signed sum with no bracket, is where a misread hides.
        quotes: dict[str, list[str]] = {}
        # The same quotations with the mark point each one was awarded against,
        # so the support layer can compare a final answer with the scheme's own
        # answer instead of with another mark's.  A quotation stored before the
        # link existed stays unlinked, which the support layer reports rather
        # than guessing.
        quote_pairs: dict[str, list[tuple[str, str | None]]] = {}
        criteria_by_id: dict[Any, Any] = {
            criterion.id: criterion
            for criteria in working.criteria_by_question.values()
            for criterion in criteria
        }
        expected_by_question: dict[str, dict[str, str]] = {
            question_id: {
                str(criterion.code): str(criterion.expected_answer).strip()
                for criterion in criteria
                if (getattr(criterion, "expected_answer", "") or "").strip()
            }
            for question_id, criteria in working.criteria_by_question.items()
        }
        row_ids = [row.id for row in rows]
        # Only the quotations an **award** rests on are evidence for the award.
        # The marking pass also quotes the script when it withholds a mark, and
        # those quotations are why it withheld: failing a question because a
        # withheld mark's quotation does not match the scheme (or the reader)
        # was one of the two causes of the false failures this change removes.
        awarded_criteria: dict[Any, set[Any]] = {}
        if row_ids:
            for result in session.scalars(
                select(CriterionResult).where(
                    CriterionResult.question_result_id.in_(row_ids),
                    CriterionResult.awarded.is_(True),
                )
            ):
                if result.criterion_id is not None:
                    awarded_criteria.setdefault(result.question_result_id, set()).add(
                        result.criterion_id
                    )
        if row_ids:
            for stored in session.scalars(
                select(MarkingEvidence).where(
                    MarkingEvidence.question_result_id.in_(row_ids),
                    MarkingEvidence.kind == "QUOTE",
                )
            ):
                owner = next(
                    (row for row in rows if row.id == stored.question_result_id), None
                )
                if owner is not None and (stored.quote or "").strip():
                    quotes.setdefault(owner.question_id, []).append(stored.quote or "")
                    if stored.criterion_id is not None and stored.criterion_id not in (
                        awarded_criteria.get(stored.question_result_id) or set()
                    ):
                        continue
                    criterion = criteria_by_id.get(stored.criterion_id)
                    quote_pairs.setdefault(owner.question_id, []).append(
                        (
                            stored.quote or "",
                            str(criterion.code) if criterion is not None else None,
                        )
                    )
        # What each question's marking pass claims to have read, so a quotation
        # can be recognised as a neighbouring question's answer rather than this
        # one's evidence.
        recorded_by_question = {
            row.question_id: transcription.recorded_readings(
                row.student_answer, quotes.get(row.question_id, ())
            )
            for row in rows
        }
        # One ranking, so the questions that are selected and the ones that are
        # not are ordered by the same evidence and the run can report both.
        ranking = transcription.rank_transcription_targets(
            rows, readings=quotes, skip=existing
        )
        risk_targets = ranking[: policy.transcription_budget]
        covered_evidence = set(
            session.scalars(
                select(VerificationResult.question_id).where(
                    VerificationResult.job_id == current.id,
                    VerificationResult.kind == "EVIDENCE",
                )
            )
        )
        coverage = transcription.evidence_coverage_targets(
            rows,
            covered=covered_evidence,
            budget=coverage_budget,
            ranking=ranking,
        )
        selected = {target.question_id for target in risk_targets}
        targets = risk_targets + [
            target for target in coverage if target.question_id not in selected
        ]

        counts = {
            "agreements": 0,
            "differences": 0,
            "absent": 0,
            "unverifiable": 0,
            "not_independent": 0,
            "unknown_independence": 0,
            "unavailable": 0,
            "page_unverified": 0,
            "unverified_award": 0,
            "evidence_failures": 0,
            "evidence_unverified": 0,
            # Which layer of the evidence contract failed, so a run's summary
            # distinguishes a misread from a misattributed page from a wrong mark.
            "evidence_wrong_question": 0,
            "evidence_unsupported": 0,
            # Zeros the independent reading contradicts, and zeros it may
            # contradict: an answer present but not awarded is a different
            # defect from an answer absent.
            "answers_missed": 0,
            "answers_maybe_missed": 0,
            # How the readings were bought: shared requests, the questions they
            # carried, and questions the reply left out and had to be bought
            # again on their own.
            "batch_requests": 0,
            "batch_questions": 0,
            "batch_fallbacks": 0,
        }
        if not targets:
            return {
                "enabled": True,
                "checked": 0,
                "evidence_required": len(coverage),
                "disagreements": [],
                **counts,
            }

        disagreements: list[str] = []
        page_sources: dict[str, dict[str, object]] = {}
        prompt_version: str | None = None
        by_id = {row.question_id: row for row in rows}
        pages_by_id = {str(page.id): page for page in working.readable}
        mapped, cited, owners = working._transcription_page_maps(rows)
        page_limit = int(settings.marking.transcription_max_pages)
        # All the models that marked anything in this job, and the one that
        # produced each question's accepted reply: independence is decided from
        # those identities, never from the configured chain.
        marking_models, marking_model_by_question = working.marking_model_identities(
            rows
        )
        # Every question's pages are resolved before the first request, so the
        # questions that could share a request can be seen: a batch is only ever a
        # group whose page sets are identical, never two questions on two pages.
        selections: dict[str, transcription.PageSelection] = {}
        for target in targets:
            if by_id.get(target.question_id) is None:
                continue
            if working.leaf_by_question.get(target.question_id) is None:
                continue
            selections[target.question_id] = _select_transcription_pages(
                target.question_id,
                pages=working.readable,
                mapped=mapped,
                citations=cited,
                owners=owners,
                page_limit=page_limit,
            )
        batch_limit = int(
            getattr(settings.marking, "transcription_batch_max_questions", 1) or 1
        )
        batches = transcription_batch.plan_batches(
            [
                (
                    target.question_id,
                    selections[target.question_id].page_ids,
                    selections[target.question_id].page_indices,
                )
                for target in targets
                if target.question_id in selections
                and selections[target.question_id].available
            ],
            max_questions=batch_limit,
        )
        batch_of = {
            question_id: batch for batch in batches for question_id in batch.question_ids
        }
        # Readings taken by a shared request, and the groups already attempted, so
        # a member the reply left out gets its own request rather than re-buying
        # the whole group.
        incoming: dict[str, _BlindReading] = {}
        attempted_batches: set[tuple[str, ...]] = set()
        batch_log: list[dict[str, Any]] = []
        for target in targets:
            if self._cancelled(session, current.id):
                break
            row = by_id.get(target.question_id)
            leaf = working.leaf_by_question.get(target.question_id)
            if row is None or leaf is None:
                continue
            recorded = transcription.recorded_readings(
                row.student_answer, quotes.get(target.question_id, ())
            )
            selection = selections.get(
                target.question_id
            ) or _select_transcription_pages(
                target.question_id,
                pages=working.readable,
                mapped=mapped,
                citations=cited,
                owners=owners,
                page_limit=page_limit,
            )
            page_sources[target.question_id] = selection.as_dict()
            unavailable: str | None = (
                None if selection.available else (selection.reason or "NO_PAGE_MAPPING")
            )
            chosen: list[DocumentPage] = []
            if unavailable is None:
                chosen = [
                    pages_by_id[page_id]
                    for page_id in selection.page_ids
                    if page_id in pages_by_id
                ]
                if not chosen:
                    unavailable = "NO_PAGE_IMAGE"
            if unavailable is not None:
                # No request is spent on a question nobody can locate, and the
                # question is not silently accepted either: the reading is
                # recorded as unavailable and the award goes to a person.
                counts["unavailable"] += 1
                working._persist_verifications(
                    row.question_id,
                    VerificationOutcome(review_required=False, reasons=[], records=[]),
                    [
                        VerificationRecord(
                            kind="TRANSCRIPTION",
                            status="UNVERIFIABLE",
                            detail={
                                "status": "UNAVAILABLE",
                                "reason": unavailable,
                                "page_source": selection.source,
                                "pages": list(selection.page_indices),
                                "original_answer": row.student_answer,
                                "recorded": recorded,
                                "selection": list(target.reasons),
                                "ranking": {
                                    "rank": target.rank,
                                    "score": target.score,
                                    "signals": list(target.signals),
                                },
                            },
                        )
                    ],
                )
                _with_concern(
                    row,
                    code="TRANSCRIPTION_UNAVAILABLE",
                    severity=SEVERITY_POSSIBLE,
                    message=(
                        "An independent reading of this question could not be "
                        f"taken ({unavailable}). The award rests on an unverified "
                        "extraction, so a person must confirm what is written."
                    ),
                )
                row.review_required = True
                row.status = status_for(ProcessingState.NEEDS_REVIEW)
                row.processing_state = ProcessingState.NEEDS_REVIEW.value
                session.commit()
                continue
            try:
                reading = self._read_blind(
                    working,
                    target=target,
                    leaf=leaf,
                    pages=chosen,
                    batch=batch_of.get(target.question_id),
                    incoming=incoming,
                    attempted=attempted_batches,
                    batch_log=batch_log,
                    counts=counts,
                )
            except AppError as error:
                # No model is permitted to read a script blindly, so the reading
                # was not bought.  That is a fact about this run, not a reason to
                # discard a paper that was already marked: the question is
                # recorded as unverified and sent to a person, exactly as an
                # unlocatable page is.  Silently borrowing the marking model here
                # would make the "independent" reading the same model that
                # produced the marks.
                # A page set that cannot be sent without losing a page is a fact
                # about the pages, not about the provider, and it is deterministic:
                # the same pages will be the same size on every attempt.  It must be
                # classified before the retryable test, because the budget refusal
                # carries CONFIGURATION_ERROR and would otherwise be retried until
                # the attempts ran out instead of being recorded as unavailable.
                image_refused = error.details.get("reason") == "IMAGE_BUDGET"
                if not image_refused and error.code in _RETRYABLE:
                    raise RetryablePipelineError(str(error)) from error
                unavailable = (
                    f"IMAGE_PAYLOAD_REFUSED:{error.message[:200]}"
                    if image_refused
                    else f"TRANSCRIPTION_UNAVAILABLE:{error.code.value}"
                )
                counts["unavailable"] += 1
                detail: dict[str, Any] = {
                    "status": "UNAVAILABLE",
                    "reason": unavailable,
                    "page_source": selection.source,
                    "pages": list(selection.page_indices),
                    "original_answer": row.student_answer,
                    "recorded": recorded,
                    "selection": list(target.reasons),
                }
                if image_refused:
                    detail["ranking"] = {
                        "rank": target.rank,
                        "score": target.score,
                        "signals": list(target.signals),
                    }
                    # The refusal is about particular pages, so it is recorded
                    # with them: a reviewer sees which page could not be sent and
                    # the limit it exceeded, instead of one sentence repeated on
                    # every question.  The finding is question-scoped because only
                    # this question's page set was refused.
                    refusal = page_coverage.image_budget_finding(
                        question_ids=(row.question_id,),
                        pages=error.details.get("pages")
                        or list(selection.page_indices),
                        budget_bytes=int(error.details.get("budget_bytes") or 0),
                    )
                    detail["image_budget"] = refusal.detail
                else:
                    detail["message"] = str(error)[:400]
                working._persist_verifications(
                    row.question_id,
                    VerificationOutcome(review_required=False, reasons=[], records=[]),
                    [
                        VerificationRecord(
                            kind="TRANSCRIPTION",
                            status="UNVERIFIABLE",
                            detail=detail,
                        )
                    ],
                )
                _with_concern(
                    row,
                    code="TRANSCRIPTION_UNAVAILABLE",
                    severity=SEVERITY_POSSIBLE,
                    message=(
                        "An independent reading of this question could not be "
                        f"taken ({unavailable}). The award rests on an unverified "
                        "extraction, so a person must confirm what is written."
                        if image_refused
                        else (
                            "An independent reading of this question could not be "
                            "taken, because no model is permitted to perform it. "
                            "The award rests on an unverified extraction, so a "
                            "person must confirm what is written. "
                            f"{error.message}"
                        )
                    ),
                )
                row.review_required = True
                row.status = status_for(ProcessingState.NEEDS_REVIEW)
                row.processing_state = ProcessingState.NEEDS_REVIEW.value
                session.commit()
                continue
            prompt_version = prompt_version or reading.prompt_version
            transcript = reading.transcript
            confidence = reading.confidence
            evidence_status = reading.evidence_status
            images = reading.images

            if evidence_status == "ILLEGIBLE":
                comparison = transcription_compare.Comparison(
                    transcription.STATUS_UNVERIFIABLE
                )
            else:
                comparison = transcription_compare.compare_readings(recorded, transcript)
            status = comparison.status
            # Four separate questions, so a verdict can say which one failed:
            # does the text exist, does it belong to this question, does it
            # assert the scheme's answer, and — separately, elsewhere — does the
            # work earn the criterion.  This costs no extra request: the reading
            # was taken without the scheme or the award, and a reading that
            # *disagrees* with the marking pass cannot establish absence.
            others = tuple(
                text
                for other_id, texts in recorded_by_question.items()
                if other_id != target.question_id
                for text in texts
            )
            assessment = evidence_support.assess_question(
                quote_pairs.get(target.question_id, ()),
                transcript=transcript,
                reading_status=status,
                evidence_status=evidence_status,
                other_question_texts=others,
                expected_answers=expected_by_question.get(target.question_id, {}),
            )
            evidence_verdict = assessment.status
            evidence_checks = evidence_check.check_quotes(
                quotes.get(target.question_id, ()),
                transcript,
                evidence_status=evidence_status,
            )
            # The mirror of a false pass: an independent reading can show the
            # answer while the marking pass awarded nothing for it.  A zero is
            # then not evidence that nothing was written.
            missed_answer = evidence_support.missing_final_answer(
                transcript,
                expected_answers=tuple(
                    expected_by_question.get(target.question_id, {}).values()
                ),
                awarded=int(row.awarded_marks or 0),
            )
            page_confidence = transcription.page_confidence(selection.source)
            marking_model = (
                marking_model_by_question.get(target.question_id, "")
                or (current.primary_model or "").strip()
            )
            answering_model = (reading.model or "").strip()
            # The identity of the model that actually answered decides whether
            # this is an independent reading: a different model is independent, a
            # marking model is only a prompt check, and an unreported model is
            # unknown rather than assumed.
            independence = transcription.classify_independence(
                answering_model, marking_models
            )
            if independence == transcription.INDEPENDENCE_PROMPT:
                counts["not_independent"] += 1
            if independence == transcription.INDEPENDENCE_UNKNOWN:
                counts["unknown_independence"] += 1
            working._persist_verifications(
                row.question_id,
                VerificationOutcome(review_required=False, reasons=[], records=[]),
                [
                    VerificationRecord(
                        kind="EVIDENCE",
                        status=evidence_verdict,
                        detail={
                            "quotes": [item.describe() for item in evidence_checks][:20],
                            "quote_count": len(evidence_checks),
                            "layers": [layer.describe() for layer in assessment.layers][
                                :30
                            ],
                            "failed_layer": assessment.failed_layer,
                            "unverifiable_layer": assessment.unverifiable_layer,
                            "criterion_codes": list(assessment.codes),
                            "missed_answer": missed_answer.describe(),
                            "images": images,
                            "evidence_status": evidence_status,
                            "comparison": status,
                            "page_source": selection.source,
                            "pages": list(selection.page_indices),
                            "model": reading.model,
                            "usage_id": str(reading.usage_id) if reading.usage_id else None,
                            "batch": list(reading.batch),
                        },
                    ),
                    VerificationRecord(
                        kind="TRANSCRIPTION",
                        status=status,
                        detail={
                            "original_answer": row.student_answer,
                            "recorded": recorded,
                            "transcript": transcript,
                            "images": images,
                            "evidence_status": evidence_status,
                            "confidence": confidence,
                            "comparison": status,
                            "differences": [
                                difference.as_dict()
                                for difference in comparison.differences
                            ],
                            "independence": independence,
                            "marking_model": marking_model,
                            "marking_models": sorted(marking_models),
                            "selection": list(target.reasons),
                            "ranking": {
                                "rank": target.rank,
                                "score": target.score,
                                "signals": list(target.signals),
                            },
                            "page_source": selection.source,
                            "page_confidence": page_confidence,
                            "pages": list(selection.page_indices),
                            "model": reading.model,
                            "prompt_version": prompt_version,
                            "usage_id": str(reading.usage_id) if reading.usage_id else None,
                            # The other questions this request read, so a shared
                            # reading is visible as shared in the verdict.
                            "batch": list(reading.batch),
                            # The reply as it arrived, so the finding can be
                            # audited without the provider's logs.
                            "raw_response": reading.raw_text,
                        },
                    )
                ],
            )
            if independence != transcription.INDEPENDENCE_MODEL:
                # Two calls to one model with different wording is not an
                # independent reading; an unreported model cannot be shown to be
                # one either.  The check is recorded as what it is.
                if independence == transcription.INDEPENDENCE_PROMPT:
                    _with_concern(
                        row,
                        code="TRANSCRIPTION_NOT_INDEPENDENT",
                        severity=SEVERITY_POSSIBLE,
                        message=(
                            "The second reading was given by "
                            f"{answering_model or 'the model that marked this paper'}, "
                            "which is not independent of the marking pass: it verifies "
                            "the prompt, not the reading. A person must confirm the "
                            "transcription."
                        ),
                    )
                else:
                    _with_concern(
                        row,
                        code="TRANSCRIPTION_INDEPENDENCE_UNKNOWN",
                        severity=SEVERITY_POSSIBLE,
                        message=(
                            "The provider did not report which model produced the "
                            "second reading, so this run cannot show that the reading "
                            "is independent of the marking pass. A person must confirm "
                            "the transcription."
                        ),
                    )
                row.review_required = True
                row.status = status_for(ProcessingState.NEEDS_REVIEW)
                row.processing_state = ProcessingState.NEEDS_REVIEW.value
            awarded = int(row.awarded_marks or 0)
            if status == transcription.STATUS_AGREES:
                counts["agreements"] += 1
            elif status == transcription.STATUS_ABSENT:
                counts["absent"] += 1
            elif status == transcription.STATUS_DIFFERS:
                counts["differences"] += 1
                disagreements.append(row.question_id)
            else:
                counts["unverifiable"] += 1
            # The outcome policy is a pure function so it can be read and tested
            # without a provider: it names every concern this outcome raises, and
            # nothing else in this loop can raise one.
            concerns = transcription.outcome_concerns(
                status, awarded=awarded, page_confidence=page_confidence
            )
            if awarded and (
                transcription.CONCERN_UNVERIFIED in concerns
                or transcription.CONCERN_NO_READING in concerns
            ):
                counts["unverified_award"] += 1
            if transcription.CONCERN_PAGE_UNVERIFIED in concerns:
                counts["page_unverified"] += 1
            for code in concerns:
                severity, message = _transcription_concern(
                    code,
                    awarded=awarded,
                    kinds=", ".join(comparison.kinds) or "DIFFERENT_READING",
                    recorded=recorded,
                    transcript=transcript,
                    source=selection.source,
                )
                _with_concern(row, code=code, severity=severity, message=message)
            if concerns:
                # One concern is enough to put the question in front of a person.
                # The award, the student answer and the evidence are untouched: a
                # transcription can only add a reason to look.
                row.review_required = True
                row.status = status_for(ProcessingState.NEEDS_REVIEW)
                row.processing_state = ProcessingState.NEEDS_REVIEW.value
            if evidence_verdict == evidence_support.STATUS_FAIL:
                # The award rests on support that is not there, or is another
                # question's, or states mathematics the scheme contradicts.
                # Whichever layer failed is named, because they need different
                # corrections: a misread, a misattributed page, or a wrong mark.
                counts["evidence_failures"] += 1
                code, layer_counts, message = _evidence_failure(assessment)
                counts[layer_counts] += 1
                _with_concern(
                    row, code=code, severity=SEVERITY_DEFINITE, message=message
                )
                row.review_required = True
                row.status = status_for(ProcessingState.NEEDS_REVIEW)
                row.processing_state = ProcessingState.NEEDS_REVIEW.value
            elif evidence_verdict == evidence_support.STATUS_UNVERIFIABLE and awarded:
                counts["evidence_unverified"] += 1
                _with_concern(
                    row,
                    code="EVIDENCE_UNVERIFIED",
                    severity=SEVERITY_POSSIBLE,
                    message=(
                        "The evidence behind this award could not be checked against "
                        "an independent reading, so the quotation is unverified. "
                        f"{_evidence_unverified_reason(assessment)}"
                    ),
                )
                row.review_required = True
                row.status = status_for(ProcessingState.NEEDS_REVIEW)
                row.processing_state = ProcessingState.NEEDS_REVIEW.value
            if missed_answer.status == evidence_support.FAILED:
                # The independent reading contains the scheme's answer and the
                # marking pass awarded nothing for it.  Presenting that as a
                # confident zero would hide an extraction that missed the answer.
                counts["answers_missed"] += 1
                _with_concern(
                    row,
                    code="ANSWER_NOT_AWARDED",
                    severity=SEVERITY_DEFINITE,
                    message=(
                        "The independent reading contains the answer the scheme "
                        "prints, but no mark was awarded for it. The award was not "
                        "changed; a person must decide whether the answer is on the "
                        "script and whether the mark is due."
                    ),
                )
                row.review_required = True
                row.status = status_for(ProcessingState.NEEDS_REVIEW)
                row.processing_state = ProcessingState.NEEDS_REVIEW.value
            elif missed_answer.reason == "EXPECTED_ANSWER_MAY_BE_PRESENT":
                counts["answers_maybe_missed"] += 1
                _with_concern(
                    row,
                    code="ANSWER_MAY_BE_MISSED",
                    severity=SEVERITY_POSSIBLE,
                    message=(
                        "The independent reading shows part of the answer the scheme "
                        "prints while no mark was awarded, which can mean the "
                        "extraction missed the answer rather than that it is absent."
                    ),
                )
                row.review_required = True
                row.status = status_for(ProcessingState.NEEDS_REVIEW)
                row.processing_state = ProcessingState.NEEDS_REVIEW.value
            # One verdict, one durable record: a crash after this point must not
            # make the next execution pay for the same reading again.
            session.commit()

        session.flush()
        runs.record_run(
            session=session,
            job=current,
            stage=runs.STAGE_TRANSCRIPTION,
            outcome=(
                runs.OUTCOME_REVIEW
                if counts["differences"]
                or counts["unavailable"]
                or counts["page_unverified"]
                or counts["unverified_award"]
                or counts["evidence_failures"]
                or counts["evidence_unverified"]
                else runs.OUTCOME_OK
            ),
            prompt_version=prompt_version,
            detail={
                **policy.describe(),
                "candidates": len(targets),
                "evidence_coverage": {
                    "budget": coverage_budget,
                    "required": len(coverage),
                    "already_checked": len(covered_evidence),
                },
                **counts,
                "selection": {
                    target.question_id: list(target.reasons) for target in targets
                },
                # The whole queue, not only the questions that were bought: an
                # operator can see why a question was or was not worth a reading.
                "ranking": [
                    {
                        "rank": item.rank,
                        "question_id": item.question_id,
                        "score": item.score,
                        "signals": list(item.signals),
                        "max_marks": item.max_marks,
                    }
                    for item in ranking
                ],
                "page_sources": page_sources,
                # How the readings were bought: one record per shared request, with
                # what it returned and which questions it left out.
                "batches": batch_log,
                "batch_limit": batch_limit,
                "image_cache": working.page_image_cache.describe(),
            },
        )
        session.commit()
        return {
            "enabled": True,
            "checked": len(targets),
            "evidence_required": len(coverage),
            "disagreements": disagreements,
            **counts,
        }

    # -- page-anchored criterion adjudication ------------------------------
    def _adjudication_claim(
        self,
        result: CriterionResult,
        criteria_by_id: dict[Any, Any],
        quotes: dict[Any, list[str]],
    ) -> criterion_adjudication.CriterionClaim:
        """One awarded mark point, stated as a claim about the page."""

        criterion = criteria_by_id.get(result.criterion_id)
        ordinal = getattr(criterion, "ordinal", None)
        code = str(getattr(criterion, "code", result.code))
        marks = int(getattr(criterion, "marks", 0) or 0)
        return criterion_adjudication.CriterionClaim(
            reference=criterion_identity.criterion_reference(
                code, int(ordinal) if ordinal is not None else 0
            ),
            code=code,
            marks=marks,
            description=str(getattr(criterion, "description", "") or ""),
            # The mark point was awarded, so the claim is that its own marks
            # were earned.  The question-level award is not compared with a
            # single mark point's value: a method mark is not the total.
            awarded_marks=marks,
            expected_answer=(
                str(getattr(criterion, "expected_answer", None) or "").strip() or None
            ),
            required_evidence=(
                str(getattr(criterion, "required_evidence", None) or "").strip() or None
            ),
            award_conditions=(
                str(getattr(criterion, "award_conditions", None) or "").strip() or None
            ),
            withhold_conditions=(
                str(getattr(criterion, "withhold_conditions", None) or "").strip() or None
            ),
            justification=tuple(quotes.get(result.criterion_id, ())[:4]),
        )

    def _apply_adjudication_concern(
        self,
        row: QuestionResult,
        status: str,
        *,
        purpose: str,
        references: list[str],
    ) -> None:
        """Route one adjudication verdict to the review flag it earns.

        It never changes an award.  A contradicted criterion and an unverified
        one are different findings, so they carry different codes; neither is
        ever a silent acceptance.
        """

        if purpose == "ANSWER_PRESENCE":
            signal = criterion_adjudication.answer_presence_signal(status)
            if signal is None:
                return
            code, severity, message = signal
            _with_concern(row, code=code, severity=severity, message=message)
        else:
            decision = criterion_adjudication.gate(
                int(row.awarded_marks or 0), status, required=True
            )
            if not decision.requires_review:
                return
            severity = (
                SEVERITY_DEFINITE
                if decision.status == criterion_adjudication.VERDICT_FAIL
                else SEVERITY_POSSIBLE
            )
            message = decision.message
            if references:
                message += " Mark points: " + ", ".join(references) + "."
            _with_concern(row, code=decision.code, severity=severity, message=message)
        row.review_required = True
        row.status = status_for(ProcessingState.NEEDS_REVIEW)
        row.processing_state = ProcessingState.NEEDS_REVIEW.value

    def _record_not_run(
        self,
        working: _MarkingRun,
        row: QuestionResult,
        *,
        reason: str,
        references: list[str],
        purpose: str = "CRITERION",
        failure: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Store that adjudication did not run, and send the question to a person.

        An absent check is never recorded by omission: the row gets an explicit
        ``NOT_RUN`` record, so aggregation can see that this criterion has no
        verdict instead of finding nothing and assuming there was nothing to
        check.
        """

        now = utcnow().isoformat()
        payload = {
            "status": criterion_adjudication.VERDICT_NOT_RUN,
            "purpose": purpose,
            "question_id": row.question_id,
            "reason": reason,
            "reference": list(references),
            "failure": failure,
            "started_at": now,
            "finished_at": now,
            **(detail or {}),
        }
        working._persist_verifications(
            row.question_id,
            VerificationOutcome(review_required=False, reasons=[], records=[]),
            [
                VerificationRecord(
                    kind=criterion_adjudication.KIND,
                    status=criterion_adjudication.VERDICT_NOT_RUN,
                    detail=payload,
                )
            ],
        )
        self._apply_adjudication_concern(
            row,
            criterion_adjudication.VERDICT_NOT_RUN,
            purpose=purpose,
            references=references,
        )

    def _adjudicate(
        self, working: _MarkingRun, rows: list[QuestionResult]
    ) -> dict[str, Any] | None:
        """Verify each award against the original page, criterion by criterion.

        The blind reading says what the page *looks like*; this stage says
        whether what is written earns the mark.  It sees the page, the rubric
        and the award as a claim — not the marking pass's transcription — and a
        model permitted for independent review, never the marking model.

        Nothing here changes an award.  A verdict of ``FAIL``, ``UNVERIFIABLE``,
        ``NOT_RUN`` or a missing record sends the question to a person, and a
        criterion the budget could not buy is recorded as not run rather than
        left to look passed.
        """

        settings = working.settings
        session = working.session
        current = working.job
        required = bool(settings.marking.criterion_adjudication_enabled)
        # Stored on the job, because approval must read what this paper required
        # when it was marked, not what the deployment is configured to require
        # today.
        current.criterion_adjudication_status = "REQUIRED" if required else "NOT_REQUIRED"
        if not required:
            runs.record_run(
                session,
                job=current,
                stage=runs.STAGE_ADJUDICATION,
                outcome=runs.OUTCOME_SKIPPED,
                detail={"reason": "criterion adjudication is disabled by configuration"},
            )
            session.commit()
            return None

        budget = int(settings.marking.criterion_adjudication_max_questions)
        question_by_row = {row.id: row.question_id for row in rows}
        criteria_by_id: dict[Any, Any] = {
            criterion.id: criterion
            for criteria in working.criteria_by_question.values()
            for criterion in criteria
        }
        awarded: dict[str, list[CriterionResult]] = defaultdict(list)
        row_ids = [row.id for row in rows]
        if row_ids:
            for result in session.scalars(
                select(CriterionResult).where(
                    CriterionResult.question_result_id.in_(row_ids),
                    CriterionResult.awarded.is_(True),
                )
            ):
                owner = question_by_row.get(result.question_result_id)
                if owner is not None:
                    awarded[owner].append(result)
        quotes: dict[Any, list[str]] = defaultdict(list)
        bboxes: dict[Any, tuple[Any, dict[str, Any]]] = {}
        if row_ids:
            for item in session.scalars(
                select(MarkingEvidence).where(
                    MarkingEvidence.question_result_id.in_(row_ids),
                    MarkingEvidence.kind == "QUOTE",
                )
            ):
                if item.criterion_id is None:
                    continue
                if (item.quote or "").strip():
                    quotes[item.criterion_id].append((item.quote or "").strip())
                if isinstance(item.bbox, dict) and item.page_id is not None:
                    bboxes[item.criterion_id] = (item.page_id, item.bbox)
        # A question already adjudicated keeps its verdict: a resumed execution
        # must not buy the same reading twice, and a person's decision after it
        # must not be quietly re-litigated by a retry.
        existing = set(
            session.scalars(
                select(VerificationResult.question_id).where(
                    VerificationResult.job_id == current.id,
                    VerificationResult.kind == criterion_adjudication.KIND,
                )
            )
        )
        evidence_records = {
            record.question_id: record
            for record in session.scalars(
                select(VerificationResult).where(
                    VerificationResult.job_id == current.id,
                    VerificationResult.kind == "EVIDENCE",
                )
            )
        }
        transcription_records = {
            record.question_id: record
            for record in session.scalars(
                select(VerificationResult).where(
                    VerificationResult.job_id == current.id,
                    VerificationResult.kind == "TRANSCRIPTION",
                )
            )
        }

        targets: list[dict[str, Any]] = []
        for row in rows:
            if row.question_id in existing:
                continue
            awarded_marks = int(row.awarded_marks or 0)
            if awarded_marks > 0:
                results_for_row = awarded.get(row.question_id, [])
                linked = [item for item in results_for_row if item.criterion_id is not None]
                if not linked:
                    # An award with no identified mark point cannot be verified
                    # against a criterion: there is no criterion to state.  It is
                    # recorded and sent to a person, never passed by default.
                    self._record_not_run(
                        working,
                        row,
                        reason="CRITERION_NOT_IDENTIFIED",
                        references=[],
                    )
                    session.commit()
                    continue
                claims = [
                    self._adjudication_claim(item, criteria_by_id, quotes)
                    for item in linked
                    if item.criterion_id in criteria_by_id
                ]
                if not claims:
                    self._record_not_run(
                        working,
                        row,
                        reason="CRITERION_NOT_IN_APPROVED_SCHEME",
                        references=[str(item.code) for item in linked],
                    )
                    session.commit()
                    continue
                targets.append(
                    {
                        "row": row,
                        "claims": claims,
                        "purpose": "CRITERION",
                        "references": [claim.reference for claim in claims],
                        "criteria": [item.criterion_id for item in linked],
                    }
                )
                continue
            # A zero is the mirror case.  The blind reading can contain a
            # plausible answer the candidate never wrote, so an answer the
            # reading reports is a claim about the page as well.  Only a
            # question already flagged as a possible missed answer is bought:
            # this is an investigation, not a second sweep of the paper.
            record = evidence_records.get(row.question_id)
            missed = (record.detail or {}).get("missed_answer") if record else None
            if not isinstance(missed, dict):
                continue
            if str(missed.get("status") or "") not in {
                evidence_support.STATUS_FAIL,
                evidence_support.STATUS_UNVERIFIABLE,
            }:
                continue
            if str(missed.get("reason") or "") not in {
                evidence_support.REASON_MATCHES_EXPECTED,
                "EXPECTED_ANSWER_MAY_BE_PRESENT",
            }:
                continue
            answer_criteria = [
                criterion
                for criterion in working.criteria_by_question.get(row.question_id, [])
                if str(getattr(criterion, "expected_answer", None) or "").strip()
            ]
            if not answer_criteria:
                continue
            criterion = answer_criteria[-1]
            ordinal = getattr(criterion, "ordinal", None)
            code = str(getattr(criterion, "code", ""))
            reading = transcription_records.get(row.question_id)
            claimed = str((reading.detail or {}).get("transcript") or "") if reading else ""
            claim = criterion_adjudication.CriterionClaim(
                reference=criterion_identity.criterion_reference(
                    code, int(ordinal) if ordinal is not None else 0
                ),
                code=code,
                marks=int(getattr(criterion, "marks", 0) or 0),
                description=str(getattr(criterion, "description", "") or ""),
                awarded_marks=0,
                expected_answer=(
                    str(getattr(criterion, "expected_answer", None) or "").strip() or None
                ),
                required_evidence=(
                    str(getattr(criterion, "required_evidence", None) or "").strip()
                    or None
                ),
                justification=tuple([claimed]) if claimed else (),
                claim_source="the independent reading",
            )
            targets.append(
                {
                    "row": row,
                    "claims": [claim],
                    "purpose": "ANSWER_PRESENCE",
                    "references": [claim.reference],
                    "criteria": [criterion.id],
                }
            )

        counts = {
            "targets": len(targets),
            "requests": 0,
            "passed": 0,
            "failed": 0,
            "unverifiable": 0,
            "not_run": 0,
            "unavailable": 0,
            "answers_confirmed": 0,
            "answers_absent": 0,
        }
        if not targets:
            runs.record_run(
                session,
                job=current,
                stage=runs.STAGE_ADJUDICATION,
                outcome=runs.OUTCOME_OK,
                detail={**counts, "already_adjudicated": len(existing)},
            )
            session.commit()
            return {**counts, "enabled": True}

        mapped, cited, owners = working._transcription_page_maps(rows)
        pages_by_id = {str(page.id): page for page in working.readable}
        page_limit = int(settings.marking.transcription_max_pages)
        log: list[dict[str, Any]] = []
        prompt_versions: list[str] = []
        for target in targets:
            if self._cancelled(session, current.id):
                break
            row = target["row"]
            references: list[str] = list(target["references"])
            claims: list[criterion_adjudication.CriterionClaim] = list(target["claims"])
            if counts["requests"] >= budget:
                counts["not_run"] += 1
                self._record_not_run(
                    working,
                    row,
                    reason=criterion_adjudication.REASON_BUDGET,
                    references=references,
                    purpose=target["purpose"],
                    detail={"budget": budget, "targets": len(targets)},
                )
                session.commit()
                continue
            leaf = working.leaf_by_question.get(row.question_id)
            if leaf is None:
                counts["not_run"] += 1
                self._record_not_run(
                    working,
                    row,
                    reason="QUESTION_NOT_IN_BLUEPRINT",
                    references=references,
                    purpose=target["purpose"],
                )
                session.commit()
                continue
            selection = _select_transcription_pages(
                row.question_id,
                pages=working.readable,
                mapped=mapped,
                citations=cited,
                owners=owners,
                page_limit=page_limit,
            )
            pages = [
                pages_by_id[page_id]
                for page_id in selection.page_ids
                if page_id in pages_by_id
            ]
            if not selection.available or not pages:
                # No request is spent on a page nobody can locate, and the
                # criterion is not left looking verified either.
                counts["unavailable"] += 1
                self._record_not_run(
                    working,
                    row,
                    reason=(
                        criterion_adjudication.REASON_NO_PAGE
                        if not pages
                        else selection.reason or criterion_adjudication.REASON_UNAVAILABLE
                    ),
                    references=references,
                    purpose=target["purpose"],
                    detail={"page_source": selection.source},
                )
                session.commit()
                continue
            region: tuple[DocumentPage, dict[str, Any]] | None = None
            for criterion_id in target["criteria"]:
                found = bboxes.get(criterion_id)
                if found is None:
                    continue
                page_id, bbox = found
                page = pages_by_id.get(str(page_id))
                if page is not None and page in pages:
                    region = (page, bbox)
                    break
            counts["requests"] += 1
            started = utcnow().isoformat()
            try:
                inputs, image_meta = working._adjudication_inputs(
                    leaf, claims=claims, pages=pages, region=region
                )
                call = working.call_model(
                    leaf,
                    prompt_id=PROMPT_CRITERION_ADJUDICATION,
                    purpose=criterion_adjudication.PURPOSE,
                    inputs=inputs,
                    response_schema=criterion_adjudication.RESPONSE_SCHEMA,
                    max_output_tokens=criterion_adjudication.MAX_OUTPUT_TOKENS,
                )
            except AppError as error:
                if error.code in _RETRYABLE:
                    raise RetryablePipelineError(str(error)) from error
                counts["not_run"] += 1
                failure = f"{error.code.value}: {error.message[:300]}"
                self._record_not_run(
                    working,
                    row,
                    reason=criterion_adjudication.REASON_UNAVAILABLE,
                    references=references,
                    purpose=target["purpose"],
                    failure=failure,
                    detail={"pages": [page.page_index for page in pages]},
                )
                log.append(
                    {
                        "question_id": row.question_id,
                        "status": criterion_adjudication.VERDICT_NOT_RUN,
                        "failure": failure,
                    }
                )
                session.commit()
                continue
            identity = working._prompt_identity(call, PROMPT_CRITERION_ADJUDICATION)
            if identity not in prompt_versions:
                prompt_versions.append(identity)
            adjudication = criterion_adjudication.parse_reply(
                call.response.text,
                question_id=row.question_id,
                references=references,
                supplied_pages=[page.page_index for page in pages],
                expected_by_reference={
                    claim.reference: claim.expected_answer
                    for claim in claims
                    if claim.expected_answer
                },
            )
            detail = criterion_adjudication.record_detail(
                adjudication=adjudication,
                claims=claims,
                pages=[page.page_index for page in pages],
                pages_selected=list(selection.page_indices),
                page_source=selection.source,
                model=call.response.model,
                prompt_version=identity,
                usage_id=str(call.usage_id) if call.usage_id else None,
                prompt_sha256=getattr(call.prompt, "content_hash", None),
                started_at=started,
                finished_at=utcnow().isoformat(),
                attempts=1,
                crop={"zoom": image_meta.get("zoom"), **image_meta},
                purpose=target["purpose"],
            )
            working._persist_verifications(
                row.question_id,
                VerificationOutcome(review_required=False, reasons=[], records=[]),
                [
                    VerificationRecord(
                        kind=criterion_adjudication.KIND,
                        status=adjudication.status,
                        detail=detail,
                    )
                ],
            )
            self._apply_adjudication_concern(
                row,
                adjudication.status,
                purpose=target["purpose"],
                references=references,
            )
            if adjudication.status == criterion_adjudication.VERDICT_PASS:
                counts["passed"] += 1
                if target["purpose"] == "ANSWER_PRESENCE":
                    counts["answers_confirmed"] += 1
            elif adjudication.status == criterion_adjudication.VERDICT_FAIL:
                counts["failed"] += 1
                if target["purpose"] == "ANSWER_PRESENCE":
                    counts["answers_absent"] += 1
            elif adjudication.status == criterion_adjudication.VERDICT_NOT_RUN:
                counts["not_run"] += 1
            else:
                counts["unverifiable"] += 1
            log.append(
                {
                    "question_id": row.question_id,
                    "purpose": target["purpose"],
                    "status": adjudication.status,
                    "reason": adjudication.reason,
                    "references": references,
                    "model": call.response.model,
                    "prompt_version": identity,
                    "usage_id": str(call.usage_id) if call.usage_id else None,
                }
            )
            # One verdict, one durable record: a crash after this point must not
            # make the next execution buy the same page reading again.
            session.commit()

        session.flush()
        runs.record_run(
            session,
            job=current,
            stage=runs.STAGE_ADJUDICATION,
            outcome=(
                runs.OUTCOME_REVIEW
                if counts["failed"]
                or counts["unverifiable"]
                or counts["not_run"]
                or counts["unavailable"]
                else runs.OUTCOME_OK
            ),
            prompt_version=prompt_versions[-1] if prompt_versions else None,
            detail={
                **counts,
                "budget": budget,
                "already_adjudicated": len(existing),
                "prompt_versions": prompt_versions,
                "results": log,
            },
        )
        session.commit()
        return {**counts, "enabled": True}

    # -- deterministic examination ----------------------------------------
    def _source_documents(
        self,
        session: Session,
        current: CorrectionJob,
        criteria: list[Any],
        storage: Storage,
    ) -> tuple[
        paper_extraction.PaperExtraction | None,
        paper_extraction.SchemeGrounding | None,
        scheme_extraction.SchemeExtraction | None,
    ]:
        """Read the paper and scheme documents' own text, or report why not.

        The blueprint names the exam; the documents attached to that exam are the
        sources this comparison reads.  The text ingestion stored is used where
        the PDF carried it; a page that carried none is read by the local OCR
        engine, which calls no provider but does read the stored page image.  A
        missing question paper returns ``None`` so the caller keeps the
        structural comparison instead of inventing a paper side.
        """

        blueprint = session.get(ExamBlueprintVersion, current.blueprint_version_id)
        if blueprint is None:
            return None, None
        paper_document = session.scalar(
            select(Document)
            .where(
                Document.tenant_id == current.tenant_id,
                Document.exam_id == blueprint.exam_id,
                Document.kind == "QUESTION_PAPER",
            )
            .order_by(Document.created_at.desc())
        )
        if paper_document is None:
            # No question paper means no source-level comparison of either
            # document: the scheme parser has nothing to compare against and is
            # reported as absent rather than guessed at.
            return None, None, None
        scheme_document = session.scalar(
            select(Document)
            .where(
                Document.tenant_id == current.tenant_id,
                Document.exam_id == blueprint.exam_id,
                Document.kind == "MARK_SCHEME",
            )
            .order_by(Document.created_at.desc())
        )

        def _pages(document: Document | None) -> list[paper_extraction.SourcePage]:
            if document is None:
                return []
            rows = session.scalars(
                select(DocumentPage)
                .where(DocumentPage.document_id == document.id)
                .order_by(DocumentPage.page_index)
            )
            pages: list[paper_extraction.SourcePage] = []
            reader: ocr.OcrEngine | None = None
            # Constructing the engine loads its models, so it is built once for
            # the document and reused; a document that is all text never builds
            # one at all.
            for page in rows:
                if not (page.text_excerpt or "").strip() and reader is None:
                    reader = ocr.default_engine()
                pages.append(self._source_page(page, storage, reader))
            return pages

        extraction = paper_extraction.extract(
            _pages(paper_document),
            document_id=str(paper_document.id),
            content_hash=paper_document.sha256,
        )
        scheme_pages = _pages(scheme_document)
        scheme = scheme_extraction.extract(
            scheme_pages,
            document_id=(
                str(scheme_document.id) if scheme_document is not None else None
            ),
            content_hash=(
                scheme_document.sha256 if scheme_document is not None else None
            ),
        )
        grounding = paper_extraction.ground_scheme(scheme_pages, criteria)
        return extraction, grounding, scheme

    def _source_page(
        self,
        page: DocumentPage,
        storage: Storage,
        engine: ocr.OcrEngine | None = None,
    ) -> paper_extraction.SourcePage:
        """One stored page, as the comparison readers see it.

        A page whose PDF carried a text layer is read from that text.  A page
        that carried none — a scan — is read locally by OCR, and the text keeps
        its provenance, so a report can say an OCR read was compared rather than
        presenting it as embedded text.  Untrusted OCR text is withheld by
        ``to_source_page``, which leaves the page ``NO_TEXT_LAYER`` and the
        comparison ``UNVERIFIABLE`` instead of comparing a guess.
        """

        embedded = page.text_excerpt
        if (embedded or "").strip():
            return paper_extraction.SourcePage(
                page_index=int(page.page_index),
                text=embedded,
                page_id=str(page.id),
                printed_page_number=page.printed_page_number,
            )

        try:
            image = storage.read(page.storage_key)
        except StorageError as error:
            # A purged or missing page is a fact about this document, not a
            # reason to fail a job: the page is compared as textless.
            logger.warning(
                "page %s of document %s has no stored image (%s); keeping it textless",
                page.page_index,
                page.document_id,
                error,
            )
            return paper_extraction.SourcePage(
                page_index=int(page.page_index),
                text=None,
                page_id=str(page.id),
                printed_page_number=page.printed_page_number,
            )

        reading = ocr.transcribe(image, int(page.page_index), engine=engine)
        if not reading.trusted:
            logger.info(
                "page %s of document %s read by OCR as %s (confidence %s)",
                page.page_index,
                page.document_id,
                reading.status,
                reading.confidence,
            )
        return reading.to_source_page(
            page_id=str(page.id),
            printed_page_number=page.printed_page_number,
        )

    def _reconcile(
        self,
        working: _MarkingRun,
        *,
        leaves: list[tuple[str, int, str | None, str]],
        criteria: list[Any],
    ) -> reconciliation.ReconciliationReport | None:
        """Compare the approved blueprint with the approved scheme.

        The comparison is about the *documents*, so its findings are stored
        against the blueprint and scheme versions rather than against this job.
        Re-marking the same paper re-observes the same findings instead of
        duplicating them, and a replacement scheme version writes its own record
        instead of rewriting this one's history.
        """

        current = working.job
        session = working.session
        if not working.settings.marking.independent_examination_enabled:
            runs.record_run(
                session=session,
                job=current,
                stage=runs.STAGE_RECONCILIATION,
                outcome=runs.OUTCOME_SKIPPED,
                detail={"reason": "independent examination is disabled by configuration"},
            )
            session.commit()
            return None
        extraction, grounding, scheme = self._source_documents(
            session, current, criteria, working.storage
        )
        if extraction is None or grounding is None:
            # No question-paper document is attached to this exam, so only the
            # structural comparison is possible.  That limit is recorded in the
            # run detail rather than implied by an absence of findings.
            report = examination.reconcile_scheme(leaves=leaves, criteria=criteria)
            sources: dict[str, Any] = {"paper": None, "scheme": None}
        else:
            report = paper_reconciliation.reconcile_with_sources(
                leaves=leaves,
                criteria=criteria,
                extraction=extraction,
                grounding=grounding,
                scheme=scheme,
            )
            sources = {
                "paper": extraction.record(),
                "scheme": grounding.record(),
                "scheme_parsed": scheme.record() if scheme is not None else None,
            }
        paper_hash = extraction.content_hash if extraction is not None else None
        persisted = self._persist_reconciliation(
            session, current, report, paper_hash=paper_hash
        )
        effective, suppressed = self._apply_resolutions(
            session, current, report, paper_hash=paper_hash
        )
        runs.record_run(
            session=session,
            job=current,
            stage=runs.STAGE_RECONCILIATION,
            outcome=runs.OUTCOME_REVIEW if effective.blocking else runs.OUTCOME_OK,
            detail={
                **effective.record(),
                "persisted": persisted,
                "sources": sources,
                "suppressed_resolutions": suppressed,
            },
        )
        session.commit()
        return effective

    def _apply_resolutions(
        self,
        session: Session,
        current: CorrectionJob,
        report: reconciliation.ReconciliationReport,
        *,
        paper_hash: str | None = None,
    ) -> tuple[reconciliation.ReconciliationReport, list[dict[str, str]]]:
        """Let a reviewer's decision affect *this* run, for these exact inputs.

        Only a false positive or an accepted exception suppresses, and only a row
        whose stored suppression key matches the inputs this run compared.  A
        confirmed defect therefore keeps blocking, a re-ingested paper or a new
        scheme version produces a key that matches nothing, and the finding stays
        in history either way.
        """

        rows = session.scalars(
            select(ReconciliationFindingRecord).where(
                ReconciliationFindingRecord.tenant_id == current.tenant_id,
                ReconciliationFindingRecord.scheme_version_id
                == current.scheme_version_id,
                ReconciliationFindingRecord.blueprint_version_id
                == current.blueprint_version_id,
                ReconciliationFindingRecord.disposition.in_(
                    tuple(sorted(resolutions.SUPPRESSIVE_DISPOSITIONS))
                ),
            )
        )
        suppressed: list[dict[str, str]] = []
        keys: set[tuple[str, str]] = set()
        for row in rows:
            # The identity, not just a key: a row recorded against another
            # paper's evidence must never suppress this run's finding.
            identity = _reconciliation_identity(
                session,
                current,
                code=row.code,
                subject=row.subject,
                paper_hash=paper_hash,
            )
            if row.source_identity != identity:
                continue
            keys.add((row.code, row.subject))
            suppressed.append(
                {
                    "finding_id": str(row.id),
                    "code": row.code,
                    "subject": row.subject,
                    "disposition": str(row.disposition),
                }
            )
        return reconciliation.without_suppressed(report, keys), suppressed

    def _persist_reconciliation(
        self,
        session: Session,
        current: CorrectionJob,
        report: reconciliation.ReconciliationReport,
        *,
        paper_hash: str | None = None,
    ) -> dict[str, int]:
        """Store each finding once per exact source identity.

        A finding that was resolved by a person keeps its resolution when the
        *same* evidence is observed again; only the observation count and the
        latest message are refreshed.  A changed question paper, scheme,
        blueprint or extractor is a different identity: it gets its own row, so
        the old dismissal stays with the evidence it was made about.
        """

        created = 0
        updated = 0
        for finding in report.findings:
            subject = (
                str(finding.question_ids[0])
                if finding.scope == reconciliation.SCOPE_QUESTION and finding.question_ids
                else ""
            )
            identity = _reconciliation_identity(
                session,
                current,
                code=finding.code,
                subject=subject,
                paper_hash=paper_hash,
            )
            row = session.scalar(
                select(ReconciliationFindingRecord).where(
                    ReconciliationFindingRecord.tenant_id == current.tenant_id,
                    ReconciliationFindingRecord.scheme_version_id
                    == current.scheme_version_id,
                    ReconciliationFindingRecord.blueprint_version_id
                    == current.blueprint_version_id,
                    ReconciliationFindingRecord.subject == subject,
                    ReconciliationFindingRecord.code == finding.code,
                    ReconciliationFindingRecord.source_identity == identity,
                )
            )
            pages = [int(page) for page in finding.pages]
            detail = dict(finding.detail)
            if row is None:
                session.add(
                    ReconciliationFindingRecord(
                        tenant_id=current.tenant_id,
                        scheme_version_id=current.scheme_version_id,
                        blueprint_version_id=current.blueprint_version_id,
                        first_job_id=current.id,
                        last_job_id=current.id,
                        subject=subject,
                        question_id=subject or None,
                        code=finding.code,
                        source_identity=identity,
                        scope=finding.scope,
                        severity=finding.severity,
                        blocking=finding.blocking,
                        message=finding.message,
                        action=finding.action,
                        pages=pages,
                        detail=detail,
                    )
                )
                created += 1
                continue
            row.last_job_id = current.id
            row.message = finding.message
            row.action = finding.action
            row.severity = finding.severity
            row.blocking = finding.blocking
            row.pages = pages
            row.detail = detail
            row.observed_count = int(row.observed_count or 0) + 1
            updated += 1
        session.flush()
        return {"created": created, "updated": updated}

    def _examine(
        self,
        working: _MarkingRun,
        rows: list[QuestionResult],
        *,
        reconciliation_report: reconciliation.ReconciliationReport | None,
    ) -> dict[str, Any]:
        """Examine every decided question against its own mathematics.

        Stage order follows the mission's independence rules.  The solution is
        produced from the question's own statement and stored first; only then
        does the audit see the scheme's answer.  A definite disagreement keeps
        that question in review and changes no award.  A question whose problem
        statement cannot be read is recorded as unsupported — unavailable is not
        agreement, and it is not a reason to withhold a sound decision.
        """

        current = working.job
        settings = working.settings
        session = working.session
        if not settings.marking.independent_examination_enabled:
            runs.record_run(
                session=session,
                job=current,
                stage=runs.STAGE_EXAMINATION,
                outcome=runs.OUTCOME_SKIPPED,
                detail={"reason": "independent examination is disabled by configuration"},
            )
            session.commit()
            return {"enabled": False}

        detail: dict[str, Any] = {
            "enabled": True,
            "examined": 0,
            "solved": 0,
            "unsupported": 0,
            "audited": 0,
            "agreements": 0,
            "discrepancies": 0,
            "policy_evaluations": 0,
            "policy_violations": 0,
            "reconciliation_blocked": 0,
            "reused_solutions": 0,
            "source_questions": 0,
            "source_incomplete": 0,
            "source_absent": 0,
        }
        by_question = {str(row.question_id): row for row in rows}

        # The question paper's own text is the authority for the problem
        # statement.  The criteria's printed wording is a transcription; it is
        # used only when no independent paper source exists for this exam.
        paper, _grounding, _scheme = self._source_documents(
            session,
            current,
            [item for group in working.criteria_by_question.values() for item in group],
            working.storage,
        )
        paper_hash = paper.content_hash if paper is not None else None

        # A question-scoped reconciliation disagreement withholds that question
        # and nothing else.  It is applied on every execution, so a resumed run
        # cannot mark a question the scheme does not agree with.
        if reconciliation_report is not None:
            for finding in reconciliation_report.blocking:
                if finding.scope != reconciliation.SCOPE_QUESTION:
                    continue
                for question_id in finding.question_ids:
                    row = by_question.get(str(question_id))
                    if row is None:
                        continue
                    _with_concern(
                        row,
                        code=finding.code,
                        severity=SEVERITY_DEFINITE,
                        message=finding.message,
                    )
                    row.review_required = True
                    row.status = status_for(ProcessingState.NEEDS_REVIEW)
                    row.processing_state = ProcessingState.NEEDS_REVIEW.value
                    detail["reconciliation_blocked"] += 1

        awarded_ids, awarded_codes = self._awarded_criteria(session, rows)
        # Examination is computed for every question first and published after.
        # Publication takes the authoritative job-row lock (see
        # ``_store_examination``); solving inside that critical section would
        # hold the row for the whole stage and delay the worker's heartbeat.
        # Nothing below the publication loop writes a verification result, so
        # the lock is held only for the writes it actually protects.
        planned: list[tuple[QuestionResult, Any]] = []
        for row in rows:
            if not is_scoreable(row.processing_state):
                continue
            source = working.criteria_by_question.get(str(row.question_id), [])
            awarded_ids_for_row = awarded_ids.get(str(row.id), set())
            awarded_codes_for_row = awarded_codes.get(str(row.id), set())
            examined_criteria = tuple(
                examination.ExaminedCriterion(
                    criterion_id=str(item.id) if getattr(item, "id", None) else None,
                    code=str(item.code),
                    marks=int(item.marks or 0),
                    description=item.description,
                    expected_answer=item.expected_answer,
                    award_conditions=item.award_conditions,
                    withhold_conditions=item.withhold_conditions,
                    source_page=item.source_page,
                    awarded=(
                        str(item.id) in awarded_ids_for_row
                        if getattr(item, "id", None)
                        else str(item.code).strip().upper() in awarded_codes_for_row
                    ),
                )
                for item in source
            )
            transcribed = next(
                (
                    str(item.question_text).strip()
                    for item in source
                    if str(getattr(item, "question_text", "") or "").strip()
                ),
                None,
            )
            question_text = transcribed
            source_hash: str | None = None
            paper_question = paper.question(str(row.question_id)) if paper else None
            if paper_question is not None:
                detail["source_questions"] += 1
                if paper_question.complete:
                    question_text = paper_question.text
                    source_hash = paper_hash
                else:
                    # The paper is the authority and this part of it could not be
                    # read whole: solving the transcription instead would answer
                    # a question the candidate may not have been asked.
                    question_text = None
                    detail["source_incomplete"] += 1
            elif paper is not None and paper.trusted:
                # A readable paper that does not contain this question: there is
                # no source to solve from, and the reconciliation stage has
                # already recorded the absence.
                question_text = None
                detail["source_absent"] += 1
            pages = [
                int(page.page_index)
                for page in working._question_pages(str(row.question_id))
            ]
            exam = examination.examine(
                question_id=str(row.question_id),
                question_text=question_text,
                criteria=examined_criteria,
                student_answer=row.student_answer,
                source_pages=pages,
                # A re-execution reuses each operation whose own identity still
                # matches, instead of re-solving mathematics it already proved.
                cached=self._stored_examination(session, row),
                source_hash=source_hash,
            )
            planned.append((row, exam))
            detail["examined"] += 1
            detail["reused_solutions"] += int(exam.reused_solution)
            detail["solved"] += int(exam.solution is not None and exam.solution.solved)
            detail["unsupported"] += int(
                exam.solution is None
                or exam.solution.status == independent_math.STATUS_UNSUPPORTED
            )
            detail["audited"] += int(exam.audit is not None)
            detail["agreements"] += int(
                exam.audit is not None
                and exam.audit.status
                in {
                    independent_math.AUDIT_AGREES,
                    independent_math.AUDIT_EQUIVALENT_FORM,
                }
            )
            detail["policy_evaluations"] += len(exam.policies)
            for concern in exam.concerns:
                if concern.code == examination.CODE_SCHEME_DISCREPANCY:
                    detail["discrepancies"] += 1
                if concern.code == examination.CODE_POLICY_VIOLATION:
                    detail["policy_violations"] += 1
                _with_concern(
                    row,
                    code=concern.code,
                    severity=concern.severity,
                    message=concern.message,
                )
                row.review_required = True
                row.status = status_for(ProcessingState.NEEDS_REVIEW)
                row.processing_state = ProcessingState.NEEDS_REVIEW.value

        # Short critical section.  The generation is re-read under the job-row
        # lock for each record, and a superseded worker's work is retained as
        # audit history rather than published.  Everything computed above is
        # already finished, so the lock is released at the end of this loop's
        # committing transaction instead of spanning the examination stage.
        claimed = getattr(getattr(working, "job", None), "attempts", None)
        for row, exam in planned:
            # The solution and the comparison are separate records.  Storing
            # them under distinct kinds is what keeps the blind solve blind:
            # the audit can read a record the solving stage had already written.
            self._store_examination(
                session,
                row,
                examination.KIND_SOLUTION,
                exam.solution_status,
                exam.solution_record(),
                generation=claimed,
            )
            self._store_examination(
                session,
                row,
                examination.KIND_AUDIT,
                _audit_status(exam),
                exam.audit_record(),
                generation=claimed,
            )
            self._store_examination(
                session,
                row,
                examination.KIND_POLICY,
                exam.policy_status,
                exam.policy_record(),
                generation=claimed,
            )

        runs.record_run(
            session=session,
            job=current,
            stage=runs.STAGE_EXAMINATION,
            outcome=(
                runs.OUTCOME_REVIEW
                if detail["discrepancies"]
                or detail["policy_violations"]
                or detail["reconciliation_blocked"]
                else runs.OUTCOME_OK
            ),
            detail=detail,
        )
        session.commit()
        return detail

    def _awarded_criteria(
        self, session: Session, rows: list[QuestionResult]
    ) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
        """Which criteria were actually paid on each stored row.

        A policy rule can only have been broken by an award that was made, so
        the examination stage needs the awarded mark points, not just the marks.
        ``criterion_id`` is the exact link; a historical row without one is
        matched by its code.
        """

        identifiers: dict[str, set[str]] = {}
        codes: dict[str, set[str]] = {}
        if not rows:
            return identifiers, codes
        for result in session.scalars(
            select(CriterionResult).where(
                CriterionResult.question_result_id.in_([row.id for row in rows])
            )
        ):
            if not result.awarded:
                continue
            key = str(result.question_result_id)
            if result.criterion_id is not None:
                identifiers.setdefault(key, set()).add(str(result.criterion_id))
            codes.setdefault(key, set()).add(str(result.code).strip().upper())
        return identifiers, codes

    def _stored_examination(
        self, session: Session, row: QuestionResult
    ) -> examination.StoredExamination:
        """The examination records an earlier execution stored for this question.

        Nothing here decides reuse: it only hands the persisted records and the
        identity each was produced from to the examination seam, which compares
        them against the work about to be done.  A record with no identity is a
        cache miss, never a silent reuse.
        """

        records = {
            str(record.kind): record
            for record in session.scalars(
                select(VerificationResult).where(
                    VerificationResult.job_id == row.job_id,
                    VerificationResult.question_id == row.question_id,
                    VerificationResult.kind.in_(
                        (
                            examination.KIND_SOLUTION,
                            examination.KIND_AUDIT,
                            examination.KIND_POLICY,
                        )
                    ),
                )
            )
        }

        def _identity(record: VerificationResult | None) -> str | None:
            if record is None:
                return None
            value = (record.detail or {}).get("identity")
            return str(value) if value else None

        solution = records.get(examination.KIND_SOLUTION)
        audit = records.get(examination.KIND_AUDIT)
        policy = records.get(examination.KIND_POLICY)
        solution_detail = (solution.detail or {}) if solution is not None else None
        return examination.StoredExamination(
            solution_identity=_identity(solution),
            solution=(
                (solution_detail or {}).get("solution")
                if solution_detail is not None
                else None
            ),
            audit_identity=_identity(audit),
            audit=(audit.detail or {}) if audit is not None else None,
            policy_identity=_identity(policy),
            policy=(policy.detail or {}) if policy is not None else None,
        )

    def _store_examination(
        self,
        session: Session,
        row: QuestionResult,
        kind: str,
        status: str,
        payload: dict[str, Any],
        *,
        generation: int | None = None,
    ) -> bool:
        """Store one examination record, preserving earlier attempts.

        The same (job, question, kind) is updated in place, but a *new* attempt
        — one produced from different inputs — is appended to the record's
        history instead of replacing the previous solution.  Re-running the same
        inputs therefore neither duplicates the record nor rewrites it.

        ``generation`` is the job attempt the worker was claimed under.  Claim
        and publication synchronise through **one authoritative row**:
        ``JobRepository.claim_next`` increments ``attempts`` while holding
        ``FOR UPDATE`` on ``correction_jobs``, and this method takes the same
        lock before it reads the generation.  The two operations are therefore
        mutually exclusive in both directions — a claim that has committed is
        visible to the read below, and a claim that has not committed cannot
        select this job while the lock is held.

        The result row's own lock was not sufficient.  It does not block the
        claim (different row), and a first-time insert has no result row to
        lock at all, so a stale worker racing an uncached question could still
        create the authoritative record.  The job lock protects the insert too.

        A worker whose claim has been superseded records its work as a *stale
        attempt* for audit and cannot publish it as the authoritative verdict.
        Without this, the last worker to finish would win regardless of which
        execution generation it belonged to.
        """

        # Each record now carries its own identity: the solution's excludes the
        # scheme answer while the audit's includes it, so one changed input
        # invalidates exactly the records it affects.
        identity = str(payload.get("identity") or payload.get("source_hash") or "")
        attempt = {"identity": identity, "status": status, **payload}

        # Lock order is job row first, then the examination row, everywhere in
        # the engine, so claim and publication cannot deadlock against each
        # other.
        authority: tuple[int, str | None] | None = None
        if generation is not None:
            row_locked = session.execute(
                select(CorrectionJob.attempts, CorrectionJob.lease_owner)
                .where(CorrectionJob.id == row.job_id)
                .with_for_update()
            ).first()
            if row_locked is None:
                # A result cannot outlive its job, so a missing job is not a
                # reason to publish anything.
                return False
            authority = (int(row_locked[0]), row_locked[1])
        existing = session.scalar(
            select(VerificationResult)
            .where(
                VerificationResult.job_id == row.job_id,
                VerificationResult.question_id == row.question_id,
                VerificationResult.kind == kind,
            )
            .with_for_update()
        )
        stale = authority is not None and authority[0] > int(generation or 0)
        if stale:
            # A newer execution generation has been claimed.  Keep the older
            # worker's work for audit, but never let it replace the verdict the
            # current generation is entitled to publish.
            if existing is None:
                # Nothing is written: a stale first insert would become the
                # authoritative result for this question.
                return False
            history = list((existing.detail or {}).get("attempts") or [])
            history.append(
                {
                    **attempt,
                    "stale": True,
                    "generation": int(generation or 0),
                    "current_generation": authority[0] if authority else None,
                    "lease_owner": authority[1] if authority else None,
                }
            )
            detail = dict(existing.detail or {})
            detail["attempts"] = history[-10:]
            detail["stale_attempts"] = int(detail.get("stale_attempts") or 0) + 1
            existing.detail = detail
            return False
        if existing is None:
            session.add(
                VerificationResult(
                    tenant_id=row.tenant_id,
                    job_id=row.job_id,
                    question_id=row.question_id,
                    kind=kind,
                    status=status,
                    detail={
                        **payload,
                        "identity": identity,
                        "attempts": [attempt],
                    },
                )
            )
            return True
        history = list((existing.detail or {}).get("attempts") or [])
        if not any(item.get("identity") == identity for item in history):
            history.append(attempt)
        existing.status = status
        existing.detail = {
            **payload,
            "identity": identity,
            "attempts": history[-10:],
        }
        return True

    def _criterion_gate(
        self,
        working: _MarkingRun,
        rows: list[QuestionResult],
        results: ResultRepository,
    ) -> dict[str, Any]:
        """Enforce criterion verification from the stored records, per question.

        The adjudication stage already flags the questions it visited; this gate
        is the aggregation-time check that does not depend on that loop having
        completed.  It reads the persisted ``CRITERION`` verdict for each award
        and fails closed on a missing record, a ``NOT_RUN``, an unverifiable
        verdict and a contradiction alike — with a distinct code for each, since
        they call for different corrections.
        """

        settings = working.settings
        session = working.session
        required = bool(settings.marking.criterion_adjudication_enabled)
        detail: dict[str, Any] = {"enabled": required, "blocked": [], "decisions": []}
        if not required:
            return detail
        records = verification_completeness.records_from_rows(
            results.verifications(working.job.id)
        )
        for row in rows:
            found = records.get(str(row.question_id), {}).get(
                criterion_adjudication.KIND
            )
            status = found[0] if found is not None else None
            decision = criterion_adjudication.gate(
                int(row.awarded_marks or 0), status, required=True
            )
            detail["decisions"].append(
                {"question_id": row.question_id, **decision.describe()}
            )
            if not decision.requires_review:
                continue
            severity = (
                SEVERITY_DEFINITE
                if decision.status == criterion_adjudication.VERDICT_FAIL
                else SEVERITY_POSSIBLE
            )
            _with_concern(
                row, code=decision.code, severity=severity, message=decision.message
            )
            row.review_required = True
            row.status = status_for(ProcessingState.NEEDS_REVIEW)
            row.processing_state = ProcessingState.NEEDS_REVIEW.value
            detail["blocked"].append(row.question_id)
        detail["blocked_count"] = len(detail["blocked"])
        session.commit()
        return detail

    def _double_check(
        self, working: _MarkingRun, rows: list[QuestionResult]
    ) -> dict[str, Any] | None:
        """Have a second, independent pass re-mark the least certain questions.

        It never replaces the first award.  Agreement is recorded, disagreement
        sends the question to a person with both awards stated, and a reply that
        cannot be parsed is recorded as unverifiable.  Nothing here may turn one
        mark into a different mark.
        """

        current = working.job
        settings = working.settings
        session = working.session
        if not settings.marking.double_check_enabled:
            current.double_check_status = "DISABLED"
            runs.record_run(
                session=session,
                job=current,
                stage=runs.STAGE_DOUBLE_CHECK,
                outcome=runs.OUTCOME_SKIPPED,
                detail={"reason": "double check is disabled by configuration"},
            )
            session.commit()
            return {
                "enabled": False,
                "checked": 0,
                "already_checked": 0,
                "disagreements": 0,
            }

        policy = working.policy
        if policy.double_check_budget <= 0:
            # The assignment asked for economy: no second opinion is bought, and
            # the stage says so rather than looking like it found nothing.
            current.double_check_status = "NOT_REQUIRED"
            runs.record_run(
                session=session,
                job=current,
                stage=runs.STAGE_DOUBLE_CHECK,
                outcome=runs.OUTCOME_SKIPPED,
                detail={
                    "reason": f"review mode {policy.mode} takes no second opinion",
                    **policy.describe(),
                },
            )
            session.commit()
            return {
                "enabled": True,
                "checked": 0,
                "already_checked": 0,
                "disagreements": 0,
                "unverifiable": 0,
            }

        threshold = policy.double_check_threshold
        # A question that already has a second opinion is not asked again.  A
        # resumed execution must not spend another request to re-litigate a
        # verdict that is already recorded, and a human decision that followed
        # it must not be quietly reopened by a retry.
        existing_verdicts = {
            verdict.question_id
            for verdict in session.scalars(
                select(VerificationResult).where(
                    VerificationResult.job_id == current.id,
                    VerificationResult.kind == "DOUBLE_CHECK",
                )
            )
        }
        history = ResultRepository(session).double_check_disagreements(
            current.tenant_id,
            [row.question_id for row in rows],
            exclude_job_id=current.id,
        )
        markable = {
            row.question_id: row
            for row in rows
            if row.processing_state == ProcessingState.MARKED.value
            # An award below the acceptance threshold is a review item on the
            # strength of its score alone: no check has judged it, and the second
            # opinion is the evidence its reviewer needs.  A row that already
            # carries a concern is with a person and buys nothing here.
            or review_for_confidence_only(row)
        }
        targets = sampling.select_targets(
            markable.values(),
            policy=policy,
            skip=existing_verdicts,
            history=history,
            seed=str(current.id),
        )
        already_checked = [
            question_id
            for question_id in existing_verdicts
            if question_id in markable
        ]
        selected = [
            (markable[item.question_id], item)
            for item in targets
            if item.question_id in markable
        ]

        checked = 0
        disagreements = 0
        unverifiable = 0
        prompt_version: str | None = None
        for row, suspicion in selected:
            if self._cancelled(session, current.id):
                break
            leaf = working.leaf_by_question.get(row.question_id)
            if leaf is None:
                continue
            try:
                call = working.call_model(
                    leaf, prompt_id=PROMPT_DOUBLE_CHECK, purpose="double_check"
                )
            except AppError as error:
                # The second examiner has no permitted model.  The stage stops
                # and says so; it never re-marks with the marking model, and no
                # award is changed.
                if error.code in _RETRYABLE:
                    raise RetryablePipelineError(str(error)) from error
                runs.record_run(
                    session=session,
                    job=current,
                    stage=runs.STAGE_DOUBLE_CHECK,
                    outcome=runs.OUTCOME_SKIPPED,
                    detail={
                        "reason": "no model is permitted for independent review",
                        "error": str(error)[:400],
                        "checked_before_stop": checked,
                    },
                )
                current.double_check_status = "UNAVAILABLE"
                session.commit()
                break
            if prompt_version is None:
                # Provenance: the verdict names the prompt that produced it, so a
                # later prompt change does not rewrite an old verdict's identity.
                prompt_version = f"{PROMPT_DOUBLE_CHECK}:v{call.prompt.version}"
            captured = evidence.capture_raw_response(call.response.text)
            try:
                second = parse_question_mark(call.response.text, question_id=row.question_id)
            except MarkingResponseInvalid as error:
                unverifiable += 1
                self._record_double_check(
                    session,
                    row,
                    status="UNVERIFIABLE",
                    detail={"error": str(error)[:300], "raw_response": captured.value},
                )
                session.commit()
                continue
            second_award = evidence.normalise_award(
                second.awarded_marks, max_marks=row.max_marks
            )
            if second_award.anomaly is not None:
                # The second examiner returned a value that is not an awardable
                # mark at all.  That is an unusable second opinion, not a
                # legitimate disagreement over a mark between 0 and the maximum.
                unverifiable += 1
                self._record_double_check(
                    session,
                    row,
                    status="UNVERIFIABLE",
                    detail={
                        "error": (
                            f"the second marking returned {second.awarded_marks} of "
                            f"{row.max_marks}, which is not an awardable mark"
                        ),
                        "second_awarded": second.awarded_marks,
                        "max_marks": row.max_marks,
                        "raw_response": captured.value,
                        "raw_response_truncated": captured.truncated,
                    },
                )
                session.commit()
                continue
            checked += 1
            # Agreement is about the mark points, not only the total: two
            # examiners can reach the same score on different criteria, and a
            # mark paid for the wrong reason is exactly what a second opinion is
            # meant to catch.
            first_criteria = {
                str(item.code).strip().upper(): bool(item.awarded)
                for item in session.scalars(
                    select(CriterionResult).where(
                        CriterionResult.question_result_id == row.id
                    )
                )
            }
            second_criteria: dict[str, bool] = {}
            for component in second.components:
                key = _mark_point_key(component)
                if key:
                    second_criteria[key] = second_criteria.get(key, False) or bool(
                        component.awarded
                    )
            criteria_conflicts = _criterion_award_diff(first_criteria, second_criteria)
            detail = {
                "first_awarded": row.awarded_marks,
                "second_awarded": second_award.normalised,
                "max_marks": row.max_marks,
                "second_confidence": second.confidence,
                "first_criteria": first_criteria,
                "second_criteria": second_criteria,
                "criteria_conflicts": criteria_conflicts,
                "selection": list(suspicion.reasons),
                "raw_response": captured.value,
                "raw_response_truncated": captured.truncated,
            }
            if second_award.normalised == row.awarded_marks and not criteria_conflicts:
                self._record_double_check(session, row, status="AGREES", detail=detail)
                session.commit()
                continue
            disagreements += 1
            self._record_double_check(session, row, status="DISAGREES", detail=detail)
            concerns = [
                concern
                for concern in (row.scheme_concerns or [])
                if concern.get("code") != "DOUBLE_CHECK_DISAGREEMENT"
            ]
            if criteria_conflicts:
                message = (
                    "An independent second marking awarded the same "
                    f"{second_award.normalised} of {row.max_marks} on different mark "
                    f"points ({', '.join(criteria_conflicts)}). A person decides "
                    "which mark points stand."
                )
            else:
                message = (
                    "An independent second marking awarded "
                    f"{second_award.normalised} of {row.max_marks} where this run "
                    f"awarded {row.awarded_marks}. A person decides which award stands."
                )
            concerns.append({"code": "DOUBLE_CHECK_DISAGREEMENT", "message": message})
            row.scheme_concerns = concerns
            row.review_required = True
            row.status = status_for(ProcessingState.NEEDS_REVIEW)
            row.processing_state = ProcessingState.NEEDS_REVIEW.value
            session.commit()

        session.flush()
        if checked or unverifiable:
            current.double_check_status = "COMPLETED"
            current.disagreement_status = "DISAGREEMENTS" if disagreements else "NONE"
        elif already_checked:
            # The second opinion was taken by an earlier execution of this job.
            # Its recorded status stands; reporting NOT_REQUIRED would erase it.
            current.double_check_status = current.double_check_status or "COMPLETED"
        else:
            current.double_check_status = "NOT_REQUIRED"
        runs.record_run(
            session=session,
            job=current,
            stage=runs.STAGE_DOUBLE_CHECK,
            outcome=(
                runs.OUTCOME_REVIEW
                if disagreements
                else runs.OUTCOME_FAILED
                if unverifiable and not checked
                else runs.OUTCOME_OK
            ),
            prompt_version=prompt_version,
            detail={
                **policy.describe(),
                "threshold": threshold,
                "candidates": len(selected),
                "already_checked": len(already_checked),
                "checked": checked,
                "disagreements": disagreements,
                "unverifiable": unverifiable,
                "selection": {
                    item.question_id: list(item.reasons) for item in targets
                },
            },
        )
        session.commit()
        return {
            "enabled": True,
            "checked": checked,
            "already_checked": len(already_checked),
            "disagreements": disagreements,
            "unverifiable": unverifiable,
        }

    def _record_double_check(
        self,
        session: Session,
        row: QuestionResult,
        *,
        status: str,
        detail: dict[str, Any],
    ) -> None:
        existing = session.scalar(
            select(VerificationResult).where(
                VerificationResult.job_id == row.job_id,
                VerificationResult.question_id == row.question_id,
                VerificationResult.kind == "DOUBLE_CHECK",
            )
        )
        if existing is not None:
            existing.status = status
            existing.detail = detail
            return
        session.add(
            VerificationResult(
                tenant_id=row.tenant_id,
                job_id=row.job_id,
                question_id=row.question_id,
                kind="DOUBLE_CHECK",
                status=status,
                detail=detail,
            )
        )

    def _apply_guard(
        self,
        *,
        session: Session,
        current: CorrectionJob,
        rows: list[QuestionResult],
        validation_failed: bool,
    ) -> str | None:
        """Decide whether this run's marks may stand as the stored result."""

        if not rows:
            return None
        prior_raw = ResultRepository(session).prior_job_totals(
            current.tenant_id, current.submission_id, exclude_job_id=current.id
        )
        prior = (
            PriorResult(
                job_id=prior_raw[0],
                earned=prior_raw[1],
                available=prior_raw[2],
                approved=prior_raw[3],
                teacher_override=prior_raw[4],
            )
            if prior_raw is not None
            else None
        )
        earned = sum(row.awarded_marks for row in rows)
        available = sum(row.max_marks for row in rows)
        decision = evaluate_overwrite(
            prior=prior,
            earned=earned,
            available=available,
            validation_failed=validation_failed,
        )

        runs.record_run(
            session,
            job=current,
            stage=runs.STAGE_GUARD,
            outcome=(
                runs.OUTCOME_BLOCKED
                if decision.action == "BLOCKED"
                else runs.OUTCOME_KEPT_EXISTING
                if decision.action == "KEEP_EXISTING"
                else runs.OUTCOME_OK
            ),
            detail={
                "action": decision.action,
                "confidence": decision.confidence,
                "earned": earned,
                "available": available,
                "prior_job_id": str(prior.job_id) if prior and prior.job_id else None,
                "validation_failed": validation_failed,
            },
        )
        session.commit()

        if decision.may_present:
            # This run may be presented.  A refusal recorded on this same job by
            # an earlier attempt must not keep hiding marks the guard now accepts.
            current.result_source = RESULT_SOURCE_AI
            session.commit()
            return None

        current.result_source = RESULT_SOURCE_REFUSED
        AuditService(session).record(
            tenant_id=current.tenant_id,
            action="result.overwrite_refused",
            entity_type="correction_job",
            entity_id=current.id,
            detail={
                "guard": decision.action,
                "confidence": decision.confidence,
                "reason": decision.reason,
                "earned": earned,
                "available": available,
                "prior_job_id": str(prior.job_id) if prior and prior.job_id else None,
            },
        )
        session.commit()
        return decision.action

    # -- helpers ---------------------------------------------------------
    def _pages(
        self, session: Session, tenant_id: uuid.UUID, submission_id: uuid.UUID
    ) -> list[DocumentPage]:
        documents = DocumentRepository(session).list_for_submission(tenant_id, submission_id)
        pages: list[DocumentPage] = []
        for document in documents:
            if document.status != "PROCESSED":
                continue
            pages.extend(DocumentRepository(session).pages(tenant_id, document.id))
        return pages

    def _submission_hash(
        self, session: Session, tenant_id: uuid.UUID, submission_id: uuid.UUID
    ) -> str | None:
        """A stable digest of the submitted documents, when they have one."""

        digests = sorted(
            str(document.sha256)
            for document in DocumentRepository(session).list_for_submission(
                tenant_id, submission_id
            )
            if getattr(document, "sha256", None)
        )
        return sha256_hex(",".join(digests)) if digests else None

    def _cancelled(self, session: Session, job_id: uuid.UUID) -> bool:
        session.expire_all()
        job = session.get(CorrectionJob, job_id)
        return bool(job and job.cancel_requested)

    def _discard(
        self, session: Session, job_id: uuid.UUID, question_result_ids: list[uuid.UUID]
    ) -> None:
        """A cancelled job must not leave a half-marked paper behind.

        The verification records go with their rows.  Leaving them behind would be
        worse than untidy: the next execution treats a stored verdict as already
        taken, so it would skip a question whose award had been discarded.  The
        archived replies that produced the discarded marks go too; a body whose
        rows are gone is evidence of nothing but itself.
        """

        if not question_result_ids:
            return
        usage_ids = [
            usage_id
            for usage_id in session.scalars(
                select(QuestionResult.provider_usage_id).where(
                    QuestionResult.id.in_(question_result_ids)
                )
            )
            if usage_id is not None
        ]
        if usage_ids:
            session.query(ProviderResponse).filter(
                ProviderResponse.job_id == job_id,
                ProviderResponse.provider_usage_id.in_(usage_ids),
            ).delete(synchronize_session=False)
        question_ids = list(
            session.scalars(
                select(QuestionResult.question_id).where(
                    QuestionResult.id.in_(question_result_ids)
                )
            )
        )
        if question_ids:
            session.query(VerificationResult).filter(
                VerificationResult.job_id == job_id,
                VerificationResult.question_id.in_(question_ids),
            ).delete(synchronize_session=False)
        for model in (CriterionResult, MarkingEvidence):
            session.query(model).filter(
                model.question_result_id.in_(question_result_ids)
            ).delete(synchronize_session=False)
        session.query(QuestionResult).filter(
            QuestionResult.id.in_(question_result_ids)
        ).delete(synchronize_session=False)
        session.commit()


def guard_reason_summary(action: str | None) -> str | None:
    """The sentence the review screen shows for a refused automated result."""

    if action == "BLOCKED":
        return (
            "This run's marks were not presented: the stored result is approved or "
            "the run failed validation. Nothing was overwritten."
        )
    if action == "KEEP_EXISTING":
        return (
            "This run's marks were not presented: they differ from the stored result "
            "by more than the accepted margin, so the stored result was kept for review."
        )
    return None
