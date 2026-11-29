"""Durable extraction-job and per-batch state.

A scheme extraction is a paid, multi-request operation that can outlive an HTTP
request, a browser tab and a process.  These three tables are what makes that
survivable:

* ``extraction_jobs`` — the request, its stage, its lease and its outcome;
* ``extraction_batches`` — one row per provider request, carrying the pages it
  reads and, once it succeeds, the parsed reply itself.  A successful row is the
  reason a resumed extraction does not pay for the same pages twice;
* ``extraction_job_events`` — the append-only transition log, so a reviewer can
  see what happened rather than being told a state.

The batch's ``fingerprint`` is the safe-reuse key: document hash, page selection,
extraction type, planning configuration, prompt version/hash and model.  A row
may only be reused when all of those still match, so a new scheme uploaded under
an old filename can never inherit an old reading.

No secret is stored here.  ``pool_id`` is the fleet's own pool identifier; the
API key it leases never leaves the credential service.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..documents.extraction_states import ExtractionBatchState, ExtractionJobState
from .base import Base, TenantScoped, TimestampMixin, UUIDPrimaryKey

EXTRACTION_JOB_STATES_SQL = ", ".join(f"'{state.value}'" for state in ExtractionJobState)
EXTRACTION_BATCH_STATES_SQL = ", ".join(f"'{state.value}'" for state in ExtractionBatchState)


class ExtractionJob(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    """One requested extraction of one document, durable across processes."""

    __tablename__ = "extraction_jobs"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "idempotency_key", name="uq_extraction_job_idempotency"
        ),
        CheckConstraint(f"state IN ({EXTRACTION_JOB_STATES_SQL})", name="state"),
        CheckConstraint(
            "extraction_type IN ('BLUEPRINT','CRITERIA')", name="extraction_type"
        ),
        CheckConstraint("progress >= 0.0 AND progress <= 1.0", name="progress_range"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        Index("ix_extraction_jobs_state_created", "state", "created_at"),
        Index("ix_extraction_jobs_lease", "lease_expires_at"),
        Index("ix_extraction_jobs_exam", "exam_id", "created_at"),
        Index("ix_extraction_jobs_scheme", "scheme_version_id"),
    )

    exam_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("exams.id", ondelete="CASCADE"), nullable=False
    )
    #: The scheme version whose uploaded document is being read.  It is the same
    #: column for both extraction types: criteria transcription reads the same
    #: document a blueprint reading did.
    scheme_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("mark_scheme_versions.id", ondelete="CASCADE"), nullable=False
    )
    #: The blueprint version criteria are transcribed *against*.  Null for a
    #: blueprint extraction, which produces one instead of consuming one.
    blueprint_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("exam_blueprint_versions.id", ondelete="SET NULL"), nullable=True
    )
    extraction_type: Mapped[str] = mapped_column(String(20), nullable=False)
    state: Mapped[str] = mapped_column(
        String(30), nullable=False, default=ExtractionJobState.QUEUED.value
    )
    progress: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)

    #: Provenance only, and deliberately not a foreign key: ``mark_schemes``
    #: already reaches ``documents`` without one (see ``MarkScheme.document_id``),
    #: and a second edge here would create the same creation cycle.
    source_document_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True))
    source_document_hash: Mapped[str | None] = mapped_column(String(64))
    #: The identity of the *work*, not of the row: document hash, extraction type,
    #: planning configuration, prompt version/hash, model and — for criteria — the
    #: exact blueprint version read.  A stored batch is reusable only under it.
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False)

    prompt_id: Mapped[str | None] = mapped_column(String(80))
    prompt_version: Mapped[int | None] = mapped_column(Integer)
    prompt_hash: Mapped[str | None] = mapped_column(String(64))
    model: Mapped[str | None] = mapped_column(String(120))

    #: The page plan as stored when PLANNING completed: total pages, per-batch
    #: page lists and image-only pages.  Kept so a poll can describe the work
    #: without re-reading and re-encoding the document.
    plan: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    batch_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completed_batches: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    error_code: Mapped[str | None] = mapped_column(String(80))
    error_message: Mapped[str | None] = mapped_column(Text)
    #: ``PROVIDER`` (worth another attempt), ``VALIDATION`` (a person must act),
    #: ``PLANNING`` (the document cannot be split), ``CANCELLED``.
    failure_class: Mapped[str | None] = mapped_column(String(40))
    retryable: Mapped[bool | None] = mapped_column(Boolean)

    lease_owner: Mapped[str | None] = mapped_column(String(120))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: When RETRY_WAIT may be claimed again.  Null outside that state.
    retry_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    result_blueprint_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("exam_blueprint_versions.id", ondelete="SET NULL"), nullable=True
    )
    #: What the finished job produced: questions, marks, criteria rows, coverage.
    #: Small and derived — the structures themselves live where they always did.
    result_summary: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )

    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    cancel_requested: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ExtractionBatch(UUIDPrimaryKey, TenantScoped, Base):
    """One provider request within a job, and its durable result."""

    __tablename__ = "extraction_batches"
    __table_args__ = (
        UniqueConstraint("job_id", "batch_number", name="uq_extraction_batch_number"),
        CheckConstraint(f"state IN ({EXTRACTION_BATCH_STATES_SQL})", name="state"),
        CheckConstraint("batch_number >= 1", name="batch_number_positive"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        Index("ix_extraction_batches_job", "job_id", "batch_number"),
        Index("ix_extraction_batches_state", "job_id", "state"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("extraction_jobs.id", ondelete="CASCADE"), nullable=False
    )
    batch_number: Mapped[int] = mapped_column(Integer, nullable=False)
    first_page: Mapped[int] = mapped_column(Integer, nullable=False)
    last_page: Mapped[int] = mapped_column(Integer, nullable=False)
    #: The document's own page numbers, never positions inside the request.
    page_indexes: Mapped[list[int]] = mapped_column(JSON, nullable=False, default=list)
    image_only_pages: Mapped[list[int]] = mapped_column(JSON, nullable=False, default=list)
    #: The inputs that produced this row.  Reuse requires an exact match.
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)

    state: Mapped[str] = mapped_column(
        String(20), nullable=False, default=ExtractionBatchState.PENDING.value
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    prompt_version: Mapped[int | None] = mapped_column(Integer)
    prompt_hash: Mapped[str | None] = mapped_column(String(64))
    model: Mapped[str | None] = mapped_column(String(120))
    #: The fleet pool that was charged, by its own identifier.
    pool_id: Mapped[str | None] = mapped_column(String(80))
    provider_request_id: Mapped[str | None] = mapped_column(String(120))
    usage_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True))
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    duration_ms: Mapped[int | None] = mapped_column(Integer)

    #: A batch is marked SUCCEEDED in the same transaction that stores its
    #: parsed reply, so "succeeded with no result" cannot be observed.
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    validation_status: Mapped[str | None] = mapped_column(String(20))
    error_code: Mapped[str | None] = mapped_column(String(80))
    error_message: Mapped[str | None] = mapped_column(Text)

    lease_owner: Mapped[str | None] = mapped_column(String(120))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class ExtractionJobEvent(UUIDPrimaryKey, TenantScoped, Base):
    """One persisted state transition of an extraction job."""

    __tablename__ = "extraction_job_events"
    __table_args__ = (
        Index("ix_extraction_job_events_job", "job_id", "created_at"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("extraction_jobs.id", ondelete="CASCADE"), nullable=False
    )
    from_state: Mapped[str | None] = mapped_column(String(30))
    to_state: Mapped[str] = mapped_column(String(30), nullable=False)
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    actor: Mapped[str] = mapped_column(String(120), nullable=False, default="system")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


__all__ = ["ExtractionBatch", "ExtractionJob", "ExtractionJobEvent"]
