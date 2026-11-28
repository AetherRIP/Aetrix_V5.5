"""Manual-correction intake.

A manual correction is an ordinary correction job.  This module only assembles
the records the existing engine already requires — an exam, an approved scheme,
an approved blueprint and criteria, an assignment, a submission and its
documents — then asks :class:`JobService` to queue the job.  It never marks
anything itself and it has no fallback pipeline.

The intake is deliberately isolated from Classroom and from general exam
management.  Every object it creates is named as a manual-correction paper and
the job carries the ``manual:`` idempotency prefix, which is what the history
read uses to find these runs again.

An account of any workspace role may use this workspace tool.  The service
methods that normally require an exam manager are called under a scoped
operator principal whose user id is still the caller's.  That elevation is
confined to objects this request creates; it does not add a route that can
manage arbitrary exams, and the caller's real role is recorded on the audit
event.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..audit.service import AuditService
from ..core.config import Settings
from ..core.errors import AppError, ErrorCode
from ..core.ids import content_hash, sha256_hex
from ..core.security import Principal
from ..db.models import (
    Assignment,
    CorrectionJob,
    Exam,
    ExamBlueprintVersion,
    MarkSchemeVersion,
    Submission,
)
from ..db.repositories import BlueprintRepository, JobRepository, MarkSchemeRepository
from ..documents.blueprint_extraction import BlueprintExtractionService
from ..documents.service import DocumentService
from ..jobs.service import JobService
from ..prompts.registry import PromptRegistry
from ..schemas.api import (
    AssignmentCreate,
    CorrectionCreate,
    ExamCreate,
    SubmissionCreate,
)
from ..schemas.blueprint import BlueprintPut, BlueprintStructure
from ..storage.base import Storage
from .exams import AssignmentService, BlueprintService, ExamService, SubmissionService
from .provider_calls import ProviderCallService
from .scheme_criteria import SchemeCriteriaService
from .schemes import SchemeService


@dataclass(frozen=True, slots=True)
class ManualCorrectionInput:
    student_ref: str
    board: str | None
    subject: str | None
    qualification: str | None
    paper_code: str | None
    marking_mode: str | None
    student_filename: str
    student_mime: str
    student_bytes: bytes
    scheme_filename: str
    scheme_mime: str
    scheme_bytes: bytes
    question_paper_filename: str | None = None
    question_paper_mime: str | None = None
    question_paper_bytes: bytes | None = None


#: Every exam this service creates is titled with this prefix.  It is what lets a
#: later attempt recognise its own earlier work without a new table.
MANUAL_TITLE_PREFIX = "Manual correction"


@dataclass(frozen=True, slots=True)
class PriorAttempt:
    """The stage records an interrupted intake for these exact files left behind."""

    exam: Exam
    scheme_version: MarkSchemeVersion
    blueprint: ExamBlueprintVersion | None
    assignment: Assignment | None
    submission: Submission | None


def manual_correction_key(principal: Principal, payload: ManualCorrectionInput) -> str:
    """The stable identity of one intake request.

    Module-level so the API can serialise simultaneous submissions of the same
    files on it before a database session exists.
    """

    return ManualCorrectionService._idempotency_key(principal, payload)


class ManualCorrectionService:
    """Create the records one manual correction needs, through existing services."""

    def __init__(
        self,
        session: Session,
        settings: Settings,
        storage: Storage,
        registry: PromptRegistry,
        provider_calls: ProviderCallService,
    ) -> None:
        self.session = session
        self.settings = settings
        self.storage = storage
        self.registry = registry
        self.provider_calls = provider_calls
        self.jobs = JobRepository(session)
        self.schemes = MarkSchemeRepository(session)
        self.blueprints = BlueprintRepository(session)
        self.audit = AuditService(session)

    def create(self, principal: Principal, payload: ManualCorrectionInput) -> CorrectionJob:
        if not payload.student_bytes:
            raise AppError(ErrorCode.VALIDATION_ERROR, "The student's work is empty.")
        if not payload.scheme_bytes:
            raise AppError(ErrorCode.VALIDATION_ERROR, "The mark scheme is empty.")

        key = self._idempotency_key(principal, payload)
        existing = self.jobs.find_by_idempotency(principal.tenant_id, key)
        if existing is not None:
            return existing

        operator = replace(principal, role="TEACHER")
        label = self._label(payload)

        # Every stage below commits before the next one starts: the exam, the
        # approved scheme, any extracted structure and any transcribed criteria
        # outlive a later refusal.  Looking for that work first is what makes
        # "submit the same two files again" a resume instead of a second
        # three-minute transcription behind an overloaded model.
        prior = self._prior_attempt(principal, payload, label)
        exam: Exam
        scheme_version: MarkSchemeVersion
        blueprint: ExamBlueprintVersion | None
        assignment: Assignment | None
        submission: Submission | None

        if prior is None:
            exam_title = self._exam_title(label, payload)
            exam = ExamService(self.session).create(
                operator,
                ExamCreate(
                    title=exam_title,
                    board=self._clean(payload.board, 80),
                    paper_code=self._clean(payload.paper_code, 80),
                ),
            )

            scheme_service = SchemeService(self.session, self.settings, self.storage)
            _scheme, scheme_version = scheme_service.upload(
                operator,
                exam.id,
                title=f"{exam_title} — mark scheme",
                filename=payload.scheme_filename,
                declared_mime=payload.scheme_mime,
                data=payload.scheme_bytes,
            )
            # The user supplied this scheme for this isolated paper.  The
            # extraction below is the review step: only a complete transcription
            # is stored, and the blueprint/approval gates still run in order.
            scheme_service.approve(
                operator,
                scheme_version.id,
                "Manual correction setup: uploaded mark scheme accepted for this isolated paper.",
            )
            blueprint = None
            assignment = None
            submission = None
        else:
            exam = prior.exam
            scheme_version = prior.scheme_version
            blueprint = prior.blueprint
            assignment = prior.assignment
            submission = prior.submission
            self.audit.record(
                tenant_id=principal.tenant_id,
                action="manual_correction.resumed",
                entity_type="exam",
                entity_id=exam.id,
                actor_type="USER",
                actor_id=principal.user_id,
                detail={
                    "scheme_version_id": str(scheme_version.id),
                    "blueprint_approved": blueprint is not None,
                    "assignment_reused": assignment is not None,
                    "submission_reused": submission is not None,
                    "idempotency_key": key,
                },
            )

        try:
            if blueprint is None:
                blueprint = self._blueprint_for(operator, exam, scheme_version)
            self._criteria_for(operator, scheme_version, blueprint)
        except AppError as error:
            raise self._resume_hint(error) from error

        if assignment is None:
            assignment = AssignmentService(self.session).create(
                operator,
                AssignmentCreate(
                    exam_id=exam.id,
                    blueprint_version_id=blueprint.id,
                    scheme_version_id=scheme_version.id,
                    name=f"Manual correction · {label}",
                    review_mode=self._review_mode(payload.marking_mode),
                ),
                allow_unassigned=True,
            )

        if submission is None:
            student_hash = sha256_hex(payload.student_bytes)
            submission = SubmissionService(self.session).create(
                operator,
                SubmissionCreate(
                    assignment_id=assignment.id,
                    student_ref=label,
                    content_hash=student_hash,
                ),
            )
            DocumentService(self.session, self.settings, self.storage).ingest_for_submission(
                operator,
                submission.id,
                filename=payload.student_filename,
                declared_mime=payload.student_mime,
                data=payload.student_bytes,
            )
            if payload.question_paper_bytes:
                DocumentService(self.session, self.settings, self.storage).ingest_for_exam(
                    operator,
                    exam.id,
                    kind="QUESTION_PAPER",
                    filename=payload.question_paper_filename or "question-paper",
                    declared_mime=payload.question_paper_mime or "application/octet-stream",
                    data=payload.question_paper_bytes,
                )

        creation = JobService(self.session, self.settings).create(
            operator,
            CorrectionCreate(
                assignment_id=assignment.id,
                submission_id=submission.id,
                idempotency_key=key,
                marking_mode=payload.marking_mode or None,
            ),
        )
        self.audit.record(
            tenant_id=principal.tenant_id,
            action="manual_correction.created",
            entity_type="correction_job",
            entity_id=creation.job.id,
            actor_type="USER",
            actor_id=principal.user_id,
            detail={
                "exam_id": str(exam.id),
                "assignment_id": str(assignment.id),
                "submission_id": str(submission.id),
                "caller_role": principal.role,
                "scoped_operator": operator.role,
                "idempotency_key": key,
            },
        )
        self.session.commit()
        return creation.job

    # -- resuming an interrupted intake ----------------------------------
    def _prior_attempt(
        self, principal: Principal, payload: ManualCorrectionInput, label: str
    ) -> PriorAttempt | None:
        """The stored stages of an earlier attempt at these exact two files.

        The scheme's content hash is the document's hash, so it identifies the
        uploaded PDF exactly; the exam title carries the label, so two different
        scripts of the same paper are not folded into one attempt.  Only exams
        this service created are considered, so a normal exam that happens to use
        the same scheme is never adopted.
        """

        prefix = f"{MANUAL_TITLE_PREFIX} · {label}"
        versions = self.session.scalars(
            select(MarkSchemeVersion)
            .where(
                MarkSchemeVersion.tenant_id == principal.tenant_id,
                MarkSchemeVersion.content_hash == sha256_hex(payload.scheme_bytes),
            )
            .order_by(MarkSchemeVersion.created_at.desc())
        ).all()
        if not versions:
            return None
        student_hash = sha256_hex(payload.student_bytes)
        for version in versions:
            scheme = self.schemes.get_scheme(principal.tenant_id, version.mark_scheme_id)
            if scheme is None:
                continue
            exam = self.session.get(Exam, scheme.exam_id)
            if exam is None or exam.tenant_id != principal.tenant_id:
                continue
            if not exam.title.startswith(prefix):
                continue
            blueprint = self.blueprints.latest_approved(principal.tenant_id, exam.id)
            assignment = self.session.scalar(
                select(Assignment)
                .where(
                    Assignment.tenant_id == principal.tenant_id,
                    Assignment.exam_id == exam.id,
                )
                .order_by(Assignment.created_at.desc())
                .limit(1)
            )
            submission = None
            if assignment is not None:
                submission = self.session.scalar(
                    select(Submission)
                    .where(
                        Submission.tenant_id == principal.tenant_id,
                        Submission.assignment_id == assignment.id,
                        Submission.content_hash == student_hash,
                    )
                    .limit(1)
                )
            return PriorAttempt(
                exam=exam,
                scheme_version=version,
                blueprint=blueprint,
                assignment=assignment,
                submission=submission,
            )
        return None

    def _blueprint_for(
        self, operator: Principal, exam: Exam, scheme_version: MarkSchemeVersion
    ) -> ExamBlueprintVersion:
        """An approved structure for this exam, extracting only when none exists.

        A draft left by an interrupted run is approved in place: extraction is the
        expensive step and its result is already stored, so asking the model again
        would spend a request to reproduce bytes this process already has.
        """

        approved = self.blueprints.latest_approved(operator.tenant_id, exam.id)
        if approved is not None:
            return approved
        reason = "Manual correction setup: extracted question structure accepted."
        draft = self.blueprints.latest(operator.tenant_id, exam.id)
        if draft is not None and draft.status == "DRAFT":
            return BlueprintService(self.session).put(
                operator,
                exam.id,
                BlueprintPut(
                    structure=BlueprintStructure.model_validate(draft.structure),
                    approve=True,
                    reason=reason,
                ),
            )
        extracted = BlueprintExtractionService(
            self.session, self.settings, self.storage, self.registry, self.provider_calls
        ).extract(operator, exam.id, scheme_version.id)
        return BlueprintService(self.session).put(
            operator,
            exam.id,
            BlueprintPut(
                structure=extracted.blueprint.structure,
                approve=True,
                reason=reason,
            ),
        )

    def _criteria_for(
        self,
        operator: Principal,
        scheme_version: MarkSchemeVersion,
        blueprint: ExamBlueprintVersion,
    ) -> None:
        """Approved mark points against this exact structure, transcribing if needed.

        Rows already transcribed against this blueprint version are approved, not
        replaced: the transcription is what a refusal interrupted, and re-running
        it would throw away a usable answer to the same question.
        """

        criteria_service = SchemeCriteriaService(
            self.session, self.settings, self.storage, self.registry, self.provider_calls
        )
        version = criteria_service.get_version(operator.tenant_id, scheme_version.id)
        rows = criteria_service.criteria(operator.tenant_id, version.id)
        against_this_structure = version.criteria_blueprint_version_id == blueprint.id
        if against_this_structure and version.criteria_approved_at is not None:
            return
        reason = "Manual correction setup: transcribed mark points accepted for this paper."
        if rows and against_this_structure:
            criteria_service.approve(
                operator,
                version.id,
                blueprint_version_id=blueprint.id,
                reason=reason,
            )
            return
        criteria_service.extract(
            operator,
            version.id,
            blueprint_version_id=blueprint.id,
        )
        criteria_service.approve(
            operator,
            version.id,
            blueprint_version_id=blueprint.id,
            reason=reason,
        )

    @staticmethod
    def _resume_hint(error: AppError) -> AppError:
        """A provider refusal that says the stored stages can be resumed.

        The message is the provider layer's own verdict plus what this intake
        guarantees: no completed stage is discarded, so the same files submitted
        again continue from the failure instead of repeating the transcription.
        """

        if error.code is not ErrorCode.PROVIDER_UNAVAILABLE:
            return error
        return AppError(
            error.code,
            error.message
            + " Everything already prepared for this paper is stored: submitting the "
            "same two files again continues from the stage that failed instead of "
            "transcribing the scheme again.",
            details={**error.details, "resumable": True},
        )

    def list(self, tenant_id: uuid.UUID, *, limit: int = 50) -> list[CorrectionJob]:
        return list(
            self.session.scalars(
                select(CorrectionJob)
                .where(
                    CorrectionJob.tenant_id == tenant_id,
                    CorrectionJob.idempotency_key.like("manual:%"),
                )
                .order_by(CorrectionJob.created_at.desc())
                .limit(limit)
            )
        )

    @staticmethod
    def _clean(value: str | None, limit: int) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned[:limit] if cleaned else None

    @staticmethod
    def _label(payload: ManualCorrectionInput) -> str:
        cleaned = (payload.student_ref or "").strip()
        return (cleaned or "Unlabelled script")[:120]

    @staticmethod
    def _exam_title(label: str, payload: ManualCorrectionInput) -> str:
        parts = ["Manual correction", label]
        for value in (payload.subject, payload.qualification, payload.paper_code):
            cleaned = (value or "").strip()
            if cleaned:
                parts.append(cleaned[:80])
        return " · ".join(parts)[:300]

    @staticmethod
    def _review_mode(marking_mode: str | None) -> str:
        # The job's execution mode and the assignment's review mode are different
        # settings.  A manual paper defaults to the balanced review posture; the
        # explicit marking mode is passed to the job itself.
        if marking_mode == "ACCURACY":
            return "ACCURACY"
        if marking_mode == "ECONOMY":
            return "ECONOMY"
        return "BALANCED"

    @staticmethod
    def _idempotency_key(principal: Principal, payload: ManualCorrectionInput) -> str:
        digest = content_hash(
            "manual-correction",
            str(principal.tenant_id),
            payload.student_ref.strip(),
            (payload.board or "").strip(),
            (payload.subject or "").strip(),
            (payload.qualification or "").strip(),
            (payload.paper_code or "").strip(),
            payload.marking_mode or "",
            sha256_hex(payload.student_bytes),
            sha256_hex(payload.scheme_bytes),
            sha256_hex(payload.question_paper_bytes) if payload.question_paper_bytes else "",
        )
        return f"manual:{digest}"

