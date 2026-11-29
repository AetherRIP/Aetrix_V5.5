"""The API contract for durable extraction jobs.

A job is created by a POST that returns immediately, and it is read by a GET that
only reads: polling can never trigger another provider request.  Times are
serialised as ISO strings because the review screen renders them directly and an
absent timestamp is a real state (the job has not started, or has not finished).
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from .blueprint import BlueprintRead


class ExtractionJobBatchRead(BaseModel):
    """One stored batch request: what it read and what came back."""

    number: int
    first_page: int
    last_page: int
    pages: list[int] = Field(default_factory=list)
    image_only_pages: list[int] = Field(default_factory=list)
    state: str
    attempts: int
    model: str | None = None
    pool_id: str | None = None
    provider_request_id: str | None = None
    usage_id: UUID | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    duration_ms: int | None = None
    prompt_version: int | None = None
    prompt_hash: str | None = None
    validation_status: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    error_code: str | None = None
    error: str | None = None


class ExtractionJobEventRead(BaseModel):
    from_state: str | None
    to_state: str
    detail: dict[str, Any] = Field(default_factory=dict)
    actor: str
    created_at: str


class ExtractionJobRead(BaseModel):
    """The job's persisted stage, progress and outcome."""

    id: UUID
    extraction_type: str
    state: str
    progress: float
    exam_id: UUID
    scheme_version_id: UUID
    blueprint_version_id: UUID | None = None
    source_document_id: UUID | None = None
    source_document_hash: str | None = None
    fingerprint: str
    prompt_id: str | None = None
    prompt_version: int | None = None
    prompt_hash: str | None = None
    model: str | None = None
    plan: dict[str, Any] = Field(default_factory=dict)
    batch_count: int
    completed_batches: int
    attempts: int
    max_attempts: int
    error_code: str | None = None
    error_message: str | None = None
    failure_class: str | None = None
    retryable: bool | None = None
    retry_after: str | None = None
    cancel_requested: bool = False
    result_blueprint_version_id: UUID | None = None
    result_summary: dict[str, Any] = Field(default_factory=dict)
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    updated_at: str | None = None


class ExtractionJobDetailRead(ExtractionJobRead):
    batches: list[ExtractionJobBatchRead] = Field(default_factory=list)
    events: list[ExtractionJobEventRead] = Field(default_factory=list)


class ExtractionJobAccepted(BaseModel):
    """What a start request returns: the job to poll, and whether it is new."""

    model_config = ConfigDict(from_attributes=True)

    job: ExtractionJobRead
    created: bool
    status: str = "ACCEPTED"


class BlueprintReviewRead(BaseModel):
    """The draft beside the approved version, and what differs.

    Both are returned deliberately: the review screen must show the extracted
    draft *and* the structure marking currently uses, and a difference the server
    computed is not something the browser has to infer.
    """

    draft: BlueprintRead | None = None
    approved: BlueprintRead | None = None
    differences: dict[str, Any] = Field(default_factory=dict)


class BlueprintApprovalRequest(BaseModel):
    """The reviewer's confirmation; a reason is recorded when one is given."""

    reason: str = Field(default="", max_length=2000)


class ExtractionJobCreate(BaseModel):
    """An optional client key, so a double click collapses onto one job."""

    idempotency_key: str | None = Field(default=None, max_length=200)
