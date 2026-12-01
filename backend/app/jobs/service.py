"""Correction-job lifecycle.

This module owns the rules a job must obey:

* creation is idempotent per tenant and key, and a key cannot be reused for a
  different request;
* only an approved, immutable blueprint and an approved scheme can start a job;
* cancellation is terminal, but cancelling an in-flight job only records the
  request — the worker finalizes it at a safe boundary;
* retry is explicit and resets the attempt budget for a new run.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import __version__
from ..audit.service import AuditService
from ..core.config import Settings
from ..core.errors import AppError, ErrorCode
from ..core.ids import content_hash, utcnow
from ..core.marking_policy import marking_group
from ..core.security import Principal, ensure_exam_manager, ensure_reviewer
from ..correction.guard import RESULT_SOURCE_REFUSED
from ..db.models import (
    CorrectionJob,
    ExamBlueprintVersion,
    JobApproval,
    MarkSchemeVersion,
)
from ..db.repositories import (
    AssignmentRepository,
    BlueprintRepository,
    DocumentRepository,
    JobRepository,
    MarkSchemeRepository,
    SubmissionRepository,
)
from ..schemas.api import (
    CorrectionCreate,
    JobDetailRead,
    JobDocumentRead,
    JobEventRead,
    JobModelAttemptRead,
    JobProviderCallRead,
    JobRead,
    JobReviewDecisionRead,
    JobSubmissionRead,
    RecoveryRequest,
)
from ..schemas.blueprint import BlueprintStructure
from ..services import model_scheduler, operation_budget
from ..services.classroom_job_access import require_job_access, visible_jobs
from .states import JobState


@dataclass(frozen=True, slots=True)
class JobCreation:
    job: CorrectionJob
    created: bool


class JobService:
    def __init__(self, session: Session, settings: Settings) -> None:
        self.session = session
        self.settings = settings
        self.jobs = JobRepository(session)
        self.assignments = AssignmentRepository(session)
        self.submissions = SubmissionRepository(session)
        self.documents = DocumentRepository(session)
        self.blueprints = BlueprintRepository(session)
        self.schemes = MarkSchemeRepository(session)
        self.audit = AuditService(session)

    def create(
        self,
        principal: Principal,
        payload: CorrectionCreate,
        *,
        actor_type: str = "USER",
    ) -> JobCreation:
        assignment = self.assignments.get(principal.tenant_id, payload.assignment_id)
        if assignment is None:
            raise AppError(ErrorCode.NOT_FOUND, "Assignment not found.")
        # The lifecycle is a real gate, not a label: a draft has not been
        # published to students, and an archived assignment is history.  Neither
        # may spend provider requests, whichever path asked for the job.
        if assignment.status in {"DRAFT", "ARCHIVED"}:
            raise AppError(
                ErrorCode.ASSIGNMENT_NOT_READY,
                f"This assignment is {assignment.status.lower()}, so it does not "
                "accept correction runs.",
                details={"assignment_status": assignment.status},
            )
        submission = self.submissions.get(principal.tenant_id, payload.submission_id)
        if submission is None:
            raise AppError(ErrorCode.NOT_FOUND, "Submission not found.")
        if submission.assignment_id != assignment.id:
            raise AppError(ErrorCode.CONFLICT, "The submission does not belong to this assignment.")
        if assignment.blueprint_version_id is None or assignment.scheme_version_id is None:
            raise AppError(
                ErrorCode.ASSIGNMENT_NOT_READY,
                "The assignment has no blueprint or mark scheme attached.",
            )

        blueprint = self.blueprints.get(principal.tenant_id, assignment.blueprint_version_id)
        if blueprint is None:
            raise AppError(ErrorCode.ASSIGNMENT_NOT_READY, "The assignment blueprint is missing.")
        if self.settings.marking.blueprint_approval_required and blueprint.status != "APPROVED":
            raise AppError(
                ErrorCode.BLUEPRINT_NOT_APPROVED,
                "The assignment blueprint is not approved.",
            )
        scheme = self.schemes.get_version(principal.tenant_id, assignment.scheme_version_id)
        if scheme is None:
            raise AppError(ErrorCode.ASSIGNMENT_NOT_READY, "The assignment mark scheme is missing.")
        if scheme.status != "APPROVED":
            raise AppError(
                ErrorCode.ASSIGNMENT_NOT_READY,
                "The assignment mark scheme is not approved.",
            )

        request_hash = self._request_hash(
            submission.content_hash, blueprint, scheme, payload.marking_mode
        )
        key = payload.idempotency_key or self._automatic_key(
            principal.tenant_id, assignment.id, submission.id, blueprint, scheme
        )

        existing = self.jobs.find_by_idempotency(principal.tenant_id, key)
        if existing is not None:
            return self._existing(existing, request_hash)

        # A different key for the same inputs must not start a second, parallel
        # run: the same script would be marked twice and paid for twice.  The
        # caller gets the run already in flight instead.
        in_flight = self.jobs.active_for_inputs(
            principal.tenant_id,
            submission_id=submission.id,
            scheme_version_id=scheme.id,
            blueprint_version_id=blueprint.id,
            submission_hash=submission.content_hash,
        )
        if in_flight is not None:
            return JobCreation(job=in_flight, created=False)

        # The model is chosen once, here, before any paid request exists.  The
        # scheduler reads the verified registry, credential health, in-flight
        # load and the per-model ledger; it never guesses a quota and never
        # spends one.
        #
        # A momentarily unhealthy fleet must not make the product unqueueable:
        # credentials can recover between now and the run, and the provider
        # layer already parks an unusable job with a typed provider error rather
        # than inventing a mark.  So the assignment falls back to the configured
        # model and says why, instead of refusing the job outright.
        try:
            model_choice = model_scheduler.choose(self.session, self.settings)
        except model_scheduler.NoEligibleModelError as error:
            model_choice = model_scheduler.Assignment(
                model_id=self.settings.provider.model_primary,
                reason=(
                    "no model was eligible at creation, so the configured model "
                    f"is assigned and the run will report the provider failure: {error}"
                ),
                candidates=tuple(error.considered),
            )

        try:
            job = self.jobs.create(
                tenant_id=principal.tenant_id,
                assignment_id=assignment.id,
                submission_id=submission.id,
                blueprint_version_id=blueprint.id,
                scheme_version_id=scheme.id,
                idempotency_key=key,
                request_hash=request_hash,
                max_attempts=self.settings.worker.max_attempts,
                marking_mode=payload.marking_mode,
            )
            # Recorded on the job itself, so a resumed job keeps the model that
            # started it and the audit trail can explain the choice.
            job.primary_model = model_choice.model_id
            # The inputs this run was requested with, written once: eligibility for
            # a re-mark is decided by comparing these, and the engine's own
            # submission hash describes the ingested documents instead.
            job.input_content_hash = submission.content_hash
            self.jobs.add_event(
                job,
                from_state=None,
                to_state=JobState.CREATED.value,
                detail={
                    "assignment_id": str(assignment.id),
                    "submission_id": str(submission.id),
                    "blueprint_version_id": str(blueprint.id),
                    "scheme_version_id": str(scheme.id),
                    "request_hash": request_hash,
                    "marking_mode": payload.marking_mode or "CONFIGURED",
                    "marking_model": model_choice.model_id,
                    "marking_model_reason": model_choice.reason,
                },
                actor=(
                    "system:assignment-automation"
                    if actor_type != "USER"
                    else f"user:{principal.user_id}"
                ),
            )
            self.audit.record(
                tenant_id=principal.tenant_id,
                action="job.created",
                entity_type="correction_job",
                entity_id=job.id,
                actor_type=actor_type,
                actor_id=principal.user_id if actor_type == "USER" else None,
                detail={
                    "assignment_id": str(assignment.id),
                    "submission_id": str(submission.id),
                    "idempotency_key": key,
                },
            )
            self.session.commit()
            return JobCreation(job=job, created=True)
        except IntegrityError:
            self.session.rollback()
            existing = self.jobs.find_by_idempotency(principal.tenant_id, key)
            if existing is None:
                raise
            return self._existing(existing, request_hash)

    def _existing(self, job: CorrectionJob, request_hash: str) -> JobCreation:
        if job.request_hash != request_hash:
            raise AppError(
                ErrorCode.CONFLICT,
                "This idempotency key was already used for a different request.",
            )
        return JobCreation(job=job, created=False)

    def _request_hash(
        self,
        submission_hash: str,
        blueprint: ExamBlueprintVersion,
        scheme: MarkSchemeVersion,
        marking_mode: str | None = None,
    ) -> str:
        """The identity of this request, including an explicitly chosen mode.

        A mode is part of what the requester asked for: reusing one idempotency
        key to demand a different mode must conflict rather than silently return
        the job already marked in the other mode.  When no mode was requested the
        digest is exactly the historical one, so jobs created before the field
        existed still match their own idempotency key.
        """

        parts = [
            submission_hash,
            blueprint.content_hash,
            scheme.content_hash,
            __version__,
        ]
        if marking_mode:
            parts.append(f"marking_mode={marking_mode}")
        return content_hash(*parts)

    def _automatic_key(
        self,
        tenant_id: uuid.UUID,
        assignment_id: uuid.UUID,
        submission_id: uuid.UUID,
        blueprint: ExamBlueprintVersion,
        scheme: MarkSchemeVersion,
    ) -> str:
        return content_hash(
            "auto",
            str(tenant_id),
            str(assignment_id),
            str(submission_id),
            str(blueprint.id),
            str(scheme.id),
            __version__,
        )

    def get(self, tenant_id: uuid.UUID, job_id: uuid.UUID) -> CorrectionJob:
        job = self.jobs.get(tenant_id, job_id)
        if job is None:
            raise AppError(ErrorCode.NOT_FOUND, "Correction job not found.")
        return job

    def get_with_events(
        self, tenant_id: uuid.UUID, job_id: uuid.UUID
    ) -> tuple[CorrectionJob, list]:
        job = self.get(tenant_id, job_id)
        return job, self.jobs.events(tenant_id, job_id)

    def detail(self, principal: Principal, job_id: uuid.UUID) -> JobDetailRead:
        """Everything the queue's detail view may show, scoped to one tenant.

        Context rows are fetched through tenant-scoped repositories as well, so
        a job UUID from another workspace cannot be used to read its submission,
        documents, provider calls or review decisions.
        """
        job, events = self.get_with_events(principal.tenant_id, job_id)
        require_job_access(self.session, principal, job)
        submission = self.submissions.get(principal.tenant_id, job.submission_id)
        assignment = self.assignments.get(principal.tenant_id, job.assignment_id)
        documents = (
            self.documents.list_for_submission(principal.tenant_id, submission.id)
            if submission is not None
            else []
        )
        usage = self.jobs.latest_provider_usage(principal.tenant_id, job.id)
        attempts = self.jobs.model_attempts(principal.tenant_id, job.id)
        # Marking and verification are counted separately here, from the ledger,
        # so a job's real spend is readable without the server log.  Task rows
        # are never presented as requests.
        spending = self.jobs.job_request_summary(principal.tenant_id, job.id)
        operations = [
            operation_budget.describe(
                operation,
                job_finished=job.state
                in {"COMPLETED", "REVIEW_REQUIRED", "FAILED", "CANCELLED"},
            )
            for operation in operation_budget.operations_for_job(
                self.session, job
            )
        ]
        decisions = self.jobs.review_decisions(principal.tenant_id, job.id)
        base = JobRead.model_validate(job)
        return JobDetailRead(
            **base.model_dump(),
            events=[JobEventRead.model_validate(event) for event in events],
            submission=JobSubmissionRead.model_validate(submission) if submission else None,
            assignment_name=assignment.name if assignment else None,
            documents=[JobDocumentRead.model_validate(document) for document in documents],
            provider_call=JobProviderCallRead.model_validate(usage) if usage else None,
            review_decisions=[
                JobReviewDecisionRead.model_validate(decision) for decision in decisions
            ],
            review_reasons=self._review_reasons(events),
            spending=spending,
            operations=operations,
            model_attempts=[
                JobModelAttemptRead(
                    model=row.model,
                    # The tier is derived from the verified registry, so an
                    # attempt can never be attributed to the wrong one.
                    group=marking_group(row.model) or "UNKNOWN",
                    # A masked pool reference: enough to reconcile the attempt
                    # against the fleet, never the key or its project.
                    credential_ref=(
                        str(row.credential_id)[:8] if row.credential_id else None
                    ),
                    role=row.model_role,
                    chain_position=row.model_chain_position,
                    attempt_index=row.attempt_index,
                    success=row.success,
                    routing_decision=row.routing_decision,
                    error_category=row.error_category,
                    provider_code=row.provider_code,
                    http_status=row.http_status,
                    latency_ms=row.latency_ms,
                    input_tokens=row.input_tokens,
                    output_tokens=row.output_tokens,
                    cost_usd=(
                        float(row.cost_usd) if row.cost_usd is not None else None
                    ),
                    created_at=row.created_at,
                )
                for row in attempts
            ],
        )

    @staticmethod
    def _review_reasons(events: list) -> list[str]:
        """The reasons recorded on the most recent REVIEW_REQUIRED transition."""
        for event in reversed(events):
            if event.to_state != JobState.REVIEW_REQUIRED.value:
                continue
            raw = event.detail.get("review_reasons")
            if isinstance(raw, list):
                reasons = [str(item).strip() for item in raw if str(item).strip()]
                if reasons:
                    return reasons
            for key in ("reason", "message"):
                value = event.detail.get(key)
                if isinstance(value, str) and value.strip():
                    return [value.strip()]
            return []
        return []

    def cancel(self, principal: Principal, job_id: uuid.UUID) -> CorrectionJob:
        ensure_reviewer(principal)
        job = self.jobs.get(principal.tenant_id, job_id, for_update=True)
        if job is None:
            raise AppError(ErrorCode.NOT_FOUND, "Correction job not found.")
        require_job_access(self.session, principal, job)
        state = JobState(job.state)
        if state is JobState.CANCELLED:
            self.session.commit()
            return job
        if state in {JobState.COMPLETED, JobState.FAILED}:
            raise AppError(
                ErrorCode.JOB_NOT_CANCELLABLE,
                "A completed or failed job cannot be cancelled; retry a failed job instead.",
            )

        # Cancellation is terminal.  The lease is cleared so the job cannot be
        # reclaimed; a worker already inside the pipeline may finish its current
        # call, but it must observe ``cancel_requested`` before persisting any
        # result.  The row lock above serialises two cancels, and the worker's
        # checkpoint is what prevents an unsafe mid-call interruption.
        had_worker_lease = job.lease_owner is not None
        job.cancel_requested = True
        job.lease_owner = None
        job.lease_expires_at = None
        self.jobs.transition(
            job,
            JobState.CANCELLED,
            detail={
                "reason": "cancelled by user",
                "previous_state": state.value,
                "had_worker_lease": had_worker_lease,
            },
            actor=f"user:{principal.user_id}",
        )
        self.audit.record(
            tenant_id=principal.tenant_id,
            action="job.cancelled",
            entity_type="correction_job",
            entity_id=job.id,
            actor_type="USER",
            actor_id=principal.user_id,
            detail={
                "previous_state": state.value,
                "had_worker_lease": had_worker_lease,
            },
        )
        self.session.commit()
        return job

    def retry(self, principal: Principal, job_id: uuid.UUID) -> CorrectionJob:
        job = self.jobs.get(principal.tenant_id, job_id, for_update=True)
        if job is None:
            raise AppError(ErrorCode.NOT_FOUND, "Correction job not found.")
        require_job_access(self.session, principal, job)
        state = JobState(job.state)
        if state is JobState.REVIEW_REQUIRED:
            raise AppError(
                ErrorCode.JOB_NOT_RETRYABLE,
                "Teacher review is required first; retry applies to failed or suspended jobs.",
            )
        if state not in {JobState.FAILED, JobState.RETRY_SUSPENDED}:
            raise AppError(
                ErrorCode.JOB_NOT_RETRYABLE,
                "Only a failed or suspended job can be retried.",
            )
        if job.retryable is False:
            raise AppError(
                ErrorCode.JOB_NOT_RETRYABLE,
                "This job exhausted its attempt budget; create a new correction job.",
            )

        # A user-authorised retry is the one place a new *bounded* operation may
        # begin.  The previous allowances are closed (their history stays
        # readable) and the pipeline opens the next one; an automatic worker
        # retry never closes anything, so it can never reset a budget.
        closed = operation_budget.close_operations(self.session, job)

        previous_attempts = job.attempts
        previous_error = job.error_code
        job.attempts = 0
        job.cancel_requested = False
        job.error_code = None
        job.error_message = None
        job.retryable = None
        job.finished_at = None
        job.lease_owner = None
        job.lease_expires_at = None
        self.jobs.transition(
            job,
            JobState.VALIDATING,
            detail={
                "reason": "manual retry",
                "previous_state": state.value,
                "previous_attempts": previous_attempts,
                "previous_error_code": previous_error,
            },
            actor=f"user:{principal.user_id}",
        )
        self.audit.record(
            tenant_id=principal.tenant_id,
            action="job.retried",
            entity_type="correction_job",
            entity_id=job.id,
            actor_type="USER",
            actor_id=principal.user_id,
            detail={
                "previous_state": state.value,
                "previous_attempts": previous_attempts,
                "previous_error_code": previous_error,
                "closed_operations": [
                    {"kind": item.kind, "operation_number": item.operation_number}
                    for item in closed
                ],
            },
        )
        self.session.commit()
        return job

    def recover(
        self, principal: Principal, job_id: uuid.UUID, payload: RecoveryRequest
    ) -> JobCreation:
        """Create a fresh, linked job that re-marks a refused run.

        A refused run is evidence, never a result.  Recovery therefore never
        edits it: the new job points back at the refusal, pins the same engine,
        and runs the unchanged pipeline, so the guard, integrity checks and
        approval gates all apply to the new attempt as they would to any other.

        Repeating the request returns the recovery already in progress, and the
        per-attempt idempotency key makes a concurrent duplicate collapse onto
        the same row rather than fanning out.
        """

        ensure_exam_manager(principal)
        source = self.jobs.get(principal.tenant_id, job_id, for_update=True)
        if source is None:
            raise AppError(ErrorCode.NOT_FOUND, "Correction job not found.")
        require_job_access(self.session, principal, source)
        if JobState(source.state) is not JobState.REVIEW_REQUIRED:
            raise AppError(
                ErrorCode.JOB_NOT_RECOVERABLE,
                "Only a refused marking run waiting for review can be re-marked.",
                details={"state": source.state},
            )
        if source.result_source != RESULT_SOURCE_REFUSED:
            raise AppError(
                ErrorCode.JOB_NOT_RECOVERABLE,
                "This run was not refused by the result guard, so there is nothing "
                "to recover. Use retry for a failed or suspended job.",
                details={
                    "state": source.state,
                    "result_source": source.result_source,
                },
            )
        approval = self.session.scalar(
            select(JobApproval.id).where(
                JobApproval.tenant_id == principal.tenant_id,
                JobApproval.job_id == source.id,
            )
        )
        if approval is not None:
            raise AppError(
                ErrorCode.CONFLICT,
                "This run was approved, so it cannot be re-marked.",
            )
        if not source.engine_name:
            raise AppError(
                ErrorCode.JOB_NOT_RECOVERABLE,
                "This run has no recorded engine, so the re-mark cannot be pinned "
                "to the same methodology.",
            )

        # The inputs must still be usable: a recovery cannot quietly mark against
        # a blueprint or scheme that has since been withdrawn or corrupted.
        blueprint = self.blueprints.get(principal.tenant_id, source.blueprint_version_id)
        if blueprint is None or blueprint.status != "APPROVED":
            raise AppError(
                ErrorCode.RESULT_NOT_READY,
                "The blueprint this run was marked against is no longer approved.",
            )
        try:
            BlueprintStructure.model_validate(blueprint.structure)
        except ValueError as error:
            raise AppError(
                ErrorCode.RESULT_NOT_READY,
                "The blueprint this run was marked against is not valid.",
            ) from error
        scheme = self.schemes.get_version(principal.tenant_id, source.scheme_version_id)
        if scheme is None or scheme.status != "APPROVED":
            raise AppError(
                ErrorCode.RESULT_NOT_READY,
                "The mark scheme this run was marked against is no longer approved.",
            )

        active = self.jobs.active_recovery_of(principal.tenant_id, source.id)
        if active is not None:
            return JobCreation(job=active, created=False)

        attempt = len(self.jobs.recoveries_of(principal.tenant_id, source.id)) + 1
        key = content_hash(
            "recovery", str(principal.tenant_id), str(source.id), str(attempt)
        )
        request_hash = content_hash(
            source.request_hash, "recovery", str(source.id), str(attempt), __version__
        )
        existing = self.jobs.find_by_idempotency(principal.tenant_id, key)
        if existing is not None:
            return self._existing(existing, request_hash)

        try:
            job = self.jobs.create(
                tenant_id=principal.tenant_id,
                assignment_id=source.assignment_id,
                submission_id=source.submission_id,
                blueprint_version_id=source.blueprint_version_id,
                scheme_version_id=source.scheme_version_id,
                idempotency_key=key,
                request_hash=request_hash,
                max_attempts=self.settings.worker.max_attempts,
                recovery_of_job_id=source.id,
                requested_engine_name=source.engine_name,
                requested_engine_version=source.engine_version,
                # A re-mark continues the paper in the mode it was marked in.  A
                # recovery that quietly used another mode would put two request
                # shapes in one paper and make the comparison meaningless.
                marking_mode=source.marking_mode,
            )
            self.jobs.add_event(
                job,
                from_state=None,
                to_state=JobState.CREATED.value,
                detail={
                    "recovery_of_job_id": str(source.id),
                    "attempt": attempt,
                    "source_state": source.state,
                    "source_result_source": source.result_source,
                    "requested_engine_name": source.engine_name,
                    "requested_engine_version": source.engine_version,
                    "marking_mode": source.marking_mode,
                    "reason": payload.reason,
                },
                actor=f"user:{principal.user_id}",
            )
            self.audit.record(
                tenant_id=principal.tenant_id,
                action="job.recovery_requested",
                entity_type="correction_job",
                entity_id=job.id,
                actor_type="USER",
                actor_id=principal.user_id,
                detail={
                    "recovery_of_job_id": str(source.id),
                    "attempt": attempt,
                    "requested_engine_name": source.engine_name,
                    "requested_engine_version": source.engine_version,
                    "reason": payload.reason,
                },
            )
            self.session.commit()
            return JobCreation(job=job, created=True)
        except IntegrityError:
            self.session.rollback()
            existing = self.jobs.find_by_idempotency(principal.tenant_id, key)
            if existing is None:
                raise
            return self._existing(existing, request_hash)

    def list(
        self, principal: Principal, *, state: str | None = None, limit: int = 50
    ) -> list[CorrectionJob]:
        return visible_jobs(
            self.session,
            principal,
            self.jobs.list(principal.tenant_id, state=state, limit=limit),
        )

    def mark_failed(
        self,
        job: CorrectionJob,
        *,
        code: str,
        message: str,
        retryable: bool,
        actor: str = "system",
    ) -> CorrectionJob:
        target = (
            JobState.RETRY_SUSPENDED
            if retryable and job.attempts < job.max_attempts
            else JobState.FAILED
        )
        job.error_code = code
        job.error_message = message[:2000]
        job.retryable = retryable
        job.lease_owner = None
        job.lease_expires_at = None
        self.jobs.transition(
            job,
            target,
            detail={"code": code, "retryable": retryable},
            actor=actor,
        )
        self.session.commit()
        return job

    def finish(self, job: CorrectionJob, *, actor: str = "system") -> CorrectionJob:
        # Finalisation is retried by design: a worker can lose its lease between
        # persisting results and marking the job complete. Finishing a job that
        # is already complete is a no-op, not an illegal transition.
        if JobState(job.state) is JobState.COMPLETED:
            return job
        if JobState(job.state) is JobState.CANCELLED:
            return job
        if JobState(job.state) is not JobState.FINALIZING:
            self.jobs.transition(
                job,
                JobState.FINALIZING,
                detail={"event": "results_finalized"},
                actor=actor,
            )
        self.jobs.transition(
            job,
            JobState.COMPLETED,
            detail={"event": "completed"},
            actor=actor,
        )
        job.lease_owner = None
        job.lease_expires_at = None
        job.finished_at = utcnow()
        self.session.commit()
        return job
