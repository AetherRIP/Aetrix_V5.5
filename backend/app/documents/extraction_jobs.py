"""Create, inspect and steer durable scheme-extraction jobs.

The API's job here is short: validate the request, store one row and return its
id.  Reading the document happens in the worker, so a 34-page scheme with ten
scanned pages no longer has to finish inside one HTTP request for the browser to
learn the outcome.

Two rules are enforced at creation, and again when the worker starts:

* a blueprint extraction needs a processed mark-scheme document;
* a criteria transcription needs an **approved** blueprint version, because the
  transcription is validated against that exact structure.

Creation is idempotent per tenant and key, so a double click collapses onto one
job instead of paying twice.  The key is derived from the work itself — document
hash, extraction type, planning configuration, prompt asset and, for criteria,
the blueprint version — so "extract again" after a *change* is a new job, while
a repeated click is the same one.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..audit.service import AuditService
from ..core.config import Settings
from ..core.errors import AppError, ErrorCode
from ..core.ids import content_hash
from ..core.security import Principal, ensure_exam_manager
from ..db.extraction_models import ExtractionJob
from ..db.extraction_repository import ExtractionBatchRepository, ExtractionJobRepository
from ..db.models import Document, Exam, MarkScheme, MarkSchemeVersion
from ..db.repositories import BlueprintRepository, MarkSchemeRepository
from ..documents.batches import BATCH_MAX_PAGES
from ..prompts.registry import PromptRegistry
from .extraction_states import ExtractionJobState

BLUEPRINT = "BLUEPRINT"
CRITERIA = "CRITERIA"

PROMPT_IDS: dict[str, str] = {
    BLUEPRINT: "blueprint_extraction",
    CRITERIA: "scheme_criteria_extraction",
}


@dataclass(frozen=True, slots=True)
class JobCreation:
    job: ExtractionJob
    created: bool


def stored_provider(row: Any) -> SimpleNamespace:
    """The attribute surface ``finalize`` reads, rebuilt from a stored batch.

    A resumed job has no live provider call for a batch it read on an earlier
    attempt, so the merge cannot depend on one.  Everything the metadata records
    was persisted with the batch; this rebuilds it without inventing a value the
    row does not hold.
    """

    prompt = SimpleNamespace(
        prompt_id=None,
        version=row.prompt_version,
        content_hash=row.prompt_hash,
    )
    usage = SimpleNamespace(input_tokens=row.input_tokens, output_tokens=row.output_tokens)
    response = SimpleNamespace(
        model=row.model,
        usage=usage,
        provider_request_id=row.provider_request_id,
        latency_ms=row.duration_ms,
    )
    return SimpleNamespace(
        usage_id=row.usage_id,
        provider_name="gemini",
        pool_id=row.pool_id,
        prompt=prompt,
        response=response,
        cost_usd=None,
    )


class ExtractionJobService:
    def __init__(
        self,
        session: Session,
        settings: Settings,
        registry: PromptRegistry | None = None,
    ) -> None:
        self.session = session
        self.settings = settings
        self.registry = registry
        self.jobs = ExtractionJobRepository(session)
        self.batches = ExtractionBatchRepository(session)
        self.schemes = MarkSchemeRepository(session)
        self.blueprints = BlueprintRepository(session)
        self.audit = AuditService(session)

    # -- creation --------------------------------------------------------
    def create_blueprint(
        self,
        principal: Principal,
        exam_id: uuid.UUID,
        scheme_version_id: uuid.UUID,
        *,
        prompt_version: int | None = None,
        idempotency_key: str | None = None,
    ) -> JobCreation:
        return self._create(
            principal,
            exam_id=exam_id,
            scheme_version_id=scheme_version_id,
            extraction_type=BLUEPRINT,
            blueprint_version_id=None,
            prompt_version=prompt_version,
            idempotency_key=idempotency_key,
        )

    def create_criteria(
        self,
        principal: Principal,
        scheme_version_id: uuid.UUID,
        *,
        blueprint_version_id: uuid.UUID,
        prompt_version: int | None = None,
        idempotency_key: str | None = None,
    ) -> JobCreation:
        version = self.schemes.get_version(principal.tenant_id, scheme_version_id)
        if version is None:
            raise AppError(ErrorCode.NOT_FOUND, "Mark-scheme version not found.")
        scheme = self.schemes.get_scheme(principal.tenant_id, version.mark_scheme_id)
        if scheme is None:
            raise AppError(ErrorCode.NOT_FOUND, "Mark scheme not found.")
        return self._create(
            principal,
            exam_id=scheme.exam_id,
            scheme_version_id=scheme_version_id,
            extraction_type=CRITERIA,
            blueprint_version_id=blueprint_version_id,
            prompt_version=prompt_version,
            idempotency_key=idempotency_key,
        )

    def _create(
        self,
        principal: Principal,
        *,
        exam_id: uuid.UUID,
        scheme_version_id: uuid.UUID,
        extraction_type: str,
        blueprint_version_id: uuid.UUID | None,
        prompt_version: int | None,
        idempotency_key: str | None,
    ) -> JobCreation:
        ensure_exam_manager(principal)
        exam = self.session.scalar(
            select(Exam).where(
                Exam.id == exam_id, Exam.tenant_id == principal.tenant_id
            )
        )
        if exam is None:
            raise AppError(ErrorCode.NOT_FOUND, "Exam not found.")

        version, _scheme, document = self._source(
            principal.tenant_id, exam_id, scheme_version_id
        )
        blueprint = None
        if extraction_type == CRITERIA:
            if blueprint_version_id is None:
                raise AppError(
                    ErrorCode.VALIDATION_ERROR,
                    "Criteria transcription needs the blueprint version it will be "
                    "checked against.",
                )
            blueprint = self.blueprints.get(principal.tenant_id, blueprint_version_id)
            if blueprint is None or blueprint.exam_id != exam_id:
                raise AppError(
                    ErrorCode.NOT_FOUND, "Blueprint version not found for this exam."
                )
            if blueprint.status != "APPROVED":
                raise AppError(
                    ErrorCode.BLUEPRINT_NOT_APPROVED,
                    "Criteria are reviewed against an approved blueprint. Approve "
                    f"blueprint version {blueprint.version} first, then extract.",
                    details={"blueprint_status": blueprint.status},
                )

        prompt_id = PROMPT_IDS[extraction_type]
        prompt_hash = None
        if self.registry is not None:
            asset = self.registry.load(prompt_id, prompt_version)
            prompt_version = asset.version
            prompt_hash = asset.content_hash

        fingerprint = self._fingerprint(
            extraction_type=extraction_type,
            scheme_version_id=scheme_version_id,
            document_hash=document.content_hash,
            blueprint_hash=blueprint.content_hash if blueprint is not None else None,
            prompt_id=prompt_id,
            prompt_version=prompt_version,
        )
        key = idempotency_key or content_hash(
            "extraction-job",
            str(principal.tenant_id),
            str(exam_id),
            str(scheme_version_id),
            extraction_type,
            str(blueprint_version_id) if blueprint_version_id else "",
            fingerprint,
        )

        existing = self.jobs.find_by_idempotency(principal.tenant_id, key)
        if existing is not None:
            if existing.fingerprint != fingerprint:
                raise AppError(
                    ErrorCode.CONFLICT,
                    "This idempotency key was already used for a different extraction.",
                )
            return JobCreation(job=existing, created=False)

        job = ExtractionJob(
            tenant_id=principal.tenant_id,
            exam_id=exam_id,
            scheme_version_id=scheme_version_id,
            blueprint_version_id=blueprint.id if blueprint is not None else None,
            extraction_type=extraction_type,
            state=ExtractionJobState.QUEUED.value,
            progress=0.0,
            source_document_id=document.id,
            source_document_hash=document.content_hash,
            fingerprint=fingerprint,
            idempotency_key=key,
            prompt_id=prompt_id,
            prompt_version=prompt_version,
            prompt_hash=prompt_hash,
            plan={},
            batch_count=0,
            completed_batches=0,
            attempts=0,
            max_attempts=self.settings.worker.max_attempts,
            result_summary={},
            created_by=principal.user_id,
            cancel_requested=False,
        )
        try:
            self.jobs.add(job)
            self.jobs.add_event(
                job,
                from_state=None,
                to_state=ExtractionJobState.QUEUED.value,
                detail={
                    "extraction_type": extraction_type,
                    "exam_id": str(exam_id),
                    "scheme_version_id": str(scheme_version_id),
                    "scheme_version": version.version,
                    "scheme_status": version.status,
                    "blueprint_version_id": (
                        str(blueprint.id) if blueprint is not None else None
                    ),
                    "document_id": str(document.id),
                    "document_hash": document.content_hash,
                    "prompt_id": prompt_id,
                    "prompt_version": prompt_version,
                    "fingerprint": fingerprint,
                },
                actor=f"user:{principal.user_id}",
            )
            self.audit.record(
                tenant_id=principal.tenant_id,
                action="extraction.job_queued",
                entity_type="extraction_job",
                entity_id=job.id,
                actor_type="USER",
                actor_id=principal.user_id,
                detail={
                    "extraction_type": extraction_type,
                    "exam_id": str(exam_id),
                    "scheme_version_id": str(scheme_version_id),
                    "blueprint_version_id": (
                        str(blueprint.id) if blueprint is not None else None
                    ),
                },
            )
            self.session.commit()
        except IntegrityError:
            self.session.rollback()
            existing = self.jobs.find_by_idempotency(principal.tenant_id, key)
            if existing is None:
                raise
            return JobCreation(job=existing, created=False)
        return JobCreation(job=job, created=True)

    def _source(
        self, tenant_id: uuid.UUID, exam_id: uuid.UUID, scheme_version_id: uuid.UUID
    ) -> tuple[MarkSchemeVersion, MarkScheme, Document]:
        version = self.schemes.get_version(tenant_id, scheme_version_id)
        if version is None:
            raise AppError(ErrorCode.NOT_FOUND, "Mark-scheme version not found.")
        scheme = self.schemes.get_scheme(tenant_id, version.mark_scheme_id)
        if scheme is None or scheme.exam_id != exam_id:
            raise AppError(
                ErrorCode.NOT_FOUND, "Mark-scheme version not found for this exam."
            )
        if version.status == "SUPERSEDED":
            raise AppError(ErrorCode.CONFLICT, "A superseded mark scheme cannot be extracted.")
        if scheme.document_id is None:
            raise AppError(
                ErrorCode.CONFLICT,
                "This mark-scheme version has no uploaded document to extract from.",
            )
        document = self.session.scalar(
            select(Document).where(
                Document.id == scheme.document_id, Document.tenant_id == tenant_id
            )
        )
        if document is None:
            raise AppError(ErrorCode.NOT_FOUND, "The mark-scheme document is missing.")
        if document.kind != "MARK_SCHEME" or document.status != "PROCESSED":
            raise AppError(
                ErrorCode.CONFLICT,
                "The mark-scheme document is not processed and available for extraction.",
            )
        return version, scheme, document

    def _fingerprint(
        self,
        *,
        extraction_type: str,
        scheme_version_id: uuid.UUID,
        document_hash: str,
        blueprint_hash: str | None,
        prompt_id: str,
        prompt_version: int | None,
    ) -> str:
        """The identity of the work a stored batch may be reused under."""

        return content_hash(
            "extraction",
            extraction_type,
            str(scheme_version_id),
            document_hash,
            blueprint_hash or "",
            prompt_id,
            str(prompt_version or 0),
            f"max_pages={BATCH_MAX_PAGES}",
            f"image_budget={self.settings.extraction.image_budget_bytes}",
        )

    # -- reads -----------------------------------------------------------
    def get(self, tenant_id: uuid.UUID, job_id: uuid.UUID) -> ExtractionJob:
        job = self.jobs.get(tenant_id, job_id)
        if job is None:
            raise AppError(ErrorCode.NOT_FOUND, "Extraction job not found.")
        return job

    def detail(
        self, principal: Principal, job_id: uuid.UUID
    ) -> tuple[ExtractionJob, list, list]:
        job = self.get(principal.tenant_id, job_id)
        return (
            job,
            self.batches.for_job(principal.tenant_id, job.id),
            self.jobs.events(principal.tenant_id, job.id),
        )

    def latest_for_exam(
        self, tenant_id: uuid.UUID, exam_id: uuid.UUID, extraction_type: str
    ) -> ExtractionJob | None:
        return self.jobs.latest_for(tenant_id, exam_id, extraction_type)

    def latest_detail(
        self, principal: Principal, exam_id: uuid.UUID, extraction_type: str
    ) -> tuple[ExtractionJob, list, list] | None:
        """The newest job for this exam, so a reload finds the work still running.

        The screen has no job id after a refresh, and the browser is not allowed
        to invent one: the engine answers with the persisted row instead.
        """

        job = self.latest_for_exam(principal.tenant_id, exam_id, extraction_type)
        if job is None:
            return None
        return (
            job,
            self.batches.for_job(principal.tenant_id, job.id),
            self.jobs.events(principal.tenant_id, job.id),
        )

    # -- steering --------------------------------------------------------
    def cancel(self, principal: Principal, job_id: uuid.UUID) -> ExtractionJob:
        ensure_exam_manager(principal)
        job = self.jobs.get(principal.tenant_id, job_id, for_update=True)
        if job is None:
            raise AppError(ErrorCode.NOT_FOUND, "Extraction job not found.")
        state = ExtractionJobState(job.state)
        if state in {ExtractionJobState.SUCCEEDED, ExtractionJobState.CANCELLED}:
            raise AppError(
                ErrorCode.CONFLICT,
                "This extraction has already finished; there is nothing to cancel.",
            )
        job.cancel_requested = True
        job.lease_owner = None
        job.lease_expires_at = None
        self.jobs.transition(
            job,
            ExtractionJobState.CANCELLED,
            detail={"reason": "cancelled by user", "previous_state": state.value},
            actor=f"user:{principal.user_id}",
        )
        self.audit.record(
            tenant_id=principal.tenant_id,
            action="extraction.cancelled",
            entity_type="extraction_job",
            entity_id=job.id,
            actor_type="USER",
            actor_id=principal.user_id,
            detail={"previous_state": state.value},
        )
        self.session.commit()
        return job

    def retry(self, principal: Principal, job_id: uuid.UUID) -> ExtractionJob:
        """Queue another attempt, keeping every batch that already succeeded."""

        ensure_exam_manager(principal)
        job = self.jobs.get(principal.tenant_id, job_id, for_update=True)
        if job is None:
            raise AppError(ErrorCode.NOT_FOUND, "Extraction job not found.")
        state = ExtractionJobState(job.state)
        if state not in {ExtractionJobState.FAILED, ExtractionJobState.RETRY_WAIT}:
            raise AppError(
                ErrorCode.CONFLICT,
                "Only a failed or waiting extraction can be retried.",
            )
        reset = self.batches.reset_failures(principal.tenant_id, job.id)
        job.attempts = 0
        job.max_attempts = self.settings.worker.max_attempts
        job.error_code = None
        job.error_message = None
        job.failure_class = None
        job.retryable = None
        job.retry_after = None
        job.lease_owner = None
        job.lease_expires_at = None
        job.finished_at = None
        job.cancel_requested = False
        self.jobs.transition(
            job,
            ExtractionJobState.VALIDATING,
            detail={
                "reason": "manual retry",
                "previous_state": state.value,
                "failed_batches_requeued": reset,
                "batches_reused": self.batches.succeeded_count(
                    principal.tenant_id, job.id
                ),
            },
            actor=f"user:{principal.user_id}",
        )
        self.audit.record(
            tenant_id=principal.tenant_id,
            action="extraction.retried",
            entity_type="extraction_job",
            entity_id=job.id,
            actor_type="USER",
            actor_id=principal.user_id,
            detail={"previous_state": state.value, "failed_batches_requeued": reset},
        )
        self.session.commit()
        return job


__all__ = [
    "BLUEPRINT",
    "CRITERIA",
    "PROMPT_IDS",
    "ExtractionJobService",
    "JobCreation",
    "stored_provider",
]
