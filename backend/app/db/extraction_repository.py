"""Durable reads and writes for extraction jobs and their batches.

The claim is the coordination point: ``FOR UPDATE SKIP LOCKED`` plus a lease means
two worker processes cannot run the same job, and a worker that dies stops
renewing, so its job becomes claimable again after the lease expires.  The
transition method is the only writer of ``state``, so an illegal move raises
instead of being stored.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import timedelta
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from ..core.ids import utcnow
from ..documents.extraction_states import (
    FINISHED_STATES,
    RUNNABLE_STATES,
    ExtractionBatchState,
    ExtractionJobState,
    ensure_transition,
    progress_for,
)
from .extraction_models import ExtractionBatch, ExtractionJob, ExtractionJobEvent


class ExtractionJobRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    # -- reads -----------------------------------------------------------
    def get(
        self,
        tenant_id: uuid.UUID,
        job_id: uuid.UUID,
        *,
        for_update: bool = False,
    ) -> ExtractionJob | None:
        statement = select(ExtractionJob).where(
            ExtractionJob.id == job_id,
            ExtractionJob.tenant_id == tenant_id,
        )
        if for_update:
            statement = statement.with_for_update()
        return self.session.scalar(statement)

    def find_by_idempotency(
        self, tenant_id: uuid.UUID, key: str
    ) -> ExtractionJob | None:
        return self.session.scalar(
            select(ExtractionJob).where(
                ExtractionJob.tenant_id == tenant_id,
                ExtractionJob.idempotency_key == key,
            )
        )

    def latest_for(
        self, tenant_id: uuid.UUID, exam_id: uuid.UUID, extraction_type: str
    ) -> ExtractionJob | None:
        return self.session.scalar(
            select(ExtractionJob)
            .where(
                ExtractionJob.tenant_id == tenant_id,
                ExtractionJob.exam_id == exam_id,
                ExtractionJob.extraction_type == extraction_type,
            )
            .order_by(ExtractionJob.created_at.desc())
            .limit(1)
        )

    def list_for_scheme(
        self, tenant_id: uuid.UUID, scheme_version_id: uuid.UUID, limit: int = 20
    ) -> list[ExtractionJob]:
        return list(
            self.session.scalars(
                select(ExtractionJob)
                .where(
                    ExtractionJob.tenant_id == tenant_id,
                    ExtractionJob.scheme_version_id == scheme_version_id,
                )
                .order_by(ExtractionJob.created_at.desc())
                .limit(limit)
            )
        )

    def events(self, tenant_id: uuid.UUID, job_id: uuid.UUID) -> list[ExtractionJobEvent]:
        return list(
            self.session.scalars(
                select(ExtractionJobEvent)
                .where(
                    ExtractionJobEvent.tenant_id == tenant_id,
                    ExtractionJobEvent.job_id == job_id,
                )
                .order_by(ExtractionJobEvent.created_at, ExtractionJobEvent.id)
            )
        )

    # -- writes ----------------------------------------------------------
    def add(self, job: ExtractionJob) -> ExtractionJob:
        self.session.add(job)
        self.session.flush()
        return job

    def add_event(
        self,
        job: ExtractionJob,
        *,
        from_state: str | None,
        to_state: str,
        detail: dict[str, Any] | None = None,
        actor: str = "system",
    ) -> ExtractionJobEvent:
        event = ExtractionJobEvent(
            tenant_id=job.tenant_id,
            job_id=job.id,
            from_state=from_state,
            to_state=to_state,
            detail=detail or {},
            actor=actor,
        )
        self.session.add(event)
        self.session.flush()
        return event

    def transition(
        self,
        job: ExtractionJob,
        target: ExtractionJobState,
        *,
        detail: dict[str, Any] | None = None,
        actor: str = "system",
    ) -> ExtractionJob:
        current = ExtractionJobState(job.state)
        ensure_transition(current, target)
        job.state = target.value
        job.progress = progress_for(target)
        if target in FINISHED_STATES or target is ExtractionJobState.RETRY_WAIT:
            job.finished_at = utcnow()
        elif job.started_at is None:
            job.started_at = utcnow()
        self.add_event(
            job,
            from_state=current.value,
            to_state=target.value,
            detail=detail,
            actor=actor,
        )
        self.session.flush()
        return job

    def claim_next(
        self, *, worker_id: str, lease_seconds: int
    ) -> ExtractionJob | None:
        """Claim one runnable, unleased job for this worker."""

        now = utcnow()
        runnable = [state.value for state in RUNNABLE_STATES]
        job = self.session.scalar(
            select(ExtractionJob)
            .where(
                ExtractionJob.state.in_(runnable),
                or_(
                    ExtractionJob.lease_expires_at.is_(None),
                    ExtractionJob.lease_expires_at < now,
                ),
                or_(
                    ExtractionJob.state != ExtractionJobState.RETRY_WAIT.value,
                    ExtractionJob.retry_after.is_(None),
                    ExtractionJob.retry_after <= now,
                ),
            )
            .order_by(ExtractionJob.created_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            self.session.rollback()
            return None
        if job.cancel_requested:
            self.transition(
                job,
                ExtractionJobState.CANCELLED,
                detail={"reason": "cancelled before execution"},
                actor="system",
            )
            self.session.commit()
            return None
        job.attempts += 1
        job.lease_owner = worker_id
        job.lease_expires_at = now + timedelta(seconds=lease_seconds)
        job.retry_after = None
        if job.started_at is None:
            job.started_at = now
        self.add_event(
            job,
            from_state=job.state,
            to_state=job.state,
            detail={"event": "lease_acquired", "worker": worker_id, "attempt": job.attempts},
            actor=f"worker:{worker_id}",
        )
        self.session.commit()
        return job

    def heartbeat(self, job_id: uuid.UUID, worker_id: str, lease_seconds: int) -> bool:
        result = self.session.execute(
            update(ExtractionJob)
            .where(
                ExtractionJob.id == job_id,
                ExtractionJob.lease_owner == worker_id,
            )
            .values(lease_expires_at=utcnow() + timedelta(seconds=lease_seconds))
        )
        self.session.commit()
        return bool(result.rowcount)

    def reap_expired(self, *, max_attempts: int) -> int:
        """Release jobs whose worker disappeared, or fail them at the budget."""

        now = utcnow()
        jobs = list(
            self.session.scalars(
                select(ExtractionJob)
                .where(
                    ExtractionJob.lease_owner.is_not(None),
                    ExtractionJob.lease_expires_at.is_not(None),
                    ExtractionJob.lease_expires_at < now,
                )
                .with_for_update(skip_locked=True)
            )
        )
        for job in jobs:
            previous = job.lease_owner
            job.lease_owner = None
            job.lease_expires_at = None
            if job.attempts >= min(job.max_attempts, max_attempts):
                self.transition(
                    job,
                    ExtractionJobState.FAILED,
                    detail={
                        "reason": "lease_expired",
                        "attempts": job.attempts,
                        "previous_worker": previous,
                    },
                    actor="system",
                )
                job.failure_class = job.failure_class or "WORKER_LOST"
                job.error_code = job.error_code or "LEASE_EXPIRED"
                job.error_message = (
                    job.error_message
                    or "The worker running this extraction stopped and its attempt "
                    "budget is exhausted. Retry to continue from the stored batches."
                )
                job.retryable = job.attempts < job.max_attempts
            else:
                self.add_event(
                    job,
                    from_state=job.state,
                    to_state=job.state,
                    detail={
                        "event": "lease_expired",
                        "attempts": job.attempts,
                        "previous_worker": previous,
                    },
                    actor="system",
                )
        self.session.commit()
        return len(jobs)


class ExtractionBatchRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def for_job(self, tenant_id: uuid.UUID, job_id: uuid.UUID) -> list[ExtractionBatch]:
        return list(
            self.session.scalars(
                select(ExtractionBatch)
                .where(
                    ExtractionBatch.tenant_id == tenant_id,
                    ExtractionBatch.job_id == job_id,
                )
                .order_by(ExtractionBatch.batch_number)
            )
        )

    def get(
        self, tenant_id: uuid.UUID, job_id: uuid.UUID, batch_number: int
    ) -> ExtractionBatch | None:
        return self.session.scalar(
            select(ExtractionBatch).where(
                ExtractionBatch.tenant_id == tenant_id,
                ExtractionBatch.job_id == job_id,
                ExtractionBatch.batch_number == batch_number,
            )
        )

    def plan_rows(
        self,
        job: ExtractionJob,
        batches: Iterable[Any],
        *,
        fingerprint: str,
        prompt_version: int | None,
        prompt_hash: str | None,
    ) -> list[ExtractionBatch]:
        """Create the row for every planned batch, keeping existing rows.

        An existing row is left exactly as it is: a ``SUCCEEDED`` one is the
        stored reading this resume intends to reuse, and rewriting it would
        discard paid work to no purpose.
        """

        existing = {row.batch_number: row for row in self.for_job(job.tenant_id, job.id)}
        rows: list[ExtractionBatch] = []
        for planned in batches:
            row = existing.get(planned.number)
            if row is None:
                row = ExtractionBatch(
                    tenant_id=job.tenant_id,
                    job_id=job.id,
                    batch_number=planned.number,
                    first_page=planned.first_page,
                    last_page=planned.last_page,
                    page_indexes=list(planned.page_indexes),
                    image_only_pages=list(planned.image_only_pages),
                    fingerprint=fingerprint,
                    state=ExtractionBatchState.PENDING.value,
                    attempts=0,
                    prompt_version=prompt_version,
                    prompt_hash=prompt_hash,
                )
                self.session.add(row)
            rows.append(row)
        self.session.flush()
        return rows

    def mark_running(
        self, row: ExtractionBatch, *, worker_id: str, lease_seconds: int
    ) -> None:
        row.state = ExtractionBatchState.RUNNING.value
        row.attempts += 1
        row.started_at = row.started_at or utcnow()
        row.lease_owner = worker_id
        row.lease_expires_at = utcnow() + timedelta(seconds=lease_seconds)
        row.error_code = None
        row.error_message = None
        self.session.commit()

    def store_success(
        self,
        row: ExtractionBatch,
        *,
        result: dict[str, Any],
        provider: Any,
    ) -> None:
        """Persist a batch's parsed reply and mark it successful atomically.

        The provider call has already been paid for at this point; writing the
        result and the state in one commit is what makes "SUCCEEDED" mean the
        reading is on disk, not that a socket once received bytes.
        """

        response = getattr(provider, "response", None)
        usage = getattr(response, "usage", None)
        row.result = result
        row.state = ExtractionBatchState.SUCCEEDED.value
        row.validation_status = "STORED"
        row.finished_at = utcnow()
        row.duration_ms = getattr(response, "latency_ms", None)
        row.model = getattr(response, "model", None)
        row.provider_request_id = getattr(response, "provider_request_id", None)
        row.usage_id = getattr(provider, "usage_id", None)
        row.pool_id = getattr(provider, "pool_id", None)
        prompt = getattr(provider, "prompt", None)
        if prompt is not None:
            row.prompt_version = getattr(prompt, "version", None)
            row.prompt_hash = getattr(prompt, "content_hash", None)
        if usage is not None:
            row.input_tokens = getattr(usage, "input_tokens", None)
            row.output_tokens = getattr(usage, "output_tokens", None)
        row.lease_owner = None
        row.lease_expires_at = None
        self.session.commit()

    def mark_failure(
        self, row: ExtractionBatch, *, code: str | None, message: str
    ) -> None:
        row.state = ExtractionBatchState.FAILED.value
        row.error_code = code
        row.error_message = message[:2000]
        row.finished_at = utcnow()
        row.lease_owner = None
        row.lease_expires_at = None
        self.session.commit()

    def reset_failures(self, tenant_id: uuid.UUID, job_id: uuid.UUID) -> int:
        """Return failed batches to PENDING so a retry re-reads only those."""

        rows = [
            row
            for row in self.for_job(tenant_id, job_id)
            if row.state == ExtractionBatchState.FAILED.value
        ]
        for row in rows:
            row.state = ExtractionBatchState.PENDING.value
        self.session.flush()
        return len(rows)

    def succeeded_count(self, tenant_id: uuid.UUID, job_id: uuid.UUID) -> int:
        return len(
            [
                row
                for row in self.for_job(tenant_id, job_id)
                if row.state == ExtractionBatchState.SUCCEEDED.value and row.result
            ]
        )


__all__ = ["ExtractionBatchRepository", "ExtractionJobRepository"]
