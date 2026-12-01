"""Pydantic contracts for the assignment control centre.

The shapes are deliberately narrow per tab: the overview carries counts, the
submission list carries one row per student, and the results list carries totals.
No endpoint returns "the assignment with everything", because that response would
grow with the class and every tab would pay for it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from .api import AssignmentRead

AssignmentStatus = Literal["DRAFT", "PUBLISHED", "CLOSED", "ARCHIVED"]
LifecycleAction = Literal["PUBLISH", "CLOSE", "REOPEN", "ARCHIVE", "UNARCHIVE"]
RemarkPolicy = Literal["NEW_ONLY", "CHANGED", "ALL_ELIGIBLE"]


class AssignmentMetrics(BaseModel):
    """Counts read from stored rows.

    ``None`` means the engine cannot answer from its data — an assignment with no
    Classroom class has no roster — and is rendered as "not available", never as
    a zero.
    """

    roster_students: int | None = None
    submitted: int = 0
    missing: int | None = None
    corrected: int = 0
    processing: int = 0
    awaiting_review: int = 0
    failed: int = 0
    not_queued: int = 0


class MarkSchemeState(BaseModel):
    scheme_version_id: UUID | None = None
    version: int | None = None
    status: str | None = None
    criteria_approved_at: datetime | None = None
    ready: bool = False
    reason: str | None = None
    problems: list[str] = Field(default_factory=list)


class AutomationState(BaseModel):
    configured: bool = False
    event_driven: bool = False
    schedule_minutes: int = 0
    remark_policy: RemarkPolicy = "NEW_ONLY"
    paused_at: datetime | None = None
    paused_by: UUID | None = None
    enabled: bool = False
    ready: bool = False
    next_check_at: datetime | None = None
    due_now: bool = False
    last_check_at: datetime | None = None
    last_check_trigger: str | None = None
    last_check_outcome: str | None = None
    last_check_eligible: int | None = None
    last_check_queued: int | None = None
    last_check_existing: int | None = None


class AssignmentPermissions(BaseModel):
    can_manage: bool
    can_review: bool
    can_release_grades: bool


class AssignmentOverview(BaseModel):
    assignment: AssignmentRead
    metrics: AssignmentMetrics
    mark_scheme: MarkSchemeState
    automation: AutomationState
    permissions: AssignmentPermissions
    warnings: list[str] = Field(default_factory=list)
    latest_activity: list[AssignmentActivityEvent] = Field(default_factory=list)


class AssignmentSummary(BaseModel):
    assignment: AssignmentRead
    metrics: AssignmentMetrics
    mark_scheme: MarkSchemeState
    automation: AutomationState
    warnings: list[str] = Field(default_factory=list)


class AssignmentListPage(BaseModel):
    items: list[AssignmentSummary]
    limit: int
    offset: int
    has_more: bool


class AssignmentConfigurationUpdate(BaseModel):
    """Only the fields a teacher may change on a live assignment.

    The exam, blueprint and mark scheme are not here on purpose: they are the
    marking contract, and changing them under existing results is not an edit but
    a new version.  The class is not here either; moving an assignment would move
    its submissions and results into another class's visibility.
    """

    name: str | None = Field(default=None, min_length=1, max_length=300)
    instructions: str | None = Field(default=None, max_length=20000)
    due_date: datetime | None = None
    review_mode: Literal["ECONOMY", "BALANCED", "ACCURACY"] | None = None
    completion_threshold: float | None = Field(default=None, ge=0.0, le=1.0)


class LifecycleRequest(BaseModel):
    action: LifecycleAction
    reason: str | None = Field(default=None, max_length=2000)


class AutomationUpdate(BaseModel):
    event_driven: bool | None = None
    schedule_minutes: int | None = None
    remark_policy: RemarkPolicy | None = None


class SchemeAttachment(BaseModel):
    """Point the assignment at an approved scheme version.

    This is the one way a new approved scheme reaches marking: attaching is an
    explicit, audited act, and jobs already created keep the version they used.
    """

    scheme_version_id: UUID


class ReconcileReport(BaseModel):
    outcome: Literal["OK", "SKIPPED", "FAILED"]
    reason: str | None = None
    checked_at: datetime
    eligible: int = 0
    queued: int = 0
    existing: int = 0
    blocked: list[dict[str, str]] = Field(default_factory=list)
    queued_job_ids: list[UUID] = Field(default_factory=list)


class SubmissionRow(BaseModel):
    submission_id: UUID
    student_ref: str
    submitted_at: datetime
    status: str
    late: bool | None = None
    job_id: UUID | None = None
    job_state: str | None = None
    job_attempts: int = 0
    last_attempt_at: datetime | None = None
    total_awarded: int | None = None
    total_max: int | None = None
    awaiting_review: int = 0
    failure: str | None = None


class SubmissionPage(BaseModel):
    items: list[SubmissionRow]
    limit: int
    offset: int
    has_more: bool
    due_date: datetime | None = None


#: What a stored run can say about a submission.  ``AWAITING_REVIEW`` means no
#: question has a decision yet; it is not a score of zero.
ResultState = Literal[
    "FULLY_MARKED", "PARTIALLY_MARKED", "AWAITING_REVIEW", "NOT_SCORED", "FAILED"
]


class ResultRow(BaseModel):
    """One submission's outcome, split into decided and undecided marks.

    ``total_awarded`` sums decided questions only, so a run whose awards are all
    withheld for review reports ``None`` rather than the marks it proposed.
    ``total_max`` is the assignment's possible total and is never the denominator
    of a provisional percentage: that role belongs to ``decided_max``, the marks
    among questions that actually carry a decision.
    """

    submission_id: UUID
    student_ref: str
    job_id: UUID
    job_state: str
    total_awarded: int | None = None
    total_max: int = 0
    decided_max: int = 0
    percentage: float | None = None
    decided: int = 0
    undecided: int = 0
    awaiting_review: int = 0
    reviewed: int = 0
    questions: int = 0
    state: ResultState = "NOT_SCORED"


class AssignmentResults(BaseModel):
    items: list[ResultRow]
    limit: int
    offset: int
    has_more: bool
    released_at: datetime | None = None
    awaiting_review: int = 0
    failed: int = 0


class GradeReleaseRequest(BaseModel):
    released: bool
    reason: str | None = Field(default=None, max_length=2000)


class AssignmentActivityEvent(BaseModel):
    id: UUID
    created_at: datetime
    action: str
    entity_type: str
    entity_id: str
    actor_type: str
    actor_label: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict)


class AssignmentActivityPage(BaseModel):
    items: list[AssignmentActivityEvent]
    limit: int
    offset: int
    has_more: bool


class AssignmentReviewItem(BaseModel):
    """One decision a person still has to make, with its reasons.

    Only genuinely unresolved decisions appear here.  The award shown is the
    engine's provisional award, which is not part of any accepted total until
    this decision is resolved.
    """

    model_config = ConfigDict(from_attributes=True)

    submission_id: UUID
    student_ref: str
    job_id: UUID
    question_id: str
    max_marks: int
    awarded_marks: int
    confidence: float | None = None
    review_required: bool
    student_answer: str | None = None
    working_summary: str | None = None
    #: Why this decision is withheld: the row's own recorded reasons and the
    #: confidence rule, never a paper-wide verdict.
    reasons: list[str] = Field(default_factory=list)
    #: ``HUMAN_REVIEW`` or ``TECHNICAL_FAILURE`` — the work to be done differs.
    classification: str | None = None
    #: The engine's award, kept apart from an accepted mark.
    provisional_awarded_marks: int | None = None


class AssignmentReviewPage(BaseModel):
    items: list[AssignmentReviewItem]
    total: int
