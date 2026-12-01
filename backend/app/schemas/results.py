"""Question results, review decisions and approval contracts."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class CriterionResultRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    code: str
    awarded: bool
    reason: str | None
    evidence: list[dict[str, Any]]


class EvidenceRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    kind: str
    quote: str | None
    page_id: UUID | None
    bbox: dict[str, Any] | None


class VerificationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    question_id: str
    kind: str
    status: str
    detail: dict[str, Any]


class ReviewDecisionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    question_id: str
    requested_reason: str
    outcome: str | None
    first_award: int | None
    second_award: int | None
    decided_by: str | None
    decided_at: datetime | None


class QuestionResultRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    question_id: str
    max_marks: int
    awarded_marks: int
    status: str
    student_answer: str | None
    working_summary: str | None
    confidence: float | None
    review_required: bool
    #: The engine's explicit claim about this question.  ``None`` only for rows
    #: written before the column existed; readers fall back to ``status``.
    processing_state: str | None = None
    #: The model's own award and the mark that was actually stored, so a
    #: normalisation or a teacher's change is visible instead of silent.
    raw_awarded_marks: int | None = None
    normalised_awarded_marks: int | None = None
    normalisation_anomaly: str | None = None
    scheme_concerns: list[dict[str, Any]]
    criteria: list[CriterionResultRead] = Field(default_factory=list)
    evidence: list[EvidenceRead] = Field(default_factory=list)
    #: The question's derived verification state (required, verified, missing,
    #: contradicted and unverifiable checks), computed from stored verdicts.
    verification: dict[str, Any] | None = None
    #: This decision's own acceptance outcome: ``ACCEPTED``, ``HUMAN_REVIEW``,
    #: ``TECHNICAL_FAILURE`` or ``NOT_PROCESSED``, with the reasons and the
    #: threshold it was judged against.  Computed from this row's stored
    #: confidence and concerns, so one question's verdict never describes another.
    acceptance: dict[str, Any] | None = None


class ResultTotals(BaseModel):
    """Totals over accepted questions only, and what the rest of the paper is.

    ``awarded`` and ``total`` describe the questions the engine actually
    decided and may present.  A withheld question has no accepted mark, so it
    contributes to neither side of that fraction.  Its provisional award is
    never added to ``awarded``; the reason it is withheld is counted in
    ``human_review`` or ``technical_failure``, and the marks it could still earn
    are stated as ``withheld_marks``.

    ``paper_hold`` is about the submission, not about any answer: when it is set
    the result may not be released even if every decision was accepted.
    """

    awarded: int
    total: int
    questions: int
    decided: int
    undecided: int
    scoreable: int
    complete: bool
    unanswered: int
    review_required: int
    approved: bool
    state: str
    #: The accepted decisions: ``decided`` under the name the report uses.
    accepted: int = 0
    #: Decisions withheld for a person to judge, and for the engine to repair.
    human_review: int = 0
    technical_failure: int = 0
    #: Questions with no decision at all, distinct from an accepted zero.
    not_processed: int = 0
    #: Maximum marks still available to the withheld decisions.
    withheld_marks: int = 0
    technical_marks: int = 0
    #: A paper-level hold: why the whole result is withheld, if it is.
    paper_hold: str | None = None
    paper_hold_reason: str | None = None


class JobResultsRead(BaseModel):
    job_id: UUID
    submission_id: UUID
    assignment_id: UUID
    student_ref: str
    job_state: str
    #: How thoroughly the stored decisions were verified.  Completion and
    #: verification are separate: ``COMPLETED`` does not imply ``FULLY_VERIFIED``.
    verification_status: str | None = None
    #: What produced these marks.  ``AUTOMATED_REFUSED`` means this run was not
    #: presented; a direct job read still says so.
    result_source: str | None = None
    #: What the independent second marking stage did, in the engine's own words
    #: (``COMPLETED``, ``DISABLED``, ``NOT_REQUIRED``, ``UNAVAILABLE``).  A
    #: reader must not infer "the stage was never configured" from the absence of
    #: verdicts: an enabled stage can have had no eligible question, and the
    #: difference matters to whoever is repairing the run.
    double_check_status: str | None = None
    #: A newer run was refused by the result guard and is deliberately not shown.
    refused_newer_job_id: UUID | None = None
    #: A paper-level hold, repeated here so a reader does not have to find the
    #: totals to learn the result is withheld as a whole.
    paper_hold: str | None = None
    paper_hold_reason: str | None = None
    questions: list[QuestionResultRead]
    verifications: list[VerificationRead]
    reviews: list[ReviewDecisionRead]
    totals: ResultTotals
    approved_at: datetime | None = None
    approved_by: str | None = None
    record_version: int


class MarkOverride(BaseModel):
    awarded_marks: int = Field(ge=0, le=200)
    reason: str = Field(min_length=5, max_length=2000)
    expected_record_version: int | None = Field(default=None, ge=0)

    @field_validator("reason")
    @classmethod
    def _reason_shape(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 5:
            raise ValueError("a mark override needs a stated reason")
        return value


class QuestionReviewRequest(BaseModel):
    """A reviewer's decision on one question the engine flagged for review.

    ``UPHOLD`` keeps the engine's award; ``CHANGE`` replaces it; ``INDEPENDENT``
    records a second mark arrived at separately.  A change never happens without
    a stated reason, and never above the question maximum.
    """

    decision: Literal["UPHOLD", "CHANGE", "INDEPENDENT"]
    awarded_marks: int | None = Field(default=None, ge=0, le=200)
    reason: str = Field(min_length=5, max_length=2000)

    @model_validator(mode="after")
    def _award_required_when_changing(self) -> QuestionReviewRequest:
        if self.decision != "UPHOLD" and self.awarded_marks is None:
            raise ValueError("changing or second-marking a question needs an awarded mark")
        return self


class JobApprovalRequest(BaseModel):
    note: str | None = Field(default=None, max_length=2000)
    expected_record_version: int | None = Field(default=None, ge=0)


class PageRead(BaseModel):
    page_index: int
    document_id: UUID
    quality_status: str
    width: int | None
    height: int | None
