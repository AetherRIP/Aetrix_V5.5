"""Render stored extraction rows as the API's read shapes.

Kept next to the job code rather than in the route module so the assignment
screen's contract and the worker's persisted state cannot drift: every value here
is read from a row, and nothing is computed that the row does not hold.
"""

from __future__ import annotations

from typing import Any

from ..db.extraction_models import ExtractionBatch, ExtractionJob, ExtractionJobEvent
from ..schemas.extraction import (
    ExtractionJobBatchRead,
    ExtractionJobDetailRead,
    ExtractionJobEventRead,
    ExtractionJobRead,
)


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def job_read(job: ExtractionJob) -> ExtractionJobRead:
    return ExtractionJobRead(
        id=job.id,
        extraction_type=job.extraction_type,
        state=job.state,
        progress=job.progress,
        exam_id=job.exam_id,
        scheme_version_id=job.scheme_version_id,
        blueprint_version_id=job.blueprint_version_id,
        source_document_id=job.source_document_id,
        source_document_hash=job.source_document_hash,
        fingerprint=job.fingerprint,
        prompt_id=job.prompt_id,
        prompt_version=job.prompt_version,
        prompt_hash=job.prompt_hash,
        model=job.model,
        plan=dict(job.plan or {}),
        batch_count=job.batch_count,
        completed_batches=job.completed_batches,
        attempts=job.attempts,
        max_attempts=job.max_attempts,
        error_code=job.error_code,
        error_message=job.error_message,
        failure_class=job.failure_class,
        retryable=job.retryable,
        retry_after=_iso(job.retry_after),
        cancel_requested=bool(job.cancel_requested),
        result_blueprint_version_id=job.result_blueprint_version_id,
        result_summary=dict(job.result_summary or {}),
        created_at=_iso(job.created_at) or "",
        started_at=_iso(job.started_at),
        finished_at=_iso(job.finished_at),
        updated_at=_iso(job.updated_at),
    )


def batch_read(batch: ExtractionBatch) -> ExtractionJobBatchRead:
    return ExtractionJobBatchRead(
        number=batch.batch_number,
        first_page=batch.first_page,
        last_page=batch.last_page,
        pages=list(batch.page_indexes or []),
        image_only_pages=list(batch.image_only_pages or []),
        state=batch.state,
        attempts=batch.attempts,
        model=batch.model,
        pool_id=batch.pool_id,
        provider_request_id=batch.provider_request_id,
        usage_id=batch.usage_id,
        input_tokens=batch.input_tokens,
        output_tokens=batch.output_tokens,
        duration_ms=batch.duration_ms,
        prompt_version=batch.prompt_version,
        prompt_hash=batch.prompt_hash,
        validation_status=batch.validation_status,
        started_at=_iso(batch.started_at),
        finished_at=_iso(batch.finished_at),
        error_code=batch.error_code,
        error=batch.error_message,
    )


def event_read(event: ExtractionJobEvent) -> ExtractionJobEventRead:
    return ExtractionJobEventRead(
        from_state=event.from_state,
        to_state=event.to_state,
        detail=dict(event.detail or {}),
        actor=event.actor,
        created_at=_iso(event.created_at) or "",
    )


def job_detail(
    job: ExtractionJob, batches: list[ExtractionBatch], events: list[ExtractionJobEvent]
) -> ExtractionJobDetailRead:
    base = job_read(job)
    return ExtractionJobDetailRead(
        **base.model_dump(),
        batches=[batch_read(batch) for batch in batches],
        events=[event_read(event) for event in events],
    )


__all__ = ["batch_read", "event_read", "job_detail", "job_read"]
