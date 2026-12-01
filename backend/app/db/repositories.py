"""Repositories.

Every read and write for a tenant-owned entity takes the tenant identifier
explicitly.  A caller cannot obtain another workspace's row by guessing a UUID:
``get`` returns ``None`` and the service turns that into a 404.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import Select, and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..core.errors import AppError, ErrorCode
from ..core.ids import utcnow
from ..core.monitoring_models import is_monitored_model
from ..correction.guard import RESULT_SOURCE_REFUSED
from ..jobs.states import (
    EXECUTION_FINISHED_STATES,
    RUNNABLE_STATES,
    JobState,
    ensure_transition,
    progress_for,
)
from .models import (
    POOL_ID_PREFIX,
    Assignment,
    AuditEvent,
    BlueprintOverride,
    CorrectionJob,
    CriterionResult,
    Document,
    DocumentPage,
    Exam,
    ExamBlueprintVersion,
    Invitation,
    JobEvent,
    MarkingCriterion,
    MarkingEvidence,
    MarkScheme,
    MarkSchemeVersion,
    PageQuestionMapping,
    PromptVersion,
    ProviderContributor,
    ProviderCredential,
    ProviderProjectCooldown,
    ProviderQuotaReservation,
    ProviderUsage,
    QuestionResult,
    ReviewDecision,
    SchoolClass,
    Student,
    Submission,
    Tenant,
    User,
    VerificationResult,
)


class TenantRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get(self, tenant_id: uuid.UUID) -> Tenant | None:
        return self.session.get(Tenant, tenant_id)

    def get_by_slug(self, slug: str) -> Tenant | None:
        return self.session.scalar(select(Tenant).where(Tenant.slug == slug))

    def create(self, *, name: str, slug: str) -> Tenant:
        tenant = Tenant(name=name, slug=slug)
        self.session.add(tenant)
        self.session.flush()
        return tenant


class UserRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get(self, tenant_id: uuid.UUID, user_id: uuid.UUID) -> User | None:
        return self.session.scalar(
            select(User).where(User.id == user_id, User.tenant_id == tenant_id)
        )

    def get_by_subject(self, tenant_id: uuid.UUID, subject: str) -> User | None:
        return self.session.scalar(
            select(User).where(User.tenant_id == tenant_id, User.subject == subject)
        )

    def find_by_subject_any_tenant(self, subject: str) -> list[User]:
        return list(self.session.scalars(select(User).where(User.subject == subject).limit(2)))

    def get_by_email(self, tenant_id: uuid.UUID, email: str) -> User | None:
        return self.session.scalar(
            select(User).where(
                User.tenant_id == tenant_id,
                func.lower(User.email) == email.strip().lower(),
            )
        )

    def list_for_tenant(self, tenant_id: uuid.UUID) -> list[User]:
        return list(
            self.session.scalars(
                select(User)
                .where(User.tenant_id == tenant_id)
                .order_by(User.created_at.asc(), User.id.asc())
            )
        )

    def create(
        self,
        *,
        tenant_id: uuid.UUID,
        subject: str,
        role: str = "TEACHER",
        email: str | None = None,
        display_name: str | None = None,
    ) -> User:
        user = User(
            tenant_id=tenant_id,
            subject=subject,
            role=role,
            email=email,
            display_name=display_name,
        )
        self.session.add(user)
        self.session.flush()
        return user


class InvitationRepository:
    """Membership invitations, always addressed to one tenant and one email."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def get(self, tenant_id: uuid.UUID, invitation_id: uuid.UUID) -> Invitation | None:
        return self.session.scalar(
            select(Invitation).where(
                Invitation.id == invitation_id, Invitation.tenant_id == tenant_id
            )
        )

    def get_by_token_hash(self, token_hash: str) -> Invitation | None:
        return self.session.scalar(
            select(Invitation).where(Invitation.token_hash == token_hash)
        )

    def find_pending_for_email(
        self, email: str, tenant_id: uuid.UUID | None = None
    ) -> list[Invitation]:
        statement = select(Invitation).where(
            Invitation.email == email.strip().lower(),
            Invitation.status == "PENDING",
            Invitation.expires_at > utcnow(),
        )
        if tenant_id is not None:
            statement = statement.where(Invitation.tenant_id == tenant_id)
        return list(self.session.scalars(statement.order_by(Invitation.created_at.asc()).limit(2)))

    def list_for_tenant(
        self, tenant_id: uuid.UUID, *, status: str | None = None, limit: int = 100
    ) -> list[Invitation]:
        statement = select(Invitation).where(Invitation.tenant_id == tenant_id)
        if status is not None:
            statement = statement.where(Invitation.status == status)
        return list(
            self.session.scalars(
                statement.order_by(Invitation.created_at.desc()).limit(limit)
            )
        )

    def create(
        self,
        *,
        tenant_id: uuid.UUID,
        email: str,
        role: str,
        token_hash: str,
        invited_by: uuid.UUID | None,
        expires_at: Any,
        note: str | None = None,
    ) -> Invitation:
        invitation = Invitation(
            tenant_id=tenant_id,
            email=email.strip().lower(),
            role=role,
            status="PENDING",
            token_hash=token_hash,
            invited_by=invited_by,
            expires_at=expires_at,
            note=note,
        )
        self.session.add(invitation)
        self.session.flush()
        return invitation


class ExamRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get(self, tenant_id: uuid.UUID, exam_id: uuid.UUID) -> Exam | None:
        return self.session.scalar(
            select(Exam).where(Exam.id == exam_id, Exam.tenant_id == tenant_id)
        )

    def list(self, tenant_id: uuid.UUID, *, limit: int = 50, offset: int = 0) -> list[Exam]:
        return list(
            self.session.scalars(
                select(Exam)
                .where(Exam.tenant_id == tenant_id)
                .order_by(Exam.created_at.desc())
                .limit(limit)
                .offset(offset)
            )
        )

    def create(
        self,
        *,
        tenant_id: uuid.UUID,
        title: str,
        created_by: uuid.UUID | None,
        board: str | None = None,
        paper_code: str | None = None,
    ) -> Exam:
        exam = Exam(
            tenant_id=tenant_id,
            title=title,
            board=board,
            paper_code=paper_code,
            created_by=created_by,
        )
        self.session.add(exam)
        self.session.flush()
        return exam


class BlueprintRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get(self, tenant_id: uuid.UUID, blueprint_id: uuid.UUID) -> ExamBlueprintVersion | None:
        return self.session.scalar(
            select(ExamBlueprintVersion).where(
                ExamBlueprintVersion.id == blueprint_id,
                ExamBlueprintVersion.tenant_id == tenant_id,
            )
        )

    def latest(self, tenant_id: uuid.UUID, exam_id: uuid.UUID) -> ExamBlueprintVersion | None:
        return self.session.scalar(
            select(ExamBlueprintVersion)
            .where(
                ExamBlueprintVersion.tenant_id == tenant_id,
                ExamBlueprintVersion.exam_id == exam_id,
            )
            .order_by(ExamBlueprintVersion.version.desc())
            .limit(1)
        )

    def latest_approved(
        self, tenant_id: uuid.UUID, exam_id: uuid.UUID
    ) -> ExamBlueprintVersion | None:
        return self.session.scalar(
            select(ExamBlueprintVersion)
            .where(
                ExamBlueprintVersion.tenant_id == tenant_id,
                ExamBlueprintVersion.exam_id == exam_id,
                ExamBlueprintVersion.status == "APPROVED",
            )
            .order_by(ExamBlueprintVersion.version.desc())
            .limit(1)
        )

    def latest_draft(
        self, tenant_id: uuid.UUID, exam_id: uuid.UUID
    ) -> ExamBlueprintVersion | None:
        """The most recent extracted/saved draft, which approval never hides.

        ``latest_approved`` is what marking must use, so the review screen cannot
        learn about a new draft from it: an approved version is returned even when
        a newer draft exists.  This is the separate read that makes the draft
        visible, and it never changes what marking sees.
        """

        return self.session.scalar(
            select(ExamBlueprintVersion)
            .where(
                ExamBlueprintVersion.tenant_id == tenant_id,
                ExamBlueprintVersion.exam_id == exam_id,
                ExamBlueprintVersion.status == "DRAFT",
            )
            .order_by(ExamBlueprintVersion.version.desc())
            .limit(1)
        )

    def versions(
        self, tenant_id: uuid.UUID, exam_id: uuid.UUID
    ) -> list[ExamBlueprintVersion]:
        return list(
            self.session.scalars(
                select(ExamBlueprintVersion)
                .where(
                    ExamBlueprintVersion.tenant_id == tenant_id,
                    ExamBlueprintVersion.exam_id == exam_id,
                )
                .order_by(ExamBlueprintVersion.version.desc())
            )
        )

    def next_version(self, tenant_id: uuid.UUID, exam_id: uuid.UUID) -> int:
        current = self.session.scalar(
            select(func.max(ExamBlueprintVersion.version)).where(
                ExamBlueprintVersion.tenant_id == tenant_id,
                ExamBlueprintVersion.exam_id == exam_id,
            )
        )
        return int(current or 0) + 1

    def create_version(
        self,
        *,
        tenant_id: uuid.UUID,
        exam_id: uuid.UUID,
        structure: dict[str, Any],
        total_marks: int,
        content_hash: str,
        created_by: uuid.UUID | None,
        status: str = "DRAFT",
        approval_reason: str | None = None,
        source: str = "MANUAL",
        source_document_id: uuid.UUID | None = None,
        extraction_metadata: dict[str, Any] | None = None,
    ) -> ExamBlueprintVersion:
        version = self.next_version(tenant_id, exam_id)
        approved_at = None
        approved_by = None
        if status == "APPROVED":
            self._supersede_approved(tenant_id, exam_id)
            approved_at = utcnow()
            approved_by = created_by
        blueprint = ExamBlueprintVersion(
            tenant_id=tenant_id,
            exam_id=exam_id,
            version=version,
            status=status,
            structure=structure,
            total_marks=total_marks,
            content_hash=content_hash,
            source=source,
            source_document_id=source_document_id,
            extraction_metadata=extraction_metadata or {},
            created_by=created_by,
            approved_by=approved_by,
            approved_at=approved_at,
            approval_reason=approval_reason,
        )
        self.session.add(blueprint)
        self.session.flush()
        return blueprint

    def approve(
        self,
        blueprint: ExamBlueprintVersion,
        *,
        actor_id: uuid.UUID,
        reason: str,
    ) -> ExamBlueprintVersion:
        if blueprint.status == "SUPERSEDED":
            raise AppError(ErrorCode.CONFLICT, "A superseded blueprint cannot be approved again.")
        if blueprint.status == "APPROVED":
            return blueprint
        self._supersede_approved(blueprint.tenant_id, blueprint.exam_id, keep=blueprint.id)
        blueprint.status = "APPROVED"
        blueprint.approved_by = actor_id
        blueprint.approved_at = utcnow()
        blueprint.approval_reason = reason
        self.session.flush()
        return blueprint

    def _supersede_approved(
        self, tenant_id: uuid.UUID, exam_id: uuid.UUID, *, keep: uuid.UUID | None = None
    ) -> None:
        statement = (
            update(ExamBlueprintVersion)
            .where(
                ExamBlueprintVersion.tenant_id == tenant_id,
                ExamBlueprintVersion.exam_id == exam_id,
                ExamBlueprintVersion.status == "APPROVED",
            )
            .values(status="SUPERSEDED")
        )
        if keep is not None:
            statement = statement.where(ExamBlueprintVersion.id != keep)
        self.session.execute(statement)


class MarkSchemeRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get_version(self, tenant_id: uuid.UUID, version_id: uuid.UUID) -> MarkSchemeVersion | None:
        return self.session.scalar(
            select(MarkSchemeVersion).where(
                MarkSchemeVersion.id == version_id,
                MarkSchemeVersion.tenant_id == tenant_id,
            )
        )

    def get_scheme(self, tenant_id: uuid.UUID, mark_scheme_id: uuid.UUID) -> MarkScheme | None:
        return self.session.scalar(
            select(MarkScheme).where(
                MarkScheme.id == mark_scheme_id, MarkScheme.tenant_id == tenant_id
            )
        )

    def create_scheme(
        self,
        *,
        tenant_id: uuid.UUID,
        exam_id: uuid.UUID,
        title: str,
        document_id: uuid.UUID | None = None,
    ) -> MarkScheme:
        scheme = MarkScheme(
            tenant_id=tenant_id, exam_id=exam_id, title=title, document_id=document_id
        )
        self.session.add(scheme)
        self.session.flush()
        return scheme

    def create_version(
        self,
        *,
        tenant_id: uuid.UUID,
        mark_scheme_id: uuid.UUID,
        content_hash: str,
        status: str = "DRAFT",
        source: str = "UPLOAD",
    ) -> MarkSchemeVersion:
        current = self.session.scalar(
            select(func.max(MarkSchemeVersion.version)).where(
                MarkSchemeVersion.tenant_id == tenant_id,
                MarkSchemeVersion.mark_scheme_id == mark_scheme_id,
            )
        )
        version = MarkSchemeVersion(
            tenant_id=tenant_id,
            mark_scheme_id=mark_scheme_id,
            version=int(current or 0) + 1,
            status=status,
            source=source,
            content_hash=content_hash,
            approved_at=utcnow() if status == "APPROVED" else None,
        )
        self.session.add(version)
        self.session.flush()
        return version

    def approve_version(self, version: MarkSchemeVersion) -> MarkSchemeVersion:
        if version.status == "APPROVED":
            return version
        if version.status == "SUPERSEDED":
            raise AppError(ErrorCode.CONFLICT, "A superseded mark scheme cannot be approved again.")
        self.session.execute(
            update(MarkSchemeVersion)
            .where(
                MarkSchemeVersion.tenant_id == version.tenant_id,
                MarkSchemeVersion.mark_scheme_id == version.mark_scheme_id,
                MarkSchemeVersion.status == "APPROVED",
            )
            .values(status="SUPERSEDED")
        )
        version.status = "APPROVED"
        version.approved_at = utcnow()
        self.session.flush()
        return version

    def list_versions(
        self, tenant_id: uuid.UUID, mark_scheme_id: uuid.UUID
    ) -> list[MarkSchemeVersion]:
        return list(
            self.session.scalars(
                select(MarkSchemeVersion)
                .where(
                    MarkSchemeVersion.tenant_id == tenant_id,
                    MarkSchemeVersion.mark_scheme_id == mark_scheme_id,
                )
                .order_by(MarkSchemeVersion.version.desc())
            )
        )

    def list_criteria(
        self, tenant_id: uuid.UUID, scheme_version_id: uuid.UUID
    ) -> list[MarkingCriterion]:
        return list(
            self.session.scalars(
                select(MarkingCriterion)
                .where(
                    MarkingCriterion.tenant_id == tenant_id,
                    MarkingCriterion.scheme_version_id == scheme_version_id,
                )
                .order_by(MarkingCriterion.question_id, MarkingCriterion.ordinal)
            )
        )


class AssignmentRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get(self, tenant_id: uuid.UUID, assignment_id: uuid.UUID) -> Assignment | None:
        return self.session.scalar(
            select(Assignment).where(
                Assignment.id == assignment_id, Assignment.tenant_id == tenant_id
            )
        )

    def list(self, tenant_id: uuid.UUID) -> list[Assignment]:
        return list(
            self.session.scalars(
                select(Assignment)
                .where(Assignment.tenant_id == tenant_id)
                .order_by(Assignment.created_at.desc())
            )
        )

    def create(
        self,
        *,
        tenant_id: uuid.UUID,
        exam_id: uuid.UUID,
        blueprint_version_id: uuid.UUID,
        scheme_version_id: uuid.UUID,
        name: str,
        completion_threshold: float,
        review_mode: str,
        created_by: uuid.UUID | None,
        classroom_allocation_id: uuid.UUID | None = None,
        course_id: str | None = None,
        class_name: str | None = None,
        status: str = "PUBLISHED",
        published_at: datetime | None = None,
    ) -> Assignment:
        assignment = Assignment(
            tenant_id=tenant_id,
            exam_id=exam_id,
            blueprint_version_id=blueprint_version_id,
            scheme_version_id=scheme_version_id,
            name=name,
            completion_threshold=completion_threshold,
            review_mode=review_mode,
            created_by=created_by,
            classroom_allocation_id=classroom_allocation_id,
            course_id=course_id,
            class_name=class_name,
            status=status,
            published_at=published_at,
        )
        self.session.add(assignment)
        self.session.flush()
        return assignment


class SubmissionRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get(self, tenant_id: uuid.UUID, submission_id: uuid.UUID) -> Submission | None:
        return self.session.scalar(
            select(Submission).where(
                Submission.id == submission_id, Submission.tenant_id == tenant_id
            )
        )

    def list_for_assignment(
        self,
        tenant_id: uuid.UUID,
        assignment_id: uuid.UUID,
        *,
        limit: int | None = None,
    ) -> list[Submission]:
        statement = (
            select(Submission)
            .where(
                Submission.tenant_id == tenant_id,
                Submission.assignment_id == assignment_id,
            )
            .order_by(Submission.created_at.desc())
        )
        if limit is not None:
            statement = statement.limit(limit)
        return list(self.session.scalars(statement))

    def create(
        self,
        *,
        tenant_id: uuid.UUID,
        assignment_id: uuid.UUID,
        student_ref: str,
        content_hash: str,
        status: str = "REGISTERED",
    ) -> Submission:
        submission = Submission(
            tenant_id=tenant_id,
            assignment_id=assignment_id,
            student_ref=student_ref,
            content_hash=content_hash,
            status=status,
        )
        self.session.add(submission)
        self.session.flush()
        return submission


#: A recovery that has not finished is the job a repeated request returns.
#: A refused recovery is deliberately absent: the teacher must be able to ask
#: for another attempt once the failed one is closed.
_IN_PROGRESS_JOB_STATES = (
    "CREATED",
    "VALIDATING",
    "PROCESSING_DOCUMENTS",
    "BUILDING_BLUEPRINT",
    "CORRECTING",
    "VERIFYING",
    "COHORT_PENDING",
    "FINALIZING",
    "RETRY_SUSPENDED",
)


class JobRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get(
        self, tenant_id: uuid.UUID, job_id: uuid.UUID, *, for_update: bool = False
    ) -> CorrectionJob | None:
        statement: Select[tuple[CorrectionJob]] = select(CorrectionJob).where(
            CorrectionJob.id == job_id, CorrectionJob.tenant_id == tenant_id
        )
        if for_update:
            statement = statement.with_for_update()
        return self.session.scalar(statement)

    def find_by_idempotency(
        self, tenant_id: uuid.UUID, idempotency_key: str
    ) -> CorrectionJob | None:
        return self.session.scalar(
            select(CorrectionJob).where(
                CorrectionJob.tenant_id == tenant_id,
                CorrectionJob.idempotency_key == idempotency_key,
            )
        )

    def active_for_inputs(
        self,
        tenant_id: uuid.UUID,
        *,
        submission_id: uuid.UUID,
        scheme_version_id: uuid.UUID,
        blueprint_version_id: uuid.UUID,
        submission_hash: str,
    ) -> CorrectionJob | None:
        """A run of these exact inputs that is still in flight.

        A second request that differs only in its idempotency key would otherwise
        start a parallel run for the same script, spending the same provider
        requests twice.  Only in-flight states count: a failed or reviewed run is
        finished history, and retrying it is a deliberate act.
        """

        return self.session.scalar(
            select(CorrectionJob)
            .where(
                CorrectionJob.tenant_id == tenant_id,
                CorrectionJob.submission_id == submission_id,
                CorrectionJob.scheme_version_id == scheme_version_id,
                CorrectionJob.blueprint_version_id == blueprint_version_id,
                CorrectionJob.state.not_in(
                    ("COMPLETED", "CANCELLED", "FAILED", "REVIEW_REQUIRED")
                ),
                or_(
                    CorrectionJob.input_content_hash.is_(None),
                    CorrectionJob.input_content_hash == submission_hash,
                ),
            )
            .order_by(CorrectionJob.created_at.desc())
            .limit(1)
        )

    def recoveries_of(
        self, tenant_id: uuid.UUID, source_id: uuid.UUID
    ) -> list[CorrectionJob]:
        """Every job created to re-mark one refused run, oldest first."""

        return list(
            self.session.scalars(
                select(CorrectionJob)
                .where(
                    CorrectionJob.tenant_id == tenant_id,
                    CorrectionJob.recovery_of_job_id == source_id,
                )
                .order_by(CorrectionJob.created_at)
            )
        )

    def active_recovery_of(
        self, tenant_id: uuid.UUID, source_id: uuid.UUID
    ) -> CorrectionJob | None:
        """The recovery still in progress, so a repeat request cannot fan out."""

        return self.session.scalar(
            select(CorrectionJob)
            .where(
                CorrectionJob.tenant_id == tenant_id,
                CorrectionJob.recovery_of_job_id == source_id,
                CorrectionJob.state.in_(_IN_PROGRESS_JOB_STATES),
            )
            .order_by(CorrectionJob.created_at.desc())
            .limit(1)
        )

    def list(
        self,
        tenant_id: uuid.UUID,
        *,
        state: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[CorrectionJob]:
        statement = select(CorrectionJob).where(CorrectionJob.tenant_id == tenant_id)
        if state:
            statement = statement.where(CorrectionJob.state == state)
        return list(
            self.session.scalars(
                statement.order_by(CorrectionJob.created_at.desc()).limit(limit).offset(offset)
            )
        )

    def list_for_submission(
        self, tenant_id: uuid.UUID, submission_id: uuid.UUID, *, limit: int = 50
    ) -> list[CorrectionJob]:
        return list(
            self.session.scalars(
                select(CorrectionJob)
                .where(
                    CorrectionJob.tenant_id == tenant_id,
                    CorrectionJob.submission_id == submission_id,
                )
                .order_by(CorrectionJob.created_at.desc())
                .limit(limit)
            )
        )

    def create(
        self,
        *,
        tenant_id: uuid.UUID,
        assignment_id: uuid.UUID,
        submission_id: uuid.UUID,
        blueprint_version_id: uuid.UUID,
        scheme_version_id: uuid.UUID,
        idempotency_key: str,
        request_hash: str,
        max_attempts: int,
        recovery_of_job_id: uuid.UUID | None = None,
        requested_engine_name: str | None = None,
        requested_engine_version: str | None = None,
        marking_mode: str | None = None,
    ) -> CorrectionJob:
        job = CorrectionJob(
            tenant_id=tenant_id,
            assignment_id=assignment_id,
            submission_id=submission_id,
            blueprint_version_id=blueprint_version_id,
            scheme_version_id=scheme_version_id,
            state=JobState.CREATED,
            progress=progress_for(JobState.CREATED),
            attempts=0,
            max_attempts=max_attempts,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            recovery_of_job_id=recovery_of_job_id,
            requested_engine_name=requested_engine_name,
            requested_engine_version=requested_engine_version,
            marking_mode=marking_mode,
        )
        self.session.add(job)
        self.session.flush()
        return job

    def events(self, tenant_id: uuid.UUID, job_id: uuid.UUID) -> list[JobEvent]:
        return list(
            self.session.scalars(
                select(JobEvent)
                .where(JobEvent.tenant_id == tenant_id, JobEvent.job_id == job_id)
                .order_by(JobEvent.event_seq)
            )
        )

    def latest_provider_usage(
        self, tenant_id: uuid.UUID, job_id: uuid.UUID
    ) -> ProviderUsage | None:
        return self.session.scalar(
            select(ProviderUsage)
            .where(ProviderUsage.tenant_id == tenant_id, ProviderUsage.job_id == job_id)
            .order_by(ProviderUsage.created_at.desc())
            .limit(1)
        )

    def model_attempts(
        self, tenant_id: uuid.UUID, job_id: uuid.UUID, *, limit: int = 50
    ) -> list[ProviderUsage]:
        """Every marking attempt recorded for one job, oldest first.

        The ledger is append-only, so it is the only source that still knows which
        models a job tried -- including a fallback attempt from an execution that
        has already ended, and a failed attempt whose reply was never used.
        ``double_check`` is included because it is a second marking call; the
        other purposes (extraction, transcription, review) are not marking.
        """

        return list(
            self.session.scalars(
                select(ProviderUsage)
                .where(
                    ProviderUsage.tenant_id == tenant_id,
                    ProviderUsage.job_id == job_id,
                    ProviderUsage.purpose.in_(("marking", "double_check")),
                )
                .order_by(ProviderUsage.created_at.asc(), ProviderUsage.id.asc())
                .limit(limit)
            ).all()
        )

    def job_request_summary(
        self, tenant_id: uuid.UUID, job_id: uuid.UUID
    ) -> dict[str, Any]:
        """Outbound provider requests this job actually made, by purpose/model.

        The ledger is the only truthful source: a verification task that reused a
        stored reading bought nothing and must not appear as a request.  Marking
        and verification are totalled separately so a finished paper can be
        audited without reading the server log.
        """

        marking_purposes = ("marking",)
        verification_purposes = (
            "transcription",
            "double_check",
            "criterion_adjudication",
            "review",
        )
        rows = self.session.execute(
            select(
                ProviderUsage.purpose,
                ProviderUsage.model,
                func.count(ProviderUsage.id),
                func.count(ProviderUsage.id).filter(ProviderUsage.success.is_(True)),
                func.count(ProviderUsage.id).filter(ProviderUsage.success.is_(False)),
                func.coalesce(func.sum(ProviderUsage.input_tokens), 0),
                func.coalesce(func.sum(ProviderUsage.output_tokens), 0),
                func.coalesce(func.sum(ProviderUsage.latency_ms), 0),
                func.max(ProviderUsage.created_at),
            )
            .where(
                ProviderUsage.tenant_id == tenant_id,
                ProviderUsage.job_id == job_id,
            )
            .group_by(ProviderUsage.purpose, ProviderUsage.model)
            .order_by(ProviderUsage.purpose.asc(), ProviderUsage.model.asc())
        ).all()
        by_purpose: dict[str, dict[str, Any]] = {}
        by_model: dict[str, dict[str, Any]] = {}
        totals = {
            "requests": 0,
            "successes": 0,
            "failures": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "latency_ms": 0,
        }

        def _add(bucket: dict[str, Any], requests: int, successes: int, failures: int,
                 tokens_in: int, tokens_out: int, latency: int, last: Any) -> None:
            bucket["requests"] += requests
            bucket["successes"] += successes
            bucket["failures"] += failures
            bucket["input_tokens"] += int(tokens_in or 0)
            bucket["output_tokens"] += int(tokens_out or 0)
            bucket["latency_ms"] += int(latency or 0)
            if last is not None and (
                bucket.get("last_request_at") is None
                or last > bucket["last_request_at"]
            ):
                bucket["last_request_at"] = last

        for purpose, model, requests, successes, failures, tok_in, tok_out, latency, last in rows:
            purpose_key = str(purpose or "unknown")
            purpose_bucket = by_purpose.setdefault(
                purpose_key,
                {
                    "purpose": purpose_key,
                    "requests": 0,
                    "successes": 0,
                    "failures": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "latency_ms": 0,
                    "last_request_at": None,
                    "models": [],
                },
            )
            _add(purpose_bucket, requests, successes, failures, tok_in, tok_out, latency, last)
            model_key = str(model or "unknown")
            if model_key not in purpose_bucket["models"]:
                purpose_bucket["models"].append(model_key)
            model_bucket = by_model.setdefault(
                model_key,
                {
                    "model": model_key,
                    "requests": 0,
                    "successes": 0,
                    "failures": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "latency_ms": 0,
                    "last_request_at": None,
                },
            )
            _add(model_bucket, requests, successes, failures, tok_in, tok_out, latency, last)
            totals["requests"] += int(requests or 0)
            totals["successes"] += int(successes or 0)
            totals["failures"] += int(failures or 0)
            totals["input_tokens"] += int(tok_in or 0)
            totals["output_tokens"] += int(tok_out or 0)
            totals["latency_ms"] += int(latency or 0)

        pools = [
            {
                # Masked: enough to reconcile against the fleet, never the key.
                "credential_ref": str(credential_id)[:8] if credential_id else None,
                "requests": int(requests or 0),
                "failures": int(failures or 0),
            }
            for credential_id, requests, failures in self.session.execute(
                select(
                    ProviderUsage.credential_id,
                    func.count(ProviderUsage.id),
                    func.count(ProviderUsage.id).filter(ProviderUsage.success.is_(False)),
                )
                .where(
                    ProviderUsage.tenant_id == tenant_id,
                    ProviderUsage.job_id == job_id,
                )
                .group_by(ProviderUsage.credential_id)
            ).all()
        ]
        marking = sum(
            bucket["requests"]
            for purpose, bucket in by_purpose.items()
            if purpose in marking_purposes
        )
        verification = sum(
            bucket["requests"]
            for purpose, bucket in by_purpose.items()
            if purpose in verification_purposes
        )
        return {
            "totals": totals,
            "marking_requests": marking,
            "verification_requests": verification,
            "other_requests": totals["requests"] - marking - verification,
            "by_purpose": sorted(by_purpose.values(), key=lambda item: item["purpose"]),
            "by_model": sorted(by_model.values(), key=lambda item: item["model"]),
            "pools": pools,
        }

    def review_decisions(
        self, tenant_id: uuid.UUID, job_id: uuid.UUID, *, limit: int = 50
    ) -> list[ReviewDecision]:
        return list(
            self.session.scalars(
                select(ReviewDecision)
                .where(
                    ReviewDecision.tenant_id == tenant_id,
                    ReviewDecision.job_id == job_id,
                )
                .order_by(ReviewDecision.created_at.desc())
                .limit(limit)
            )
        )

    def next_event_seq(self, job_id: uuid.UUID) -> int:
        current = self.session.scalar(
            select(func.coalesce(func.max(JobEvent.event_seq), 0)).where(JobEvent.job_id == job_id)
        )
        return int(current or 0) + 1

    def add_event(
        self,
        job: CorrectionJob,
        *,
        from_state: str | None,
        to_state: str,
        detail: dict[str, Any],
        actor: str,
    ) -> JobEvent:
        event = JobEvent(
            tenant_id=job.tenant_id,
            job_id=job.id,
            event_seq=self.next_event_seq(job.id),
            from_state=from_state,
            to_state=to_state,
            detail=detail,
            actor=actor,
        )
        self.session.add(event)
        self.session.flush()
        return event

    def transition(
        self,
        job: CorrectionJob,
        target: JobState,
        *,
        detail: dict[str, Any] | None = None,
        actor: str = "system",
    ) -> CorrectionJob:
        current = JobState(job.state)
        ensure_transition(current, target)
        job.state = target
        job.progress = progress_for(target)
        job.record_version += 1
        if target in EXECUTION_FINISHED_STATES:
            job.finished_at = utcnow()
        else:
            # Re-entering a running state (retry, approval, recovery) means
            # the job is executing again; keeping the old timestamp would
            # date a live run to the attempt that ended before it.
            job.finished_at = None
        self.add_event(
            job,
            from_state=current.value,
            to_state=target.value,
            detail=detail or {},
            actor=actor,
        )
        self.session.flush()
        return job

    def claim_next(self, *, worker_id: str, lease_seconds: int) -> CorrectionJob | None:
        """Claim one runnable job with ``FOR UPDATE SKIP LOCKED``.

        The lease is the crash-recovery mechanism: a worker that dies stops
        heartbeating, the lease expires, and another worker may reclaim the job.
        ``attempts`` counts claims, so a job that repeatedly kills workers
        eventually becomes ``FAILED`` rather than looping forever.
        """
        now = utcnow()
        runnable = [state.value for state in RUNNABLE_STATES]
        statement = (
            select(CorrectionJob)
            .where(
                CorrectionJob.state.in_(runnable),
                or_(
                    CorrectionJob.lease_expires_at.is_(None),
                    CorrectionJob.lease_expires_at < now,
                ),
            )
            .order_by(CorrectionJob.created_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        job = self.session.scalar(statement)
        if job is None:
            self.session.rollback()
            return None

        if job.cancel_requested:
            self.transition(
                job,
                JobState.CANCELLED,
                detail={"reason": "cancelled before execution"},
                actor="system",
            )
            self.session.commit()
            return None

        if job.attempts >= job.max_attempts:
            job.error_code = "MAX_ATTEMPTS_EXHAUSTED"
            job.error_message = "The job exhausted its attempt budget before being claimed."
            job.retryable = False
            # A failed job is finished for execution, so it must not keep a
            # lease.  Leaving one behind made the row look reapable and turned
            # it into the poison that stopped the worker's claim loop.
            job.lease_owner = None
            job.lease_expires_at = None
            self.transition(
                job,
                JobState.FAILED,
                detail={"reason": "max attempts exhausted"},
                actor="system",
            )
            self.session.commit()
            return None

        job.attempts += 1
        job.lease_owner = worker_id
        job.lease_expires_at = now + timedelta(seconds=lease_seconds)
        if job.started_at is None:
            job.started_at = now
        if JobState(job.state) is JobState.CREATED:
            self.transition(
                job,
                JobState.VALIDATING,
                detail={"worker": worker_id, "attempt": job.attempts},
                actor=f"worker:{worker_id}",
            )
        else:
            job.record_version += 1
            self.add_event(
                job,
                from_state=job.state,
                to_state=job.state,
                detail={"event": "lease_acquired", "worker": worker_id},
                actor=f"worker:{worker_id}",
            )
        self.session.commit()
        return job

    def heartbeat(self, job_id: uuid.UUID, worker_id: str, lease_seconds: int) -> bool:
        result = self.session.execute(
            update(CorrectionJob)
            .where(
                CorrectionJob.id == job_id,
                CorrectionJob.lease_owner == worker_id,
            )
            .values(lease_expires_at=utcnow() + timedelta(seconds=lease_seconds))
        )
        self.session.commit()
        return bool(result.rowcount)

    def release(self, job: CorrectionJob, *, worker_id: str) -> None:
        if job.lease_owner == worker_id:
            job.lease_owner = None
            job.lease_expires_at = None
            self.session.flush()

    def reap_expired(self, *, max_attempts: int) -> int:
        """Fail or release jobs whose worker disappeared.

        Called on worker start and periodically.  A job with attempts left is
        released so it can be claimed again; a job with no attempts left is
        failed with a terminal error instead of being silently retried.

        Only a job that has not finished executing may be reaped.  A job that
        is already ``FAILED`` (or otherwise finished) still carries whatever
        lease it held when it stopped; re-transitioning it ``FAILED -> FAILED``
        raises ``IllegalTransition``, and because this runs inside the worker's
        claim loop that exception ended the only marking thread while the
        heartbeat thread kept reporting the worker healthy.  Every job accepted
        afterwards stayed ``CREATED`` forever.
        """
        now = utcnow()
        # Finished rows are selected too, so their leftover lease is cleared and
        # they never come back into this sweep. The loop below never transitions
        # them: doing that was the FAILED -> FAILED that killed the marking loop.
        jobs = list(
            self.session.scalars(
                select(CorrectionJob)
                .where(
                    CorrectionJob.lease_owner.is_not(None),
                    CorrectionJob.lease_expires_at.is_not(None),
                    CorrectionJob.lease_expires_at < now,
                )
                .with_for_update(skip_locked=True)
            )
        )
        count = 0
        for job in jobs:
            if JobState(job.state) in EXECUTION_FINISHED_STATES:
                # Guard against a row that finished between the read and the
                # lock.  Clearing the leftover lease also removes the row from
                # every later sweep, so one finished job cannot poison this
                # loop again.
                job.lease_owner = None
                job.lease_expires_at = None
                count += 1
                continue
            if job.attempts >= min(job.max_attempts, max_attempts):
                job.error_code = "LEASE_EXPIRED"
                job.error_message = "The worker lease expired and the attempt budget is exhausted."
                job.retryable = False
                self.transition(
                    job,
                    JobState.FAILED,
                    detail={"reason": "lease_expired", "attempts": job.attempts},
                    actor="system",
                )
            else:
                job.lease_owner = None
                job.lease_expires_at = None
                job.record_version += 1
                self.add_event(
                    job,
                    from_state=job.state,
                    to_state=job.state,
                    detail={"event": "lease_expired", "attempts": job.attempts},
                    actor="system",
                )
            count += 1
        if count:
            self.session.commit()
        return count

    def set_error(
        self,
        job: CorrectionJob,
        *,
        code: str,
        message: str,
        retryable: bool,
    ) -> None:
        job.error_code = code
        job.error_message = message[:2000]
        job.retryable = retryable
        self.session.flush()


class ResultRepository:
    """Question results, their evidence and the decisions made about them."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def get(
        self, tenant_id: uuid.UUID, question_result_id: uuid.UUID
    ) -> QuestionResult | None:
        return self.session.scalar(
            select(QuestionResult).where(
                QuestionResult.id == question_result_id,
                QuestionResult.tenant_id == tenant_id,
            )
        )

    def get_question(
        self, job_id: uuid.UUID, question_id: str
    ) -> QuestionResult | None:
        return self.session.scalar(
            select(QuestionResult).where(
                QuestionResult.job_id == job_id,
                QuestionResult.question_id == question_id,
            )
        )

    def list_for_job(
        self, tenant_id: uuid.UUID, job_id: uuid.UUID
    ) -> list[QuestionResult]:
        return list(
            self.session.scalars(
                select(QuestionResult)
                .where(
                    QuestionResult.tenant_id == tenant_id,
                    QuestionResult.job_id == job_id,
                )
                .order_by(QuestionResult.question_id.asc())
            )
        )

    def list_for_jobs(
        self, tenant_id: uuid.UUID, job_ids: list[uuid.UUID]
    ) -> list[QuestionResult]:
        if not job_ids:
            return []
        return list(
            self.session.scalars(
                select(QuestionResult)
                .where(
                    QuestionResult.tenant_id == tenant_id,
                    QuestionResult.job_id.in_(job_ids),
                )
                .order_by(QuestionResult.question_id.asc())
            )
        )

    def prior_job_totals(
        self,
        tenant_id: uuid.UUID,
        submission_id: uuid.UUID,
        *,
        exclude_job_id: uuid.UUID,
    ) -> tuple[uuid.UUID, int, int, bool, bool] | None:
        """The stored result this run would replace, locked for the decision.

        Returns ``(job_id, earned, available, approved, teacher_override)`` for
        the most recent other job on the submission, or ``None`` when there is
        nothing to protect.  Both rows are read with ``FOR UPDATE`` so two
        workers cannot each decide against a stale snapshot and then both write.

        A refused run is skipped: it was never the submission's result, so it
        must not become the baseline a later run is judged against.

        Approvals and overrides are read through their own tables: an approval
        is a person's decision, and an override is a person's mark, so neither
        can be inferred from the engine's state.
        """

        from .models import CorrectionJob, JobApproval, QuestionResult

        prior = self.session.scalar(
            select(CorrectionJob)
            .where(
                CorrectionJob.tenant_id == tenant_id,
                CorrectionJob.submission_id == submission_id,
                CorrectionJob.id != exclude_job_id,
                or_(
                    CorrectionJob.result_source.is_(None),
                    CorrectionJob.result_source != RESULT_SOURCE_REFUSED,
                ),
            )
            .order_by(CorrectionJob.created_at.desc())
            .limit(1)
            .with_for_update()
        )
        if prior is None:
            return None
        rows = list(
            self.session.scalars(
                select(QuestionResult)
                .where(
                    QuestionResult.tenant_id == tenant_id,
                    QuestionResult.job_id == prior.id,
                )
                .with_for_update()
            )
        )
        if not rows:
            return None
        approval = self.session.scalar(
            select(JobApproval).where(JobApproval.job_id == prior.id)
        )
        override = any(
            concern.get("code") == "TEACHER_OVERRIDE"
            for row in rows
            for concern in (row.scheme_concerns or [])
            if isinstance(concern, dict)
        )
        return (
            prior.id,
            sum(row.awarded_marks for row in rows),
            sum(row.max_marks for row in rows),
            approval is not None,
            override,
        )

    def criteria(
        self, question_result_ids: list[uuid.UUID]
    ) -> list[CriterionResult]:
        if not question_result_ids:
            return []
        return list(
            self.session.scalars(
                select(CriterionResult)
                .where(CriterionResult.question_result_id.in_(question_result_ids))
                .order_by(CriterionResult.code.asc())
            )
        )

    def evidence(self, question_result_ids: list[uuid.UUID]) -> list[MarkingEvidence]:
        if not question_result_ids:
            return []
        return list(
            self.session.scalars(
                select(MarkingEvidence).where(
                    MarkingEvidence.question_result_id.in_(question_result_ids)
                )
            )
        )

    def double_check_disagreements(
        self,
        tenant_id: uuid.UUID,
        question_ids: list[str],
        *,
        exclude_job_id: uuid.UUID,
    ) -> dict[str, int]:
        """How often each question disagreed with a second examiner before now.

        Only recorded disagreements count: agreement is not evidence of risk, and
        an unverifiable second opinion says nothing about the question.  The
        result lets a review mode spend its requests where this question has
        gone wrong before.
        """

        if not question_ids:
            return {}
        rows = self.session.execute(
            select(VerificationResult.question_id, func.count())
            .where(
                VerificationResult.tenant_id == tenant_id,
                VerificationResult.job_id != exclude_job_id,
                VerificationResult.kind == "DOUBLE_CHECK",
                VerificationResult.status == "DISAGREES",
                VerificationResult.question_id.in_(question_ids),
            )
            .group_by(VerificationResult.question_id)
        )
        return {str(question_id): int(count) for question_id, count in rows}

    def verifications(self, job_id: uuid.UUID) -> list[VerificationResult]:
        return list(
            self.session.scalars(
                select(VerificationResult)
                .where(VerificationResult.job_id == job_id)
                .order_by(VerificationResult.question_id.asc(), VerificationResult.kind.asc())
            )
        )

    def reviews(self, job_id: uuid.UUID) -> list[ReviewDecision]:
        return list(
            self.session.scalars(
                select(ReviewDecision)
                .where(ReviewDecision.job_id == job_id)
                .order_by(ReviewDecision.created_at.asc())
            )
        )


class DocumentRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get(self, tenant_id: uuid.UUID, document_id: uuid.UUID) -> Document | None:
        return self.session.scalar(
            select(Document).where(Document.id == document_id, Document.tenant_id == tenant_id)
        )

    def pages(self, tenant_id: uuid.UUID, document_id: uuid.UUID) -> list[DocumentPage]:
        return list(
            self.session.scalars(
                select(DocumentPage)
                .where(
                    DocumentPage.tenant_id == tenant_id,
                    DocumentPage.document_id == document_id,
                )
                .order_by(DocumentPage.page_index)
            )
        )

    def list_for_submission(self, tenant_id: uuid.UUID, submission_id: uuid.UUID) -> list[Document]:
        return list(
            self.session.scalars(
                select(Document)
                .where(
                    Document.tenant_id == tenant_id,
                    Document.submission_id == submission_id,
                )
                .order_by(Document.created_at)
            )
        )


class PageMappingRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def list_for_document(
        self, tenant_id: uuid.UUID, document_id: uuid.UUID
    ) -> list[PageQuestionMapping]:
        return list(
            self.session.scalars(
                select(PageQuestionMapping)
                .where(
                    PageQuestionMapping.tenant_id == tenant_id,
                    PageQuestionMapping.document_id == document_id,
                )
                .order_by(PageQuestionMapping.question_id)
            )
        )

    def replace_for_document(
        self,
        *,
        tenant_id: uuid.UUID,
        document_id: uuid.UUID,
        blueprint_version_id: uuid.UUID,
        mappings: list[dict[str, Any]],
    ) -> list[PageQuestionMapping]:
        self.session.execute(
            select(PageQuestionMapping)
            .where(
                PageQuestionMapping.tenant_id == tenant_id,
                PageQuestionMapping.document_id == document_id,
                PageQuestionMapping.blueprint_version_id == blueprint_version_id,
            )
            .with_for_update()
        )
        from sqlalchemy import delete

        self.session.execute(
            delete(PageQuestionMapping).where(
                PageQuestionMapping.tenant_id == tenant_id,
                PageQuestionMapping.document_id == document_id,
                PageQuestionMapping.blueprint_version_id == blueprint_version_id,
            )
        )
        rows: list[PageQuestionMapping] = []
        for item in mappings:
            row = PageQuestionMapping(
                tenant_id=tenant_id,
                document_id=document_id,
                page_id=item["page_id"],
                blueprint_version_id=blueprint_version_id,
                question_id=item["question_id"],
                confidence=item.get("confidence", 0.0),
                method=item.get("method", "TEXT_MATCH"),
                source_ref=item.get("source_ref", {}),
            )
            self.session.add(row)
            rows.append(row)
        self.session.flush()
        return rows


class BlueprintOverrideRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def create(
        self,
        *,
        tenant_id: uuid.UUID,
        exam_id: uuid.UUID,
        base_version_id: uuid.UUID,
        result_version_id: uuid.UUID,
        author_id: uuid.UUID,
        rationale: str,
        patch: list[dict[str, Any]],
    ) -> BlueprintOverride:
        row = BlueprintOverride(
            tenant_id=tenant_id,
            exam_id=exam_id,
            base_version_id=base_version_id,
            result_version_id=result_version_id,
            author_id=author_id,
            rationale=rationale,
            patch=patch,
        )
        self.session.add(row)
        self.session.flush()
        return row

    def list_for_exam(self, tenant_id: uuid.UUID, exam_id: uuid.UUID) -> list[BlueprintOverride]:
        return list(
            self.session.scalars(
                select(BlueprintOverride)
                .where(
                    BlueprintOverride.tenant_id == tenant_id,
                    BlueprintOverride.exam_id == exam_id,
                )
                .order_by(BlueprintOverride.created_at.desc())
            )
        )


class PromptVersionRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def _existing(self, prompt_id: str, version: int) -> PromptVersion | None:
        return self.session.scalar(
            select(PromptVersion).where(
                PromptVersion.prompt_id == prompt_id, PromptVersion.version == version
            )
        )

    def _mismatch(self, prompt_id: str, version: int) -> AppError:
        return AppError(
            ErrorCode.CONFLICT,
            "A prompt asset changed without incrementing its version.",
            details={"prompt_id": prompt_id, "version": version},
        )

    def get_or_create(
        self,
        *,
        prompt_id: str,
        version: int,
        content_hash: str,
        path: str,
        model_role: str,
    ) -> PromptVersion:
        existing = self._existing(prompt_id, version)
        if existing is not None:
            if existing.content_hash != content_hash:
                raise self._mismatch(prompt_id, version)
            return existing
        row = PromptVersion(
            prompt_id=prompt_id,
            version=version,
            content_hash=content_hash,
            path=path,
            model_role=model_role,
        )
        # Batches of one document run concurrently, so two threads can reach a
        # brand-new prompt version at the same moment. The savepoint lets the
        # loser of the unique constraint re-read the winner's row instead of
        # discarding the surrounding transaction and failing the batch.
        try:
            with self.session.begin_nested():
                self.session.add(row)
                self.session.flush()
        except IntegrityError:
            existing = self._existing(prompt_id, version)
            if existing is None or existing.content_hash != content_hash:
                raise self._mismatch(prompt_id, version) from None
            return existing
        return row


class CredentialRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def list_for_tenant(self, tenant_id: uuid.UUID) -> list[ProviderCredential]:
        return list(
            self.session.scalars(
                select(ProviderCredential)
                .where(
                    or_(
                        ProviderCredential.tenant_id == tenant_id,
                        ProviderCredential.tenant_id.is_(None),
                    )
                )
                .order_by(ProviderCredential.account_label)
            )
        )

    def get(self, credential_id: uuid.UUID) -> ProviderCredential | None:
        return self.session.get(ProviderCredential, credential_id)

    def create(
        self,
        *,
        tenant_id: uuid.UUID | None,
        project_id: str,
        account_label: str,
        key_fingerprint: str,
        encrypted_secret: str,
        model_access: list[str],
        auth_type: str = "api_key",
        tier: str = "UNKNOWN",
        health: str = "UNKNOWN",
        contributor_id: uuid.UUID | None = None,
        project_identity: str = "PROJECT_IDENTITY_UNVERIFIED",
        project_identity_reason: str | None = None,
        project_identity_declared_at: datetime | None = None,
        project_identity_declared_by: str | None = None,
        credential_id: uuid.UUID | None = None,
    ) -> ProviderCredential:
        # The pool id is derived from the row's own primary key, so it is
        # generated here (client-side) rather than after the insert: the column
        # is NOT NULL and unique, and a pool must exist from the first write.
        identifier = credential_id or uuid.uuid4()
        credential = ProviderCredential(
            id=identifier,
            pool_id=f"{POOL_ID_PREFIX}{identifier}",
            tenant_id=tenant_id,
            contributor_id=contributor_id,
            project_id=project_id,
            account_label=account_label,
            key_fingerprint=key_fingerprint,
            encrypted_secret=encrypted_secret,
            model_access=model_access,
            auth_type=auth_type,
            tier=tier,
            health=health,
            project_identity=project_identity,
            project_identity_reason=project_identity_reason,
            project_identity_declared_at=project_identity_declared_at,
            project_identity_declared_by=project_identity_declared_by,
        )
        self.session.add(credential)
        self.session.flush()
        return credential

    def count_unknown_project_identity(self, model: str) -> int:
        """Eligible keys whose Google Cloud project nobody has established.

        These keys are usable as their own Aetrix pools; the count exists so a
        dashboard and a refusal message can say that their *Google-level*
        allowance is unknown, and that several of them may share one project.
        It is not a count of blocked keys.
        """

        rows = self.session.scalars(
            select(ProviderCredential).where(
                ProviderCredential.project_identity
                == "PROJECT_IDENTITY_UNVERIFIED",
                ProviderCredential.revoked_at.is_(None),
                ProviderCredential.health.not_in(["INVALID", "DISABLED"]),
            )
        ).all()
        return sum(
            1
            for row in rows
            if not row.model_access or model in row.model_access
        )

    def get_by_fingerprint(self, key_fingerprint: str) -> ProviderCredential | None:
        return self.session.scalar(
            select(ProviderCredential).where(
                ProviderCredential.key_fingerprint == key_fingerprint
            )
        )

    def fleet(
        self,
        *,
        project_id: str | None = None,
        health: str | None = None,
        search: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ProviderCredential], int]:
        """Every key on the platform, not only the caller's tenant.

        Fleet administration is a platform capability: keys are provisioned by
        the operator and leased across workspaces, so filtering by tenant here
        would hide most of the fleet.
        """

        conditions = []
        if project_id:
            conditions.append(ProviderCredential.project_id == project_id)
        if health:
            conditions.append(ProviderCredential.health == health)
        if search:
            pattern = f"%{search.lower()}%"
            conditions.append(
                or_(
                    func.lower(ProviderCredential.account_label).like(pattern),
                    func.lower(ProviderCredential.project_id).like(pattern),
                    func.lower(ProviderCredential.key_fingerprint).like(pattern),
                )
            )

        total = int(
            self.session.scalar(
                select(func.count(ProviderCredential.id)).where(*conditions)
            )
            or 0
        )
        rows = list(
            self.session.scalars(
                select(ProviderCredential)
                .where(*conditions)
                .order_by(
                    ProviderCredential.project_id,
                    ProviderCredential.account_label,
                    ProviderCredential.id,
                )
                .limit(limit)
                .offset(offset)
            )
        )
        return rows, total

    def all_credentials(self) -> list[ProviderCredential]:
        return list(
            self.session.scalars(
                select(ProviderCredential).order_by(ProviderCredential.project_id)
            )
        )

    def project_ids(self) -> list[str]:
        return list(
            self.session.scalars(
                select(ProviderCredential.project_id).distinct().order_by(
                    ProviderCredential.project_id
                )
            )
        )

    def delete(self, credential: ProviderCredential) -> None:
        self.session.delete(credential)
        self.session.flush()

    def for_contributor(self, contributor_id: uuid.UUID) -> list[ProviderCredential]:
        return list(
            self.session.scalars(
                select(ProviderCredential)
                .where(ProviderCredential.contributor_id == contributor_id)
                .order_by(ProviderCredential.project_id, ProviderCredential.account_label)
            )
        )

    def claim_candidates(
        self, tenant_id: uuid.UUID, model: str, excluded: set[uuid.UUID]
    ) -> list[ProviderCredential]:
        """Credentials a request may be leased on.

        Eligibility is decided by the contributor's status as well as the key's
        own health: a suspended or withdrawn contributor must stop receiving
        traffic even if an earlier health update left the row looking healthy.
        Platform-owned keys (``contributor_id IS NULL``) are always eligible.
        """

        # PostgreSQL refuses ``FOR UPDATE`` on the nullable side of an outer
        # join.  An EXISTS predicate enforces the same contributor rule without
        # making the locked credential row part of an outer join.
        active_contributor = (
            select(ProviderContributor.id)
            .where(
                ProviderContributor.id == ProviderCredential.contributor_id,
                ProviderContributor.status == "ACTIVE",
            )
            .exists()
        )
        statement = (
            select(ProviderCredential)
            .where(
                or_(
                    ProviderCredential.tenant_id == tenant_id,
                    ProviderCredential.tenant_id.is_(None),
                ),
                ProviderCredential.health.not_in(["INVALID", "DISABLED"]),
                ProviderCredential.revoked_at.is_(None),
                # Project identity is deliberately not filtered here.  A key is
                # its own Aetrix pool whether or not anyone has established the
                # Google project behind it; what an unknown project forbids is a
                # *claim* about Google capacity, not the credential's use.
                or_(
                    ProviderCredential.contributor_id.is_(None),
                    active_contributor,
                ),
                or_(
                    ProviderCredential.cooldown_until.is_(None),
                    ProviderCredential.cooldown_until <= utcnow(),
                ),
            )
            # ``created_at`` keeps the claim order deterministic without changing
            # which key is preferred: with no successful call yet, the oldest key
            # is still the one chosen, exactly as the previous heap-order scan
            # happened to do.  Two concurrent claims therefore visit rows in the
            # same order and cannot deadlock.
            .order_by(
                ProviderCredential.last_success_at.desc().nullslast(),
                ProviderCredential.created_at.asc(),
                ProviderCredential.id,
            )
            # A blocking lock, not ``SKIP LOCKED``: this query is not choosing
            # between many workers, it is reserving the key for *this* request.
            # Another request's brief bookkeeping (a success/failure update) holds
            # the row for microseconds; skipping it would report a key that exists
            # as "no credential available", which is precisely what parallel
            # correction exposed.  The provider call itself happens after this
            # transaction commits, so the wait is never a network wait.
            .with_for_update()
        )
        rows = list(self.session.scalars(statement))
        result: list[ProviderCredential] = []
        for row in rows:
            if row.id in excluded:
                continue
            access = row.model_access or []
            if access and model not in access:
                continue
            result.append(row)
        return result


class ContributorRepository:
    """Contributors are platform-level, so these reads never filter by tenant."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def get(self, contributor_id: uuid.UUID) -> ProviderContributor | None:
        return self.session.get(ProviderContributor, contributor_id)

    def get_for_user(self, user_id: uuid.UUID) -> ProviderContributor | None:
        return self.session.scalar(
            select(ProviderContributor).where(ProviderContributor.user_id == user_id)
        )

    def list(self, status: str | None = None) -> list[ProviderContributor]:
        statement = select(ProviderContributor).order_by(ProviderContributor.display_name)
        if status:
            statement = statement.where(ProviderContributor.status == status)
        return list(self.session.scalars(statement))

    def create(
        self,
        *,
        display_name: str,
        consent_version: str,
        contact_email: str | None = None,
        user_id: uuid.UUID | None = None,
        consent_reference: str | None = None,
        consent_at: Any | None = None,
    ) -> ProviderContributor:
        contributor = ProviderContributor(
            user_id=user_id,
            display_name=display_name,
            contact_email=contact_email,
            consent_version=consent_version,
            consent_at=consent_at or utcnow(),
            consent_reference=consent_reference,
            status="ACTIVE",
        )
        self.session.add(contributor)
        self.session.flush()
        return contributor


class QuotaReservationRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    #: Two counters, for two different questions.  ``count_since_credential`` is
    #: the Aetrix pool's own budget and the one the lease enforces;
    #: ``count_since_project`` is the aggregate over a declared project label and
    #: is reported as Aetrix's record, never as Google capacity.  Neither hides
    #: ``UNCONFIRMED`` rows from the per-minute window.
    def count_since_credential(
        self,
        credential_id: uuid.UUID,
        since: Any,
        now: Any,
        *,
        model: str | None = None,
        include_unconfirmed: bool = False,
    ) -> int:
        """Reservations for one Aetrix credential pool and one model.

        This is the pool's own budget.  It is not a claim about Google: several
        credentials may share one Google project, which is why this count is
        never summed into a Google-level capacity figure.

        ``include_unconfirmed`` adds requests whose consumption Google never
        confirmed (a 5xx or a transport failure).  The per-minute gate includes
        them; the daily gate excludes them, because an outage that served no
        paper must not consume the day's allowance.
        """

        counted = [
            ProviderQuotaReservation.status == "CONSUMED",
            (ProviderQuotaReservation.status == "RESERVED")
            & (ProviderQuotaReservation.expires_at > now),
        ]
        if include_unconfirmed:
            counted.append(ProviderQuotaReservation.status == "UNCONFIRMED")
        conditions = [
            ProviderQuotaReservation.credential_id == credential_id,
            ProviderQuotaReservation.created_at >= since,
            or_(*counted),
        ]
        if model is not None:
            conditions.append(ProviderQuotaReservation.model == model)
        return int(
            self.session.scalar(
                select(func.count(ProviderQuotaReservation.id)).where(*conditions)
            )
            or 0
        )

    def credential_window_counts(
        self,
        credential_ids: list[uuid.UUID],
        *,
        minute_since: Any,
        day_since: Any,
        now: Any,
        model: str | None = None,
    ) -> dict[uuid.UUID, dict[str, int]]:
        """Minute and day reservation counts for many pools in one statement.

        The same predicates as ``count_since_credential`` and
        ``unconfirmed_count_credential``, aggregated with FILTER.  The fleet
        screen reads every pool, and four round trips per credential is what
        made that page slow against a pooled database.
        """

        if not credential_ids:
            return {}
        counted = (
            ProviderQuotaReservation.status == "CONSUMED",
            (ProviderQuotaReservation.status == "RESERVED")
            & (ProviderQuotaReservation.expires_at > now),
        )
        conditions = [ProviderQuotaReservation.credential_id.in_(credential_ids)]
        if model is not None:
            conditions.append(ProviderQuotaReservation.model == model)
        rows = self.session.execute(
            select(
                ProviderQuotaReservation.credential_id,
                func.count(ProviderQuotaReservation.id)
                .filter(
                    and_(
                        ProviderQuotaReservation.created_at >= minute_since,
                        or_(*counted, ProviderQuotaReservation.status == "UNCONFIRMED"),
                    )
                )
                .label("minute"),
                func.count(ProviderQuotaReservation.id)
                .filter(
                    and_(
                        ProviderQuotaReservation.created_at >= day_since,
                        or_(*counted),
                    )
                )
                .label("day"),
                func.count(ProviderQuotaReservation.id)
                .filter(
                    and_(
                        ProviderQuotaReservation.created_at >= day_since,
                        ProviderQuotaReservation.status == "UNCONFIRMED",
                    )
                )
                .label("unconfirmed"),
            )
            .where(*conditions)
            .group_by(ProviderQuotaReservation.credential_id)
        ).all()
        return {
            credential_id: {
                "minute": int(minute_count or 0),
                "day": int(day_count or 0),
                "unconfirmed": int(unconfirmed_count or 0),
            }
            for credential_id, minute_count, day_count, unconfirmed_count in rows
            if credential_id is not None
        }

    def unconfirmed_count_credential(
        self,
        credential_id: uuid.UUID,
        since: Any,
        *,
        model: str | None = None,
    ) -> int:
        """Ambiguous attempts recorded against one pool in the window."""

        conditions = [
            ProviderQuotaReservation.credential_id == credential_id,
            ProviderQuotaReservation.created_at >= since,
            ProviderQuotaReservation.status == "UNCONFIRMED",
        ]
        if model is not None:
            conditions.append(ProviderQuotaReservation.model == model)
        return int(
            self.session.scalar(
                select(func.count(ProviderQuotaReservation.id)).where(*conditions)
            )
            or 0
        )

    def count_since_project(
        self,
        project_id: str,
        since: Any,
        now: Any,
        *,
        model: str | None = None,
        include_unconfirmed: bool = False,
    ) -> int:
        """Reservations for one Google Cloud project and one model.

        This is the number that matters: quota is shared per project, and Gemini
        meters each model separately, so adding keys must not add capacity and a
        flash call must not consume the review model's allowance.

        ``include_unconfirmed`` adds requests whose consumption Google never
        confirmed (a 5xx or a transport failure).  The per-minute gate includes
        them, because hammering an overloaded model is what turns one outage into
        a retry storm.  The daily gate excludes them, because an outage that
        served no paper must not consume the day's allowance.
        """

        counted = [
            ProviderQuotaReservation.status == "CONSUMED",
            (ProviderQuotaReservation.status == "RESERVED")
            & (ProviderQuotaReservation.expires_at > now),
        ]
        if include_unconfirmed:
            counted.append(ProviderQuotaReservation.status == "UNCONFIRMED")
        conditions = [
            ProviderCredential.project_id == project_id,
            ProviderQuotaReservation.created_at >= since,
            or_(*counted),
        ]
        if model is not None:
            conditions.append(ProviderQuotaReservation.model == model)
        return int(
            self.session.scalar(
                select(func.count(ProviderQuotaReservation.id))
                .join(
                    ProviderCredential,
                    ProviderCredential.id == ProviderQuotaReservation.credential_id,
                )
                .where(*conditions)
            )
            or 0
        )

    def unconfirmed_count_project(
        self,
        project_id: str,
        since: Any,
        *,
        model: str | None = None,
    ) -> int:
        """Requests in the window whose quota consumption Google did not confirm.

        Reported beside the confirmed count so an operator can tell "the model
        answered twenty requests" from "twenty requests failed without an answer".
        """

        conditions = [
            ProviderCredential.project_id == project_id,
            ProviderQuotaReservation.created_at >= since,
            ProviderQuotaReservation.status == "UNCONFIRMED",
        ]
        if model is not None:
            conditions.append(ProviderQuotaReservation.model == model)
        return int(
            self.session.scalar(
                select(func.count(ProviderQuotaReservation.id))
                .join(
                    ProviderCredential,
                    ProviderCredential.id == ProviderQuotaReservation.credential_id,
                )
                .where(*conditions)
            )
            or 0
        )

    def project_window_counts(
        self,
        project_ids: list[str],
        *,
        minute_since: Any,
        day_since: Any,
        now: Any,
        model: str | None = None,
    ) -> dict[str, dict[str, int]]:
        """Minute and day reservation counts for many project labels at once.

        Same predicates as ``count_since_project``/``unconfirmed_count_project``,
        aggregated per label so one page visit costs one statement.
        """

        if not project_ids:
            return {}
        counted = (
            ProviderQuotaReservation.status == "CONSUMED",
            (ProviderQuotaReservation.status == "RESERVED")
            & (ProviderQuotaReservation.expires_at > now),
        )
        conditions = [ProviderCredential.project_id.in_(project_ids)]
        if model is not None:
            conditions.append(ProviderQuotaReservation.model == model)
        rows = self.session.execute(
            select(
                ProviderCredential.project_id,
                func.count(ProviderQuotaReservation.id)
                .filter(
                    and_(
                        ProviderQuotaReservation.created_at >= minute_since,
                        or_(*counted, ProviderQuotaReservation.status == "UNCONFIRMED"),
                    )
                )
                .label("minute"),
                func.count(ProviderQuotaReservation.id)
                .filter(
                    and_(
                        ProviderQuotaReservation.created_at >= day_since,
                        or_(*counted),
                    )
                )
                .label("day"),
                func.count(ProviderQuotaReservation.id)
                .filter(
                    and_(
                        ProviderQuotaReservation.created_at >= day_since,
                        ProviderQuotaReservation.status == "UNCONFIRMED",
                    )
                )
                .label("unconfirmed"),
            )
            .join(
                ProviderCredential,
                ProviderCredential.id == ProviderQuotaReservation.credential_id,
            )
            .where(*conditions)
            .group_by(ProviderCredential.project_id)
        ).all()
        return {
            project_id: {
                "minute": int(minute_count or 0),
                "day": int(day_count or 0),
                "unconfirmed": int(unconfirmed_count or 0),
            }
            for project_id, minute_count, day_count, unconfirmed_count in rows
        }

    def active_cooldowns_for(
        self, project_ids: list[str], now: Any
    ) -> dict[str, Any]:
        """Cooldown instants that are still in force, for many labels."""

        if not project_ids:
            return {}
        rows = self.session.execute(
            select(
                ProviderProjectCooldown.project_id,
                ProviderProjectCooldown.cooldown_until,
            ).where(
                ProviderProjectCooldown.project_id.in_(project_ids),
                ProviderProjectCooldown.cooldown_until > now,
            )
        ).all()
        return {project_id: until for project_id, until in rows}

    def project_cooldown(self, project_id: str) -> ProviderProjectCooldown | None:
        return self.session.get(ProviderProjectCooldown, project_id)

    def set_project_cooldown(
        self, *, project_id: str, reason: str, cooldown_until: Any
    ) -> ProviderProjectCooldown:
        row = self.session.get(ProviderProjectCooldown, project_id)
        if row is None:
            row = ProviderProjectCooldown(
                project_id=project_id,
                reason=reason[:300],
                cooldown_until=cooldown_until,
                updated_at=utcnow(),
            )
            self.session.add(row)
        else:
            row.reason = reason[:300]
            row.cooldown_until = cooldown_until
            row.updated_at = utcnow()
        self.session.flush()
        return row

    def clear_project_cooldown(self, project_id: str) -> None:
        row = self.session.get(ProviderProjectCooldown, project_id)
        if row is not None:
            self.session.delete(row)
            self.session.flush()

    def active_project_cooldowns(self, now: Any) -> list[ProviderProjectCooldown]:
        return list(
            self.session.scalars(
                select(ProviderProjectCooldown).where(
                    ProviderProjectCooldown.cooldown_until > now
                )
            )
        )

    def reserve(
        self,
        *,
        tenant_id: uuid.UUID,
        credential_id: uuid.UUID,
        model: str,
        purpose: str,
        ttl_seconds: int,
    ) -> ProviderQuotaReservation:
        now = utcnow()
        row = ProviderQuotaReservation(
            tenant_id=tenant_id,
            credential_id=credential_id,
            model=model,
            purpose=purpose,
            status="RESERVED",
            expires_at=now + timedelta(seconds=ttl_seconds),
            created_at=now,
        )
        self.session.add(row)
        self.session.flush()
        return row

    def get(self, reservation_id: uuid.UUID) -> ProviderQuotaReservation | None:
        return self.session.get(ProviderQuotaReservation, reservation_id)


class UsageRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def record(
        self,
        *,
        tenant_id: uuid.UUID | None,
        credential_id: uuid.UUID | None,
        job_id: uuid.UUID | None,
        provider: str,
        model: str,
        purpose: str,
        prompt_version_id: uuid.UUID | None,
        input_tokens: int | None,
        output_tokens: int | None,
        cached_tokens: int | None,
        cost_usd: Decimal | None,
        reported: bool,
        success: bool,
        request_id: str | None,
        latency_ms: int | None,
        http_status: int | None,
        error_class: str | None,
        project_id: str = "",
        retry_count: int = 0,
        contributor_id: uuid.UUID | None = None,
        error_category: str | None = None,
        provider_code: str | None = None,
        provider_message: str | None = None,
        reached_provider: bool | None = None,
        finish_reason: str | None = None,
        model_role: str | None = None,
        model_chain_position: int | None = None,
        attempt_index: int | None = None,
        routing_decision: str | None = None,
        cost_status: str | None = None,
        queue_wait_ms: int | None = None,
    ) -> ProviderUsage:
        row = ProviderUsage(
            tenant_id=tenant_id,
            contributor_id=contributor_id,
            credential_id=credential_id,
            job_id=job_id,
            project_id=project_id or "",
            provider=provider,
            model=model,
            purpose=purpose,
            retry_count=retry_count,
            prompt_version_id=prompt_version_id,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            cost_usd=cost_usd,
            reported=reported,
            success=success,
            request_id=request_id,
            latency_ms=latency_ms,
            queue_wait_ms=queue_wait_ms,
            http_status=http_status,
            error_class=error_class,
            error_category=error_category,
            provider_code=provider_code,
            provider_message=provider_message,
            reached_provider=reached_provider,
            finish_reason=finish_reason,
            model_role=model_role,
            model_chain_position=model_chain_position,
            attempt_index=attempt_index,
            routing_decision=routing_decision,
            cost_status=cost_status,
        )
        self.session.add(row)
        self.session.flush()
        return row

    def summary(self, tenant_id: uuid.UUID) -> dict[str, Any]:
        """This tenant's recorded provider usage, in the three-model view.

        ``by_model`` is filtered by :mod:`app.core.monitoring_models` so no
        surface can show a fourth model.  The totals stay unfiltered, because
        they are the ledger's real numbers; ``excluded_requests`` is what makes
        the difference visible instead of letting the rows look complete.
        """

        rows = self.session.execute(
            select(
                ProviderUsage.model,
                func.count(ProviderUsage.id),
                func.coalesce(func.sum(ProviderUsage.input_tokens), 0),
                func.coalesce(func.sum(ProviderUsage.output_tokens), 0),
                func.coalesce(func.sum(ProviderUsage.cached_tokens), 0),
                func.coalesce(func.sum(ProviderUsage.cost_usd), 0),
            )
            .where(ProviderUsage.tenant_id == tenant_id)
            .group_by(ProviderUsage.model)
        ).all()
        requests = 0
        input_tokens = 0
        output_tokens = 0
        cached_tokens = 0
        cost = Decimal("0")
        by_model: dict[str, int] = {}
        excluded = 0
        for model, count, input_sum, output_sum, cached_sum, cost_sum in rows:
            requests += int(count)
            input_tokens += int(input_sum)
            output_tokens += int(output_sum)
            cached_tokens += int(cached_sum)
            cost += Decimal(cost_sum or 0)
            if is_monitored_model(model):
                by_model[model] = int(count)
            else:
                excluded += int(count)
        return {
            "tenant_id": tenant_id,
            "requests": requests,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cached_tokens": cached_tokens,
            "cost_usd": float(cost),
            "by_model": by_model,
            "excluded_requests": excluded,
        }

    # ── fleet aggregation ───────────────────────────────────────────────────

    def tokens_since_project(
        self, project_id: str, model: str, since: Any
    ) -> int:
        """Tokens one project/model pair has already spent in a window.

        Google meters tokens per minute as well as requests, and the two
        limits bite at different times: fifteen small calls pass the RPM check
        while one 300K-token call blows the TPM ceiling.  Only reported tokens
        are summed, so the answer is a lower bound and can be exceeded by at
        most the call that is in flight.
        """

        value = self.session.scalar(
            select(
                func.coalesce(func.sum(ProviderUsage.input_tokens), 0)
                + func.coalesce(func.sum(ProviderUsage.output_tokens), 0)
            ).where(
                ProviderUsage.project_id == project_id,
                ProviderUsage.model == model,
                ProviderUsage.created_at >= since,
            )
        )
        return int(value or 0)

    def validation_count_for_credential(
        self,
        credential_id: uuid.UUID,
        model: str,
        since: Any,
    ) -> int:
        """Validation probes charged to one credential pool's allowance."""

        return int(
            self.session.scalar(
                select(func.count(ProviderUsage.id)).where(
                    ProviderUsage.credential_id == credential_id,
                    ProviderUsage.model == model,
                    ProviderUsage.purpose == "validate",
                    ProviderUsage.created_at >= since,
                )
            )
            or 0
        )

    def tokens_since_credential(
        self, credential_id: uuid.UUID, model: str, since: Any
    ) -> int:
        """Reported tokens one credential pool has spent in a minute."""

        value = self.session.scalar(
            select(
                func.coalesce(func.sum(ProviderUsage.input_tokens), 0)
                + func.coalesce(func.sum(ProviderUsage.output_tokens), 0)
            ).where(
                ProviderUsage.credential_id == credential_id,
                ProviderUsage.model == model,
                ProviderUsage.created_at >= since,
            )
        )
        return int(value or 0)

    def credential_pool_usage(
        self,
        credential_ids: list[uuid.UUID],
        *,
        model: str,
        minute_since: Any,
        day_since: Any,
    ) -> dict[uuid.UUID, dict[str, int]]:
        """Validation probes and minute tokens for many pools in one statement."""

        if not credential_ids:
            return {}
        rows = self.session.execute(
            select(
                ProviderUsage.credential_id,
                func.count(ProviderUsage.id)
                .filter(
                    and_(
                        ProviderUsage.purpose == "validate",
                        ProviderUsage.created_at >= minute_since,
                    )
                )
                .label("validations_minute"),
                func.count(ProviderUsage.id)
                .filter(
                    and_(
                        ProviderUsage.purpose == "validate",
                        ProviderUsage.created_at >= day_since,
                    )
                )
                .label("validations_day"),
                (
                    func.coalesce(
                        func.sum(ProviderUsage.input_tokens).filter(
                            ProviderUsage.created_at >= minute_since
                        ),
                        0,
                    )
                    + func.coalesce(
                        func.sum(ProviderUsage.output_tokens).filter(
                            ProviderUsage.created_at >= minute_since
                        ),
                        0,
                    )
                ).label("tokens_minute"),
            )
            .where(
                ProviderUsage.credential_id.in_(credential_ids),
                ProviderUsage.model == model,
            )
            .group_by(ProviderUsage.credential_id)
        ).all()
        return {
            credential_id: {
                "validations_minute": int(validations_minute or 0),
                "validations_day": int(validations_day or 0),
                "tokens_minute": int(tokens_minute or 0),
            }
            for credential_id, validations_minute, validations_day, tokens_minute in rows
            if credential_id is not None
        }

    def project_pool_usage(
        self,
        project_ids: list[str],
        *,
        model: str,
        minute_since: Any,
        day_since: Any,
    ) -> dict[str, dict[str, int]]:
        """Validation probes and minute tokens per project label, in one statement."""

        if not project_ids:
            return {}
        rows = self.session.execute(
            select(
                ProviderUsage.project_id,
                func.count(ProviderUsage.id)
                .filter(
                    and_(
                        ProviderUsage.purpose == "validate",
                        ProviderUsage.created_at >= minute_since,
                    )
                )
                .label("validations_minute"),
                func.count(ProviderUsage.id)
                .filter(
                    and_(
                        ProviderUsage.purpose == "validate",
                        ProviderUsage.created_at >= day_since,
                    )
                )
                .label("validations_day"),
                (
                    func.coalesce(
                        func.sum(ProviderUsage.input_tokens).filter(
                            ProviderUsage.created_at >= minute_since
                        ),
                        0,
                    )
                    + func.coalesce(
                        func.sum(ProviderUsage.output_tokens).filter(
                            ProviderUsage.created_at >= minute_since
                        ),
                        0,
                    )
                ).label("tokens_minute"),
            )
            .where(
                ProviderUsage.project_id.in_(project_ids),
                ProviderUsage.model == model,
            )
            .group_by(ProviderUsage.project_id)
        ).all()
        return {
            project_id: {
                "validations_minute": int(validations_minute or 0),
                "validations_day": int(validations_day or 0),
                "tokens_minute": int(tokens_minute or 0),
            }
            for project_id, validations_minute, validations_day, tokens_minute in rows
        }

    def validation_count(
        self,
        project_id: str,
        model: str,
        since: Any,
    ) -> int:
        """Real validation probes charged to one project/model allowance.

        Probes call Google directly and therefore have no generation
        reservation.  They still consume the same Google quota, so the quota
        estimate and the call gate must count them separately rather than
        pretending the allowance is untouched.
        """

        return int(
            self.session.scalar(
                select(func.count(ProviderUsage.id)).where(
                    ProviderUsage.project_id == project_id,
                    ProviderUsage.model == model,
                    ProviderUsage.purpose == "validate",
                    ProviderUsage.created_at >= since,
                )
            )
            or 0
        )

    def window_stats(
        self,
        since: Any,
        *,
        project_id: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        """Requests, tokens and failures since ``since``.

        Failures are split by class so a 429 (quota) cannot be confused with a
        500 (provider outage) in an alert or a rate calculation.  Both
        ``project_id`` and ``model`` narrow the same ledger, because Google's
        allowance is one pool per project-model pair.
        """

        conditions = [ProviderUsage.created_at >= since]
        if project_id is not None:
            conditions.append(ProviderUsage.project_id == project_id)
        if model is not None:
            conditions.append(ProviderUsage.model == model)

        row = self.session.execute(
            select(
                func.count(ProviderUsage.id),
                func.coalesce(func.sum(ProviderUsage.input_tokens), 0),
                func.coalesce(func.sum(ProviderUsage.output_tokens), 0),
                func.count(ProviderUsage.id).filter(ProviderUsage.success.is_(False)),
                func.count(ProviderUsage.id).filter(
                    ProviderUsage.error_class == "ProviderQuotaError"
                ),
                func.count(ProviderUsage.id).filter(
                    ProviderUsage.error_class == "ProviderAuthenticationError"
                ),
                func.count(ProviderUsage.id).filter(ProviderUsage.success.is_(True)),
                func.count(ProviderUsage.id).filter(ProviderUsage.reported.is_(True)),
            ).where(*conditions)
        ).one()
        (
            requests,
            input_tokens,
            output_tokens,
            failures,
            quota_failures,
            auth_failures,
            successes,
            reported_requests,
        ) = row
        return {
            "attempted": int(requests or 0),
            "requests": int(requests or 0),
            "successes": int(successes or 0),
            "input_tokens": int(input_tokens or 0),
            "output_tokens": int(output_tokens or 0),
            "failures": int(failures or 0),
            "quota_failures": int(quota_failures or 0),
            "auth_failures": int(auth_failures or 0),
            "reported_requests": int(reported_requests or 0),
        }

    def model_window_stats(
        self, since: Any, *, models: tuple[str, ...] | None = None
    ) -> list[dict[str, Any]]:
        """Usage per model since ``since``, optionally restricted to ``models``.

        Monitoring passes the allowlist from :mod:`app.core.monitoring_models`,
        so a retired or deprecated model keeps its rows but cannot appear as a
        row in a three-model table.  ``excluded_requests`` is reported beside the
        table by the caller, not silently dropped.
        """

        conditions = [ProviderUsage.created_at >= since]
        if models is not None:
            conditions.append(ProviderUsage.model.in_(tuple(models)))
        rows = self.session.execute(
            select(
                ProviderUsage.model,
                func.count(ProviderUsage.id),
                func.coalesce(func.sum(ProviderUsage.input_tokens), 0),
                func.coalesce(func.sum(ProviderUsage.output_tokens), 0),
                func.count(ProviderUsage.id).filter(ProviderUsage.success.is_(False)),
            )
            .where(*conditions)
            .group_by(ProviderUsage.model)
            .order_by(ProviderUsage.model)
        ).all()
        return [
            {
                "model": model,
                "requests": int(count),
                "input_tokens": int(input_sum or 0),
                "output_tokens": int(output_sum or 0),
                "failures": int(failures or 0),
            }
            for model, count, input_sum, output_sum, failures in rows
        ]

    def excluded_model_requests(self, since: Any, models: tuple[str, ...]) -> int:
        """Recorded requests whose model is outside ``models``.

        This is how a filtered table reconciles with an unfiltered total.  The
        rows are neither deleted nor reported as a zero-usage model.
        """

        return int(
            self.session.scalar(
                select(func.count(ProviderUsage.id)).where(
                    ProviderUsage.created_at >= since,
                    ProviderUsage.model.not_in(tuple(models)),
                )
            )
            or 0
        )

    def project_window_stats(self, since: Any) -> list[dict[str, Any]]:
        rows = self.session.execute(
            select(
                ProviderUsage.project_id,
                func.count(ProviderUsage.id),
                func.coalesce(func.sum(ProviderUsage.input_tokens), 0),
                func.coalesce(func.sum(ProviderUsage.output_tokens), 0),
                func.count(ProviderUsage.id).filter(ProviderUsage.success.is_(False)),
                func.count(ProviderUsage.id).filter(
                    ProviderUsage.error_class == "ProviderQuotaError"
                ),
            )
            .where(ProviderUsage.created_at >= since)
            .group_by(ProviderUsage.project_id)
            .order_by(ProviderUsage.project_id)
        ).all()
        return [
            {
                "project_id": project,
                "requests": int(count),
                "input_tokens": int(input_sum or 0),
                "output_tokens": int(output_sum or 0),
                "failures": int(failures or 0),
                "quota_failures": int(quota_failures or 0),
            }
            for project, count, input_sum, output_sum, failures, quota_failures in rows
        ]

    def contributor_window_stats(self, since: Any) -> dict[uuid.UUID, dict[str, Any]]:
        """Contribution statistics per contributor.

        Grouped by the ledger's denormalised ``contributor_id``, so a key that
        was retired keeps counting toward the person who lent it.
        """

        rows = self.session.execute(
            select(
                ProviderUsage.contributor_id,
                func.count(ProviderUsage.id),
                func.coalesce(func.sum(ProviderUsage.input_tokens), 0),
                func.coalesce(func.sum(ProviderUsage.output_tokens), 0),
                func.count(ProviderUsage.id).filter(ProviderUsage.success.is_(False)),
                func.count(ProviderUsage.id).filter(
                    ProviderUsage.error_class == "ProviderQuotaError"
                ),
                func.max(ProviderUsage.created_at).filter(ProviderUsage.success.is_(True)),
            )
            .where(
                ProviderUsage.created_at >= since,
                ProviderUsage.contributor_id.is_not(None),
            )
            .group_by(ProviderUsage.contributor_id)
        ).all()
        return {
            contributor_id: {
                "requests": int(count or 0),
                "input_tokens": int(input_sum or 0),
                "output_tokens": int(output_sum or 0),
                "failures": int(failures or 0),
                "quota_failures": int(quota_failures or 0),
                "last_success_at": last_success,
            }
            for (
                contributor_id,
                count,
                input_sum,
                output_sum,
                failures,
                quota_failures,
                last_success,
            ) in rows
            if contributor_id is not None
        }

    def key_window_stats(self, since: Any) -> dict[uuid.UUID, dict[str, Any]]:
        rows = self.session.execute(
            select(
                ProviderUsage.credential_id,
                func.count(ProviderUsage.id),
                func.coalesce(func.sum(ProviderUsage.input_tokens), 0),
                func.coalesce(func.sum(ProviderUsage.output_tokens), 0),
                func.count(ProviderUsage.id).filter(ProviderUsage.success.is_(False)),
                func.count(ProviderUsage.id).filter(
                    ProviderUsage.error_class == "ProviderQuotaError"
                ),
                func.max(ProviderUsage.created_at).filter(ProviderUsage.success.is_(True)),
                func.max(ProviderUsage.created_at).filter(ProviderUsage.success.is_(False)),
            )
            .where(
                ProviderUsage.created_at >= since,
                ProviderUsage.credential_id.is_not(None),
            )
            .group_by(ProviderUsage.credential_id)
        ).all()
        return {
            credential_id: {
                "requests": int(count or 0),
                "input_tokens": int(input_sum or 0),
                "output_tokens": int(output_sum or 0),
                "failures": int(failures or 0),
                "quota_failures": int(quota_failures or 0),
                "last_success_at": last_success,
                "last_failure_at": last_failure,
            }
            for (
                credential_id,
                count,
                input_sum,
                output_sum,
                failures,
                quota_failures,
                last_success,
                last_failure,
            ) in rows
            if credential_id is not None
        }

    def latest_by_credential(
        self, credential_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, ProviderUsage]:
        """Most recent ledger row for each requested credential."""

        if not credential_ids:
            return {}
        rows = self.session.scalars(
            select(ProviderUsage)
            .where(ProviderUsage.credential_id.in_(credential_ids))
            .distinct(ProviderUsage.credential_id)
            .order_by(ProviderUsage.credential_id, ProviderUsage.created_at.desc())
        ).all()
        return {row.credential_id: row for row in rows if row.credential_id is not None}

    def latest_by_project(
        self, project_ids: list[str]
    ) -> dict[str, ProviderUsage]:
        """Most recent ledger row for each requested declared project."""

        if not project_ids:
            return {}
        rows = self.session.scalars(
            select(ProviderUsage)
            .where(ProviderUsage.project_id.in_(project_ids))
            .distinct(ProviderUsage.project_id)
            .order_by(ProviderUsage.project_id, ProviderUsage.created_at.desc())
        ).all()
        return {row.project_id: row for row in rows}

    def latest_failures(self, limit: int = 20) -> list[ProviderUsage]:
        return list(
            self.session.scalars(
                select(ProviderUsage)
                .where(ProviderUsage.success.is_(False))
                .order_by(ProviderUsage.created_at.desc())
                .limit(limit)
            )
        )

    def latest_failures_by_credential(
        self, credential_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, ProviderUsage]:
        if not credential_ids:
            return {}
        rows = self.session.scalars(
            select(ProviderUsage)
            .where(
                ProviderUsage.credential_id.in_(credential_ids),
                ProviderUsage.success.is_(False),
            )
            .distinct(ProviderUsage.credential_id)
            .order_by(ProviderUsage.credential_id, ProviderUsage.created_at.desc())
        ).all()
        return {row.credential_id: row for row in rows if row.credential_id is not None}

    def latest_success(self) -> ProviderUsage | None:
        return self.session.scalar(
            select(ProviderUsage)
            .where(ProviderUsage.success.is_(True))
            .order_by(ProviderUsage.created_at.desc())
            .limit(1)
        )

    def recent_calls(self, limit: int = 25) -> list[ProviderUsage]:
        return list(
            self.session.scalars(
                select(ProviderUsage)
                .order_by(ProviderUsage.created_at.desc())
                .limit(limit)
            )
        )

    def daily(self, since: Any, timezone: str = "UTC") -> list[dict[str, Any]]:
        """Aggregate on the configured quota zone's calendar days.

        ``created_at`` is stored with a timezone.  Converting it to the quota
        zone before truncating is what keeps a 23- or 25-hour daylight-saving
        day from being split or merged with its neighbour.
        """

        local = func.timezone(timezone, ProviderUsage.created_at)
        day = func.timezone(timezone, func.date_trunc("day", local)).label("day")
        rows = self.session.execute(
            select(
                day,
                func.count(ProviderUsage.id),
                func.coalesce(func.sum(ProviderUsage.input_tokens), 0),
                func.coalesce(func.sum(ProviderUsage.output_tokens), 0),
                func.count(ProviderUsage.id).filter(ProviderUsage.success.is_(False)),
            )
            .where(ProviderUsage.created_at >= since)
            .group_by(day)
            .order_by(day)
        ).all()
        return [
            {
                "day": day_value,
                "requests": int(count),
                "input_tokens": int(input_sum or 0),
                "output_tokens": int(output_sum or 0),
                "failures": int(failures or 0),
            }
            for day_value, count, input_sum, output_sum, failures in rows
        ]

    def recent_failures(self, limit: int = 20) -> list[ProviderUsage]:
        """Backward-compatible alias for the failure query."""

        return self.latest_failures(limit)


class AuditRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def add(
        self,
        *,
        tenant_id: uuid.UUID | None,
        actor_type: str,
        actor_id: str | None,
        action: str,
        entity_type: str,
        entity_id: str,
        detail: dict[str, Any],
        before_hash: str | None = None,
        after_hash: str | None = None,
        request_id: str | None = None,
    ) -> AuditEvent:
        event = AuditEvent(
            tenant_id=tenant_id,
            actor_type=actor_type,
            actor_id=actor_id,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            detail=detail,
            before_hash=before_hash,
            after_hash=after_hash,
            request_id=request_id,
        )
        self.session.add(event)
        self.session.flush()
        return event


class ClassRepository:
    """Teaching groups, always read and written through one tenant."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def get(self, tenant_id: uuid.UUID, class_id: uuid.UUID) -> SchoolClass | None:
        return self.session.scalar(
            select(SchoolClass).where(
                SchoolClass.id == class_id, SchoolClass.tenant_id == tenant_id
            )
        )

    def get_by_name(self, tenant_id: uuid.UUID, name: str) -> SchoolClass | None:
        return self.session.scalar(
            select(SchoolClass).where(
                SchoolClass.tenant_id == tenant_id, SchoolClass.name == name
            )
        )

    def list(self, tenant_id: uuid.UUID) -> list[SchoolClass]:
        return list(
            self.session.scalars(
                select(SchoolClass)
                .where(SchoolClass.tenant_id == tenant_id)
                .order_by(SchoolClass.name.asc(), SchoolClass.id.asc())
            )
        )

    def create(
        self, *, tenant_id: uuid.UUID, name: str, year_group: str | None
    ) -> SchoolClass:
        row = SchoolClass(tenant_id=tenant_id, name=name, year_group=year_group)
        self.session.add(row)
        self.session.flush()
        return row

    def delete(self, row: SchoolClass) -> None:
        self.session.delete(row)
        self.session.flush()


class StudentRepository:
    """Roster entries, scoped by tenant and optionally by class."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def get(self, tenant_id: uuid.UUID, student_id: uuid.UUID) -> Student | None:
        return self.session.scalar(
            select(Student).where(
                Student.id == student_id, Student.tenant_id == tenant_id
            )
        )

    def get_by_ref(self, tenant_id: uuid.UUID, student_ref: str) -> Student | None:
        return self.session.scalar(
            select(Student).where(
                Student.tenant_id == tenant_id, Student.student_ref == student_ref
            )
        )

    def list(
        self,
        tenant_id: uuid.UUID,
        *,
        class_id: uuid.UUID | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[Student]:
        statement = select(Student).where(Student.tenant_id == tenant_id)
        if class_id is not None:
            statement = statement.where(Student.class_id == class_id)
        return list(
            self.session.scalars(
                statement.order_by(Student.student_ref.asc(), Student.id.asc())
                .limit(limit)
                .offset(offset)
            )
        )

    def count_for_class(self, tenant_id: uuid.UUID, class_id: uuid.UUID) -> int:
        value = self.session.scalar(
            select(func.count())
            .select_from(Student)
            .where(Student.tenant_id == tenant_id, Student.class_id == class_id)
        )
        return int(value or 0)

    def create(
        self,
        *,
        tenant_id: uuid.UUID,
        student_ref: str,
        display_name: str | None,
        class_id: uuid.UUID | None,
    ) -> Student:
        row = Student(
            tenant_id=tenant_id,
            student_ref=student_ref,
            display_name=display_name,
            class_id=class_id,
        )
        self.session.add(row)
        self.session.flush()
        return row

    def delete(self, row: Student) -> None:
        self.session.delete(row)
        self.session.flush()
