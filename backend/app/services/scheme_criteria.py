"""Transcribe, review and approve the mark points a scheme prints.

An uploaded scheme is a PDF; the engine can only award marks against stored
rows.  This module owns the missing middle: turning a printed scheme into rows a
person has reviewed, against one exact blueprint version.

The three steps mirror blueprint approval and keep its ordering:

* ``extract`` transcribes the printed mark points against an **approved**
  blueprint and refuses to store anything unless they cover the paper exactly;
* a person reads the stored rows;
* ``approve`` re-validates those rows against that exact blueprint version and
  records the rules digest, which is what the engine's readiness gate checks.

There is no path from extraction to approval, and no path from approval to
marking that skips :func:`app.correction.scheme_criteria.criteria_readiness`.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..audit.service import AuditService
from ..core.config import Settings
from ..core.errors import AppError, ErrorCode
from ..core.ids import utcnow
from ..core.security import Principal, ensure_exam_manager
from ..correction.scheme_criteria import (
    REASON_CRITERIA_MISSING,
    CoverageReport,
    CriteriaReadiness,
    blueprint_leaves,
    criteria_readiness,
    criteria_rules_hash,
    iter_criteria,
    resolve_question_ids,
    rows_as_document,
    validate,
    with_resolved_question_ids,
)
from ..db.models import (
    ExamBlueprintVersion,
    MarkingCriterion,
    MarkScheme,
    MarkSchemeVersion,
)
from ..db.repositories import BlueprintRepository, MarkSchemeRepository
from ..db.session import get_session_factory
from ..documents.batch_runner import (
    BatchExecution,
    BatchOutcome,
    extraction_acquire_lock,
    extraction_limiter,
    payload_from,
    run_batch_plan,
)
from ..documents.batches import (
    BATCH_MAX_PAGES,
    PagePlan,
    PagePlanError,
    PlannedBatch,
    SourcePage,
    batch_prompt_preamble,
    plan_page_batches,
)
from ..documents.merging import merge_criteria
from ..documents.service import DocumentService
from ..prompts.registry import PromptRegistry
from ..providers.base import LLMInput
from ..schemas.documents import SchemeCriterionCreate, SchemeCriterionUpdate
from ..storage.base import Storage
from .provider_calls import ProviderCallResult, ProviderCallService

PROMPT_ID = "scheme_criteria_extraction"
PURPOSE = "SCHEME_CRITERIA_EXTRACTION"

#: How many original scheme pages one request carries, matching blueprint
#: extraction.  A longer scheme is read in more requests, each of which sends
#: every page it carries as an image; a scanned page has no text layer to fall
#: back on.
MAX_IMAGE_PAGES = BATCH_MAX_PAGES


def criteria_response_schema() -> dict[str, Any]:
    """The OpenAPI subset Gemini's ``responseSchema`` accepts for criteria."""

    alternative = {
        "type": "object",
        "properties": {
            "code": {"type": "string"},
            "marks": {"type": "integer"},
            "rule": {"type": "string"},
            "replaces": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["code", "marks", "replaces"],
    }
    criterion = {
        "type": "object",
        "properties": {
            "code": {"type": "string"},
            "marks": {"type": "integer"},
            "ordinal": {"type": "integer"},
            "description": {"type": "string"},
            "expected_answer": {"type": "string"},
            "required_evidence": {"type": "string"},
            "dependencies": {"type": "array", "items": {"type": "string"}},
            "alternatives": {"type": "array", "items": alternative},
            "award_conditions": {"type": "string"},
            "withhold_conditions": {"type": "string"},
            "source_page": {"type": "integer"},
            "source_quote": {"type": "string"},
        },
        "required": ["code", "marks", "description"],
    }
    question = {
        "type": "object",
        "properties": {
            "question_id": {"type": "string"},
            "source_ref": {
                "type": "object",
                "properties": {
                    "item": {"type": "string"},
                    "pdf_page": {"type": "integer"},
                },
            },
            "criteria": {"type": "array", "items": criterion},
        },
        "required": ["question_id", "criteria"],
    }
    return {
        "type": "object",
        "properties": {
            "questions": {"type": "array", "items": question},
            "total_marks": {"type": "integer"},
            "notes": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["questions", "total_marks"],
    }


def readiness_for(
    rows: list[Any],
    blueprint: ExamBlueprintVersion,
    version: MarkSchemeVersion,
) -> CriteriaReadiness:
    """The engine's own readiness verdict for stored criteria.

    A thin argument-shuffling wrapper so every caller — assignment creation,
    Classroom publication and the API — asks the identical question of the
    identical gate.  It decides nothing itself.
    """

    return criteria_readiness(
        rows,
        blueprint.structure,
        blueprint_version_id=blueprint.id,
        approved_against=version.criteria_blueprint_version_id,
        approved_at=version.criteria_approved_at,
        approved_rules_hash=version.criteria_rules_hash,
    )


def reconcile_max_points(blueprint_total: int, requested: Any) -> Decimal:
    """The coursework's maximum points, or a refusal naming the paper's total.

    Google stores one number, and it is what every published grade is scored
    against.  Letting it differ from the approved paper would put a mark out of
    91 beside a coursework worth 6, and a fractional value would make the
    coursework's denominator disagree with the blueprint's integer total.
    """

    total = Decimal(int(blueprint_total))
    if requested is None:
        return total
    try:
        value = Decimal(str(requested))
    except (InvalidOperation, ValueError) as error:
        raise AppError(
            ErrorCode.CONFLICT,
            f"The coursework's maximum points must be the paper's {total} marks.",
            details={"blueprint_total": int(blueprint_total)},
        ) from error
    if value != value.to_integral_value():
        raise AppError(
            ErrorCode.CONFLICT,
            f"The coursework's maximum points must be a whole number of marks "
            f"({total}); {value} cannot match an integer paper total.",
            details={"blueprint_total": int(blueprint_total)},
        )
    if value != total:
        raise AppError(
            ErrorCode.CONFLICT,
            f"This paper is worth {total} marks, so the coursework's maximum "
            f"points must be {total}, not {value}.",
            details={
                "blueprint_total": int(blueprint_total),
                "requested_max_points": str(value),
            },
        )
    return total


def readiness_of_assignment(
    session: Session,
    *,
    tenant_id: uuid.UUID,
    blueprint_version_id: uuid.UUID | None,
    scheme_version_id: uuid.UUID | None,
) -> CriteriaReadiness:
    """Read an assignment's own configuration and ask the engine's gate.

    A missing blueprint or scheme is not an error to raise from here: it is a
    not-ready answer, so each caller can phrase its own refusal.
    """

    if blueprint_version_id is None or scheme_version_id is None:
        return CriteriaReadiness(
            ready=False,
            reason=REASON_CRITERIA_MISSING,
            problems=("the assignment has no blueprint or mark scheme attached",),
            questions=0,
            total_marks=0,
        )
    blueprint = session.get(ExamBlueprintVersion, blueprint_version_id)
    if blueprint is None or blueprint.tenant_id != tenant_id:
        return CriteriaReadiness(
            ready=False,
            reason=REASON_CRITERIA_MISSING,
            problems=("the assignment's blueprint version cannot be loaded",),
            questions=0,
            total_marks=0,
        )
    version = session.get(MarkSchemeVersion, scheme_version_id)
    if version is None or version.tenant_id != tenant_id:
        return CriteriaReadiness(
            ready=False,
            reason=REASON_CRITERIA_MISSING,
            problems=("the assignment's mark-scheme version cannot be loaded",),
            questions=0,
            total_marks=0,
        )
    rows = MarkSchemeRepository(session).list_criteria(tenant_id, version.id)
    return readiness_for(rows, blueprint, version)


@dataclass(frozen=True, slots=True)
class CriteriaExtractionResult:
    version: MarkSchemeVersion
    criteria: list[MarkingCriterion]
    coverage: CoverageReport
    provider: ProviderCallResult
    #: One record per batch, in page order, for the API and the audit trail.
    batches: tuple[BatchOutcome, ...] = ()
    plan: PagePlan | None = None


@dataclass(frozen=True, slots=True)
class PreparedCriteria:
    """Everything a transcription needs, resolved before the first paid request.

    The durable job validates and plans once (``prepare``), stores each batch's
    reply as it lands, and merges only afterwards (``finalize``), so a resumed
    job reuses the batches it already paid for.
    """

    principal: Principal
    version: MarkSchemeVersion
    scheme: MarkScheme
    blueprint: ExamBlueprintVersion
    document: Any
    plan: PagePlan
    prompt_version: int | None


class SchemeCriteriaService:
    def __init__(
        self,
        session: Session,
        settings: Settings,
        storage: Storage,
        registry: PromptRegistry,
        provider_calls: ProviderCallService,
        *,
        session_factory: Any | None = None,
    ) -> None:
        self.session = session
        self.settings = settings
        self.storage = storage
        self.registry = registry
        self.provider_calls = provider_calls
        # Each batch runs on its own worker thread and therefore its own
        # session; the factory is injectable for tests with their own engine.
        self.session_factory = session_factory or get_session_factory(settings)
        self.schemes = MarkSchemeRepository(session)
        self.blueprints = BlueprintRepository(session)
        self.documents = DocumentService(session, settings, storage)
        self.audit = AuditService(session)

    # -- reads -----------------------------------------------------------
    def get_version(self, tenant_id: uuid.UUID, version_id: uuid.UUID) -> MarkSchemeVersion:
        version = self.schemes.get_version(tenant_id, version_id)
        if version is None:
            raise AppError(ErrorCode.NOT_FOUND, "Mark-scheme version not found.")
        return version

    def criteria(
        self, tenant_id: uuid.UUID, version_id: uuid.UUID
    ) -> list[MarkingCriterion]:
        return self.schemes.list_criteria(tenant_id, version_id)

    def readiness(
        self, tenant_id: uuid.UUID, version_id: uuid.UUID, blueprint_version_id: uuid.UUID
    ) -> CriteriaReadiness:
        version = self.get_version(tenant_id, version_id)
        scheme = self.schemes.get_scheme(tenant_id, version.mark_scheme_id)
        if scheme is None:
            raise AppError(ErrorCode.NOT_FOUND, "Mark scheme not found.")
        blueprint = self._approved_blueprint(tenant_id, scheme.exam_id, blueprint_version_id)
        return readiness_for(
            self.schemes.list_criteria(tenant_id, version.id), blueprint, version
        )

    # -- extraction ------------------------------------------------------
    def prepare(
        self,
        principal: Principal,
        version_id: uuid.UUID,
        *,
        blueprint_version_id: uuid.UUID,
        prompt_version: int | None = None,
    ) -> PreparedCriteria:
        """Validate the request and plan its batches, spending nothing."""

        ensure_exam_manager(principal)
        version, scheme = self._version_and_scheme(principal.tenant_id, version_id)
        if version.status == "SUPERSEDED":
            raise AppError(
                ErrorCode.CONFLICT,
                "A superseded mark scheme cannot be transcribed again.",
            )
        blueprint = self._approved_blueprint(
            principal.tenant_id, scheme.exam_id, blueprint_version_id
        )
        document = self._scheme_document(principal.tenant_id, scheme)

        plan = self._plan(document, principal.tenant_id)
        return PreparedCriteria(
            principal=principal,
            version=version,
            scheme=scheme,
            blueprint=blueprint,
            document=document,
            plan=plan,
            prompt_version=prompt_version,
        )

    def extract(
        self,
        principal: Principal,
        version_id: uuid.UUID,
        *,
        blueprint_version_id: uuid.UUID,
        prompt_version: int | None = None,
    ) -> CriteriaExtractionResult:
        """Transcribe every batch in this call against the approved blueprint."""

        prepared = self.prepare(
            principal,
            version_id,
            blueprint_version_id=blueprint_version_id,
            prompt_version=prompt_version,
        )
        outcomes = self._read(
            prepared.plan,
            blueprint=prepared.blueprint,
            tenant_id=principal.tenant_id,
            prompt_version=prompt_version,
        )
        return self.finalize(prepared, outcomes)

    def finalize(
        self, prepared: PreparedCriteria, outcomes: Sequence[BatchOutcome]
    ) -> CriteriaExtractionResult:
        """Merge the stored replies, validate coverage, and store the rows."""

        principal = prepared.principal
        version = prepared.version
        blueprint = prepared.blueprint
        plan = prepared.plan
        failed = [outcome for outcome in outcomes if not outcome.succeeded]
        if failed:
            raise self._batch_refusal(plan, outcomes, failed)
        merge = merge_criteria(
            [(outcome.batch, outcome.payload) for outcome in outcomes if outcome.payload]
        )
        if not merge.ok:
            raise AppError(
                ErrorCode.EXTRACTION_INVALID,
                "The transcription batches do not agree on one set of mark points, "
                "so nothing was stored. " + "; ".join(merge.conflicts[:4]) + ".",
                details={
                    "plan": plan.describe(),
                    "merge": merge.describe(),
                    "batches": [outcome.describe() for outcome in outcomes],
                },
            )
        provider = outcomes[0].provider
        payload = merge.payload
        # The blueprint is a second, independent reading of the same printed
        # pages, so the two do not always agree on identifier decoration: this
        # reply says "1(a)" where the blueprint says "1a".  Reconciling that
        # spelling is not reconciling the rules — every leaf is still required,
        # marks are still compared exactly, and nothing is invented below — but
        # the stored rows must carry the paper's own identifier or marking could
        # never find them.
        resolution = resolve_question_ids(payload, blueprint.structure)
        payload = with_resolved_question_ids(payload, resolution)
        coverage = validate(payload, blueprint.structure)
        if not coverage.complete:
            # Nothing is written for a transcription that does not cover the
            # paper: a partial set would look like a scheme and mark with holes.
            raise AppError(
                ErrorCode.EXTRACTION_INVALID,
                self._coverage_refusal(coverage),
                details={
                    "usage_id": str(provider.usage_id),
                    "usage_ids": [str(outcome.provider.usage_id) for outcome in outcomes],
                    "problems": list(coverage.problems)[:40],
                    "shortfall": coverage.describe()["shortfall"][:40],
                    "reconciled_question_ids": resolution.renamed,
                    "plan": plan.describe(),
                    "merge": merge.describe(),
                },
            )

        rows = self._replace_rows(principal, version, blueprint, payload)
        self.audit.record(
            tenant_id=principal.tenant_id,
            action="scheme_criteria.extracted",
            entity_type="mark_scheme_version",
            entity_id=version.id,
            actor_type="USER",
            actor_id=principal.user_id,
            detail={
                "blueprint_version_id": str(blueprint.id),
                "questions": len(coverage.lines),
                "criteria": len(rows),
                "total_marks": coverage.total_criteria,
                # The rows above are the authority; a reply whose own total
                # disagreed is recorded so a reviewer can see the mis-count.
                "declared_total": coverage.declared_total,
                "usage_id": str(provider.usage_id),
                "usage_ids": [str(outcome.provider.usage_id) for outcome in outcomes],
                "prompt_id": provider.prompt.prompt_id,
                "prompt_version": provider.prompt.version,
                "reconciled_question_ids": resolution.renamed,
                "plan": plan.describe(),
                "merge": merge.describe(),
                "pages_without_provenance": merge.warnings,
                "batch_pages": [
                    {
                        "number": outcome.batch.number,
                        "pages": list(outcome.page_indexes),
                        "duration_ms": outcome.duration_ms,
                        "attempts": outcome.attempts,
                    }
                    for outcome in outcomes
                ],
            },
        )
        self.session.commit()
        return CriteriaExtractionResult(
            version=version,
            criteria=rows,
            coverage=coverage,
            provider=provider,
            batches=tuple(outcomes),
            plan=plan,
        )

    # -- approval --------------------------------------------------------
    def approve(
        self,
        principal: Principal,
        version_id: uuid.UUID,
        *,
        blueprint_version_id: uuid.UUID,
        reason: str,
    ) -> MarkSchemeVersion:
        ensure_exam_manager(principal)
        clean_reason = (reason or "").strip()
        if not clean_reason:
            raise AppError(
                ErrorCode.VALIDATION_ERROR,
                "A reason is required to approve marking criteria.",
            )
        version, scheme = self._version_and_scheme(principal.tenant_id, version_id)
        if version.status == "SUPERSEDED":
            raise AppError(
                ErrorCode.CONFLICT, "A superseded mark scheme cannot be approved."
            )
        blueprint = self._approved_blueprint(
            principal.tenant_id, scheme.exam_id, blueprint_version_id
        )
        rows = self.schemes.list_criteria(principal.tenant_id, version.id)
        if not rows:
            raise AppError(
                ErrorCode.ASSIGNMENT_NOT_READY,
                "This scheme version has no transcribed criteria, so there is "
                "nothing to approve. Extract them first.",
            )

        # The rows are re-checked, not the reply: this is the set that will mark.
        coverage = validate(rows_as_document(rows), blueprint.structure)
        if not coverage.complete:
            raise AppError(
                ErrorCode.CONFLICT,
                "The stored criteria do not cover this blueprint exactly, so "
                "they cannot be approved. Extract them again against this "
                "blueprint version.",
                details={
                    "problems": list(coverage.problems)[:40],
                    "shortfall": coverage.describe()["shortfall"][:40],
                },
            )

        version.criteria_blueprint_version_id = blueprint.id
        version.criteria_blueprint_hash = blueprint.content_hash
        version.criteria_rules_hash = criteria_rules_hash(rows, blueprint.structure)
        version.criteria_approved_at = utcnow()
        version.criteria_approved_by = principal.user_id
        version.criteria_approval_reason = clean_reason[:2000]
        self.audit.record(
            tenant_id=principal.tenant_id,
            action="scheme_criteria.approved",
            entity_type="mark_scheme_version",
            entity_id=version.id,
            actor_type="USER",
            actor_id=principal.user_id,
            detail={
                "blueprint_version_id": str(blueprint.id),
                "questions": len(coverage.lines),
                "total_marks": coverage.total_criteria,
                "rules_hash": version.criteria_rules_hash,
                "reason": clean_reason[:500],
            },
        )
        self.session.commit()
        return version

    # -- manual authoring ------------------------------------------------
    def add_criterion(
        self,
        principal: Principal,
        version_id: uuid.UUID,
        payload: SchemeCriterionCreate,
    ) -> MarkingCriterion:
        """Add one mark point a person typed, before any approval exists.

        The question must be a scoreable leaf of the blueprint this scheme is
        being written against, and the question's stored mark points may never
        exceed its maximum.  Nothing is invented: a missing question stays
        missing and the readiness gate keeps refusing the scheme.
        """

        ensure_exam_manager(principal)
        version, scheme = self._version_and_scheme(principal.tenant_id, version_id)
        self._writable(version)
        blueprint = self._approved_blueprint(
            principal.tenant_id, scheme.exam_id, payload.blueprint_version_id
        )
        question_id = payload.question_id.strip()
        leaves = blueprint_leaves(blueprint.structure)
        if question_id not in leaves:
            raise AppError(
                ErrorCode.VALIDATION_ERROR,
                f"Question {question_id!r} is not a scoreable leaf of this blueprint.",
            )
        rows = self.schemes.list_criteria(principal.tenant_id, version.id)
        recorded = sum(row.marks for row in rows if row.question_id == question_id)
        remaining = leaves[question_id] - recorded
        if payload.marks > remaining:
            raise AppError(
                ErrorCode.VALIDATION_ERROR,
                f"Question {question_id} has {remaining} mark(s) left; "
                f"a {payload.marks}-mark criterion would exceed its maximum.",
            )
        code = payload.code.strip().upper()
        if any(
            row.question_id == question_id
            and row.code.upper() == code
            and row.ordinal == payload.ordinal
            for row in rows
        ):
            raise AppError(
                ErrorCode.CONFLICT,
                f"Question {question_id} already has criterion {code} at that position.",
            )
        row = MarkingCriterion(
            tenant_id=principal.tenant_id,
            scheme_version_id=version.id,
            blueprint_version_id=blueprint.id,
            question_id=question_id,
            code=code,
            marks=payload.marks,
            ordinal=payload.ordinal,
            description=payload.description.strip(),
            expected_answer=(payload.expected_answer or "").strip() or None,
            award_conditions=(payload.award_conditions or "").strip() or None,
            withhold_conditions=(payload.withhold_conditions or "").strip() or None,
            dependencies=[],
            alternatives=[],
            source_ref={},
        )
        self.session.add(row)
        self.audit.record(
            tenant_id=principal.tenant_id,
            action="scheme_criteria.manually_created",
            entity_type="marking_criterion",
            entity_id=row.id,
            actor_type="USER",
            actor_id=principal.user_id,
            detail={
                "scheme_version_id": str(version.id),
                "blueprint_version_id": str(blueprint.id),
                "question_id": question_id,
                "code": code,
                "marks": payload.marks,
            },
        )
        self.session.commit()
        self.session.refresh(row)
        return row

    def update_criterion(
        self,
        principal: Principal,
        version_id: uuid.UUID,
        criterion_id: uuid.UUID,
        payload: SchemeCriterionUpdate,
    ) -> MarkingCriterion:
        ensure_exam_manager(principal)
        version, scheme = self._version_and_scheme(principal.tenant_id, version_id)
        self._writable(version)
        row = self._criterion_row(principal.tenant_id, version.id, criterion_id)
        blueprint_id = payload.blueprint_version_id or row.blueprint_version_id
        if blueprint_id is None:
            raise AppError(
                ErrorCode.VALIDATION_ERROR,
                "This criterion names no blueprint version; supply one to validate its marks.",
            )
        blueprint = self._approved_blueprint(
            principal.tenant_id, scheme.exam_id, blueprint_id
        )
        leaves = blueprint_leaves(blueprint.structure)
        if row.question_id not in leaves:
            raise AppError(
                ErrorCode.VALIDATION_ERROR,
                f"Question {row.question_id!r} is not a scoreable leaf of this blueprint.",
            )
        if payload.marks is not None:
            rows = self.schemes.list_criteria(principal.tenant_id, version.id)
            recorded = sum(
                item.marks
                for item in rows
                if item.question_id == row.question_id and item.id != row.id
            )
            remaining = leaves[row.question_id] - recorded
            if payload.marks > remaining:
                raise AppError(
                    ErrorCode.VALIDATION_ERROR,
                    f"Question {row.question_id} has {remaining} mark(s) left; "
                    f"a {payload.marks}-mark criterion would exceed its maximum.",
                )
        changes: dict[str, Any] = {}
        for field in (
            "marks",
            "description",
            "expected_answer",
            "award_conditions",
            "withhold_conditions",
        ):
            value = getattr(payload, field)
            if value is None:
                continue
            changes[field] = value.strip() if isinstance(value, str) else value
        if not changes:
            return row
        for field, value in changes.items():
            setattr(row, field, value)
        row.blueprint_version_id = blueprint.id
        self.audit.record(
            tenant_id=principal.tenant_id,
            action="scheme_criteria.manually_updated",
            entity_type="marking_criterion",
            entity_id=row.id,
            actor_type="USER",
            actor_id=principal.user_id,
            detail={
                "scheme_version_id": str(version.id),
                "question_id": row.question_id,
                "code": row.code,
                "fields": sorted(changes),
            },
        )
        self.session.commit()
        self.session.refresh(row)
        return row

    def delete_criterion(
        self,
        principal: Principal,
        version_id: uuid.UUID,
        criterion_id: uuid.UUID,
    ) -> None:
        ensure_exam_manager(principal)
        version, _scheme = self._version_and_scheme(principal.tenant_id, version_id)
        self._writable(version)
        row = self._criterion_row(principal.tenant_id, version.id, criterion_id)
        detail = {
            "scheme_version_id": str(version.id),
            "question_id": row.question_id,
            "code": row.code,
            "marks": row.marks,
        }
        self.session.delete(row)
        self.audit.record(
            tenant_id=principal.tenant_id,
            action="scheme_criteria.manually_removed",
            entity_type="marking_criterion",
            entity_id=criterion_id,
            actor_type="USER",
            actor_id=principal.user_id,
            detail=detail,
        )
        self.session.commit()

    def revise(
        self, principal: Principal, version_id: uuid.UUID
    ) -> MarkSchemeVersion:
        """Carry an approved scheme into a new, unapproved version.

        Approved rows are immutable, so a correction to them is a new version:
        the copies start with no approval trail and the engine keeps refusing
        them until a person approves the copy against a blueprint.
        """

        ensure_exam_manager(principal)
        version, scheme = self._version_and_scheme(principal.tenant_id, version_id)
        if version.criteria_approved_at is None:
            raise AppError(
                ErrorCode.CONFLICT,
                "This scheme has no approved criteria to revise; edit it directly.",
            )
        rows = self.schemes.list_criteria(principal.tenant_id, version.id)
        latest = self.session.scalar(
            select(func.max(MarkSchemeVersion.version)).where(
                MarkSchemeVersion.mark_scheme_id == scheme.id
            )
        )
        number = int(latest or version.version) + 1
        digest = hashlib.sha256(
            f"{version.content_hash}:manual-revision:{number}".encode()
        ).hexdigest()
        revised = MarkSchemeVersion(
            tenant_id=principal.tenant_id,
            mark_scheme_id=scheme.id,
            version=number,
            status="DRAFT",
            source="REVISION",
            content_hash=digest,
        )
        self.session.add(revised)
        self.session.flush()
        self.session.add_all(
            [
                MarkingCriterion(
                    tenant_id=principal.tenant_id,
                    scheme_version_id=revised.id,
                    blueprint_version_id=row.blueprint_version_id,
                    question_id=row.question_id,
                    code=row.code,
                    marks=row.marks,
                    ordinal=row.ordinal,
                    description=row.description,
                    required_evidence=row.required_evidence,
                    dependencies=list(row.dependencies or []),
                    alternatives=list(row.alternatives or []),
                    award_conditions=row.award_conditions,
                    withhold_conditions=row.withhold_conditions,
                    source_ref=dict(row.source_ref or {}),
                    question_text=row.question_text,
                    expected_answer=row.expected_answer,
                    source_page=row.source_page,
                    source_quote=row.source_quote,
                )
                for row in rows
            ]
        )
        self.audit.record(
            tenant_id=principal.tenant_id,
            action="scheme_version.revised",
            entity_type="mark_scheme_version",
            entity_id=revised.id,
            actor_type="USER",
            actor_id=principal.user_id,
            detail={
                "source_version_id": str(version.id),
                "version": number,
                "criteria": len(rows),
            },
        )
        self.session.commit()
        self.session.refresh(revised)
        return revised

    def _writable(self, version: MarkSchemeVersion) -> None:
        if version.status == "SUPERSEDED":
            raise AppError(
                ErrorCode.CONFLICT, "A superseded mark scheme cannot be changed."
            )
        if version.criteria_approved_at is not None:
            raise AppError(
                ErrorCode.CONFLICT,
                "These criteria are approved and cannot be edited. "
                "Create a new scheme version first.",
            )

    def _criterion_row(
        self,
        tenant_id: uuid.UUID,
        version_id: uuid.UUID,
        criterion_id: uuid.UUID,
    ) -> MarkingCriterion:
        row = self.session.scalar(
            select(MarkingCriterion).where(
                MarkingCriterion.tenant_id == tenant_id,
                MarkingCriterion.scheme_version_id == version_id,
                MarkingCriterion.id == criterion_id,
            )
        )
        if row is None:
            raise AppError(ErrorCode.NOT_FOUND, "Marking criterion not found.")
        return row

    # -- helpers ---------------------------------------------------------
    def _version_and_scheme(
        self, tenant_id: uuid.UUID, version_id: uuid.UUID
    ) -> tuple[MarkSchemeVersion, MarkScheme]:
        version = self.get_version(tenant_id, version_id)
        scheme = self.schemes.get_scheme(tenant_id, version.mark_scheme_id)
        if scheme is None:
            raise AppError(ErrorCode.NOT_FOUND, "Mark scheme not found.")
        return version, scheme

    def _approved_blueprint(
        self,
        tenant_id: uuid.UUID,
        exam_id: uuid.UUID,
        blueprint_version_id: uuid.UUID,
    ) -> ExamBlueprintVersion:
        blueprint = self.blueprints.get(tenant_id, blueprint_version_id)
        if blueprint is None or blueprint.exam_id != exam_id:
            raise AppError(
                ErrorCode.NOT_FOUND,
                "Blueprint version not found for this exam.",
            )
        if blueprint.status != "APPROVED":
            raise AppError(
                ErrorCode.BLUEPRINT_NOT_APPROVED,
                "Criteria are reviewed against an approved blueprint. Approve "
                f"blueprint version {blueprint.version} first, then extract.",
                details={"blueprint_status": blueprint.status},
            )
        return blueprint

    def _scheme_document(self, tenant_id: uuid.UUID, scheme: MarkScheme):
        if scheme.document_id is None:
            raise AppError(
                ErrorCode.CONFLICT,
                "This mark-scheme version has no uploaded document to transcribe.",
            )
        document = self.documents.get(tenant_id, scheme.document_id)
        if document.kind != "MARK_SCHEME" or document.status != "PROCESSED":
            raise AppError(
                ErrorCode.CONFLICT,
                "The mark-scheme document is not processed and available for "
                "transcription.",
            )
        return document

    @staticmethod
    def _coverage_refusal(coverage: CoverageReport) -> str:
        """The refusal, naming what a person actually has to fix.

        "Review the scheme pages and extract again" on its own left every failed
        attempt indistinguishable from a provider fault, so the validator's own
        findings travel in the message a teacher reads.
        """

        if coverage.problems:
            named = "; ".join(coverage.problems[:4])
            remaining = len(coverage.problems) - 4
            if remaining > 0:
                named = f"{named}; and {remaining} more"
            detail = f"Rejected: {named}."
        else:
            detail = "The coverage check recorded no finding."
        return (
            "The transcribed criteria do not cover this paper exactly, so "
            f"nothing was stored. {detail} Review the scheme pages and "
            "extract again."
        )

    def _plan(self, document, tenant_id: uuid.UUID) -> PagePlan:
        """The scheme's own pages, split into complete extraction batches."""

        pages = self.documents.page_images(tenant_id, document.id)
        try:
            return plan_page_batches(
                [
                    SourcePage(
                        page_index=int(page.page_index),
                        text_excerpt=page.text_excerpt,
                        image=image,
                    )
                    for page, image in pages
                ],
                image_budget_bytes=self.settings.extraction.image_budget_bytes,
            )
        except PagePlanError as error:
            raise AppError(
                ErrorCode.DOCUMENT_REJECTED,
                "This scheme cannot be split into complete transcription batches, "
                f"so nothing was transcribed: {error}",
                details={"max_pages_per_batch": MAX_IMAGE_PAGES},
            ) from error

    def _batch_inputs(
        self, plan: PagePlan, batch: PlannedBatch, blueprint: ExamBlueprintVersion
    ) -> list[LLMInput]:
        expected = blueprint_leaves(blueprint.structure)
        listing = "\n".join(
            f"- {question_id}: {marks} mark(s)"
            for question_id, marks in expected.items()
        )
        inputs: list[LLMInput] = [
            LLMInput.text_part(
                "Blueprint leaves for this paper "
                f"({len(expected)} questions, {sum(expected.values())} marks):\n"
                f"{listing}\n\n"
                "Transcribe the printed mark points for exactly these question "
                "ids. Their marks must add up to the marks listed."
            ),
            LLMInput.text_part(batch_prompt_preamble(plan, batch)),
        ]
        # Every page this batch carries goes in as an image.  The previous
        # implementation sent only the first 24 pages as images and everything
        # later as text, which is why a scanned page past page 24 reached the
        # model as an empty string; a batch never contains such a page now.
        for offset, page in enumerate(batch.pages):
            inputs.append(
                LLMInput.text_part(f"\n--- scheme page {page.page_index} ---\n")
            )
            inputs.append(
                LLMInput.image_part(batch.fitted.images[offset], batch.fitted.mime)
            )
        return inputs

    def _read(
        self,
        plan: PagePlan,
        *,
        blueprint: ExamBlueprintVersion,
        tenant_id: uuid.UUID,
        prompt_version: int | None,
    ) -> list[BatchOutcome]:
        """Send every batch through the unchanged provider-call path.

        Each worker thread leases its own credential, so each request is charged
        to one key pool's own budget.  The shared lock serialises only the lease
        and reservation, never the provider call that follows it.
        """

        settings = self.settings

        def execute(batch: PlannedBatch) -> BatchExecution:
            return self.execute_batch(
                plan,
                batch,
                blueprint=blueprint,
                tenant_id=tenant_id,
                prompt_version=prompt_version,
            )

        return run_batch_plan(
            plan,
            execute=execute,
            concurrency=settings.extraction.max_parallel_batches,
            max_attempts=settings.extraction.batch_max_attempts,
            limiter=extraction_limiter(settings.extraction.max_parallel_extractions),
        )

    def execute_batch(
        self,
        plan: PagePlan,
        batch: PlannedBatch,
        *,
        blueprint: ExamBlueprintVersion,
        tenant_id: uuid.UUID,
        prompt_version: int | None,
        session: Session | None = None,
    ) -> BatchExecution:
        """One transcription request, on a session the caller may own."""

        inputs = self._batch_inputs(plan, batch, blueprint)
        target = session if session is not None else self.session_factory()
        try:
            calls = ProviderCallService(
                target,
                self.settings,
                self.provider_calls.provider,
                self.registry,
                acquire_lock=extraction_acquire_lock(),
            )
            result = calls.call(
                tenant_id=tenant_id,
                purpose=PURPOSE,
                prompt_id=PROMPT_ID,
                inputs=tuple(inputs),
                prompt_version=prompt_version,
                response_schema=criteria_response_schema(),
                max_output_tokens=32768,
            )
        finally:
            if session is None:
                target.close()
        return BatchExecution(
            payload=payload_from(result, label="A batch of the criteria transcription"),
            provider=result,
        )

    @staticmethod
    def _batch_refusal(
        plan: PagePlan, outcomes: list[BatchOutcome], failed: list[BatchOutcome]
    ) -> AppError:
        """A refusal that names the pages not transcribed, and stores nothing."""

        provider_only = all(
            outcome.error_code
            in {ErrorCode.PROVIDER_UNAVAILABLE.value, ErrorCode.SERVICE_NOT_READY.value}
            for outcome in failed
        )
        named = "; ".join(
            f"batch {outcome.batch.number} ({outcome.batch.page_label}): "
            f"{outcome.error_message or outcome.error_code or 'failed'}"
            for outcome in failed[:4]
        )
        return AppError(
            ErrorCode.PROVIDER_UNAVAILABLE if provider_only else ErrorCode.EXTRACTION_INVALID,
            f"Nothing was transcribed: {len(failed)} of {len(outcomes)} extraction "
            f"batch(es) did not complete, so this scheme has no complete reading. {named}."
            + (
                " The provider was unavailable; extract again to retry the "
                "unfinished batches."
                if provider_only
                else " Review the named pages and extract again."
            ),
            details={
                "plan": plan.describe(),
                "batches": [outcome.describe() for outcome in outcomes],
            },
        )

    def _replace_rows(
        self,
        principal: Principal,
        version: MarkSchemeVersion,
        blueprint: ExamBlueprintVersion,
        payload: dict[str, Any],
    ) -> list[MarkingCriterion]:
        """Store the reviewed transcription as this version's only rows.

        Replacing the set is what keeps the stored rules equal to the rules a
        person last approved.  The approval trail is cleared in the same
        transaction: rows that changed are not the rows that were approved, and
        the engine's digest check must see that rather than a stale timestamp.
        """

        self.session.execute(
            delete(MarkingCriterion).where(
                MarkingCriterion.tenant_id == principal.tenant_id,
                MarkingCriterion.scheme_version_id == version.id,
            )
        )
        created = [
            MarkingCriterion(
                tenant_id=principal.tenant_id,
                scheme_version_id=version.id,
                blueprint_version_id=blueprint.id,
                question_id=row["question_id"],
                code=row["code"],
                marks=row["marks"],
                ordinal=row["ordinal"],
                description=row["description"] or row["code"],
                # The printed answer is part of the reviewed rules, not
                # decoration: the digest covers it and comparison marking reads
                # it, so it must be stored with the row it belongs to.
                expected_answer=row["expected_answer"],
                required_evidence=row["required_evidence"],
                dependencies=row["dependencies"],
                alternatives=row["alternatives"],
                award_conditions=row["award_conditions"],
                withhold_conditions=row["withhold_conditions"],
                source_ref=row["source_ref"],
                source_page=row["source_page"],
                source_quote=row["source_quote"],
            )
            for row in iter_criteria(payload)
        ]
        version.criteria_blueprint_version_id = None
        version.criteria_blueprint_hash = None
        version.criteria_rules_hash = None
        version.criteria_approved_at = None
        version.criteria_approved_by = None
        version.criteria_approval_reason = None
        self.session.add_all(created)
        self.session.flush()
        return created
