"""API contracts for the Phase 1 endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class WorkspaceRead(BaseModel):
    id: UUID
    name: str
    slug: str
    role: str
    is_demo: bool


class ExamCreate(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    board: str | None = Field(default=None, max_length=80)
    paper_code: str | None = Field(default=None, max_length=80)


class ExamRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    title: str
    board: str | None
    paper_code: str | None
    created_at: datetime


class AssignmentCreate(BaseModel):
    exam_id: UUID
    blueprint_version_id: UUID
    scheme_version_id: UUID
    name: str = Field(min_length=1, max_length=300)
    #: The Classroom course the assignment belongs to.  The HTTP route requires
    #: it; only the engine's own manual-correction flow may create an assignment
    #: without a class, and it passes that intent explicitly.
    course_id: str | None = Field(default=None, min_length=1, max_length=200)
    completion_threshold: float = Field(default=0.8, ge=0.0, le=1.0)
    review_mode: str = Field(default="BALANCED", pattern="^(ECONOMY|BALANCED|ACCURACY)$")
    #: A teacher may create the assignment as a draft: it holds its paper and mark
    #: scheme but refuses every correction job until it is published.  The paper
    #: still has to be ready, so a draft is never an assignment that cannot mark.
    status: Literal["DRAFT", "PUBLISHED"] = "PUBLISHED"


class AssignmentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    exam_id: UUID
    blueprint_version_id: UUID | None
    scheme_version_id: UUID | None
    name: str
    completion_threshold: float
    review_mode: str
    classroom_allocation_id: UUID | None = None
    course_id: str | None = None
    class_name: str | None = None
    created_at: datetime
    #: Lifecycle (migration 0052).  Defaults keep older clients readable.
    status: str = "PUBLISHED"
    instructions: str | None = None
    due_date: datetime | None = None
    published_at: datetime | None = None
    closed_at: datetime | None = None
    archived_at: datetime | None = None
    results_released_at: datetime | None = None


class SubmissionCreate(BaseModel):
    assignment_id: UUID
    student_ref: str = Field(min_length=1, max_length=120)
    content_hash: str = Field(min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")


class SubmissionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    assignment_id: UUID
    student_ref: str
    status: str
    content_hash: str
    created_at: datetime


class CorrectionCreate(BaseModel):
    assignment_id: UUID
    submission_id: UUID
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=200)
    #: How this paper is corrected.  ``None`` uses the deployment's configured
    #: mode; a value here fixes it on the job, and the worker executes exactly
    #: that mode on every attempt and after every recovery.  The three values
    #: select genuinely different execution paths, not a label on one path.
    marking_mode: Literal["PER_QUESTION", "WHOLE_PAPER", "PARALLEL"] | None = None

    @field_validator("idempotency_key")
    @classmethod
    def _key_shape(cls, value: str | None) -> str | None:
        if value is not None:
            value = value.strip()
            if len(value) < 8:
                raise ValueError("idempotency_key must be at least 8 characters")
        return value


class RecoveryRequest(BaseModel):
    """A teacher's reason for re-marking a refused run."""

    reason: str = Field(min_length=5, max_length=2000)
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=200)

    @field_validator("reason")
    @classmethod
    def _reason_shape(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 5:
            raise ValueError("re-marking a paper needs a stated reason")
        return value


class JobEventRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    event_seq: int
    from_state: str | None
    to_state: str
    detail: dict[str, Any]
    actor: str
    created_at: datetime


class JobRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    assignment_id: UUID
    submission_id: UUID
    blueprint_version_id: UUID
    scheme_version_id: UUID
    state: str
    progress: float
    attempts: int
    max_attempts: int
    cancel_requested: bool
    error_code: str | None
    error_message: str | None
    retryable: bool | None
    resume_state: str | None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    record_version: int
    #: Provenance.  ``result_source == AUTOMATED_REFUSED`` means this run is
    #: evidence rather than the submission's result.
    engine_name: str | None = None
    engine_version: str | None = None
    result_source: str | None = None
    recovery_of_job_id: UUID | None = None
    requested_engine_name: str | None = None
    #: The mode this paper was first marked in (``WHOLE_PAPER``,
    #: ``PER_QUESTION`` or ``PARALLEL``); null until marking starts.
    marking_mode: str | None = None
    #: How thoroughly the stored decisions were verified.  Independent of the
    #: job state: a completed paper is normally only partially verified because
    #: the expensive checks are sampled.
    verification_status: str | None = None
    #: The primary model this job was *assigned* to, written once before its
    #: first paid request.  A fallback may answer instead and is recorded in
    #: ``model_attempts``; a fallback never rewrites the assignment, so the two
    #: facts stay separable.
    primary_model: str | None = None


class JobSubmissionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    assignment_id: UUID
    student_ref: str
    status: str
    content_hash: str
    created_at: datetime


class JobDocumentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    kind: str
    original_filename: str
    sha256: str
    mime_type: str
    size_bytes: int
    page_count: int
    status: str
    ordering_status: str
    mapping_status: str
    error_code: str | None
    processed_at: datetime | None
    created_at: datetime


class JobProviderCallRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    provider: str
    model: str
    purpose: str
    success: bool
    http_status: int | None
    latency_ms: int | None
    input_tokens: int | None
    output_tokens: int | None
    error_class: str | None
    provider_message: str | None
    created_at: datetime


class JobReviewDecisionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    question_id: str
    requested_reason: str
    mode: str
    outcome: str | None
    decided_by: str | None
    decided_at: datetime | None
    created_at: datetime


class JobModelAttemptRead(BaseModel):
    """One marking attempt for a job, in the order it was made.

    ``group`` is the marking tier the model belongs to, read from the verified
    registry rather than stored twice: ``PRIMARY`` (assignable), ``SECONDARY``
    (last resort of the route) or ``UNKNOWN`` for a row written before the route
    existed.  A failed attempt is reported as a failure; nothing here claims a
    paper was marked.
    """

    model: str
    group: str
    #: Masked identifier of the Aetrix pool that issued the request. Never a key.
    credential_ref: str | None = None
    role: str | None = None
    chain_position: int | None = None
    attempt_index: int | None = None
    success: bool
    routing_decision: str | None = None
    error_category: str | None = None
    provider_code: str | None = None
    http_status: int | None = None
    latency_ms: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None
    created_at: datetime


class JobDetailRead(JobRead):
    events: list[JobEventRead] = Field(default_factory=list)
    submission: JobSubmissionRead | None = None
    assignment_name: str | None = None
    documents: list[JobDocumentRead] = Field(default_factory=list)
    provider_call: JobProviderCallRead | None = None
    review_decisions: list[JobReviewDecisionRead] = Field(default_factory=list)
    review_reasons: list[str] = Field(default_factory=list)
    #: Every marking attempt recorded for this job, including fallbacks.
    model_attempts: list[JobModelAttemptRead] = Field(default_factory=list)
    #: Outbound provider requests this job actually made, grouped by purpose and
    #: model.  Counts come from the append-only ledger; a verification task that
    #: reused a stored reading is not a request and never appears here.
    spending: dict[str, Any] = Field(default_factory=dict)
    #: The durable request allowances: one for marking and one for verification,
    #: with what was reserved, what remains, and the models and pools involved.
    operations: list[dict[str, Any]] = Field(default_factory=list)


class ProviderHealthRead(BaseModel):
    id: UUID
    account_label: str
    key_fingerprint: str
    health: str
    cooldown_until: datetime | None
    last_success_at: datetime | None
    last_error: str | None


class UsageSummaryRead(BaseModel):
    tenant_id: UUID
    requests: int
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    cost_usd: float
    #: Only the three monitored models appear here.
    by_model: dict[str, int]
    #: Recorded requests whose model is outside the monitored view.  Reported so
    #: the filtered breakdown can be reconciled with ``requests``, which stays
    #: the ledger's real total.
    excluded_requests: int = 0


class HealthRead(BaseModel):
    status: str
    service: str
    version: str
    #: Release provenance, present only for a build that shipped its metadata.
    #: Nullable on purpose: an engine with no metadata file must say so rather
    #: than repeat a commit id it cannot verify.
    commit: str | None = None
    release: str | None = None
    built_at: str | None = None
    migration_head: str | None = None


class ReadinessRead(BaseModel):
    status: str
    database: str
    detail: str | None = None
    #: The revision ``alembic_version`` actually holds, read from the database.
    migration_head: str | None = None
    #: Whether that revision is the one the running release expects.  Null when
    #: the release shipped no metadata, so nothing is claimed either way.
    migrations_current: bool | None = None
