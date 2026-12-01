"""Contracts for inspecting and resolving reconciliation findings.

A finding is a reviewer-facing record, so these schemas are never returned to a
student: the router refuses the read before a response model is built.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

ResolutionStatus = Literal["OPEN", "RESOLVED", "ACCEPTED_RISK", "SUPERSEDED"]

#: What a reviewer decided.  These are not interchangeable: a rejected finding
#: and a confirmed defect have opposite effects on future marking, so one
#: generic "resolved" would hide the decision that was actually made.
ResolutionDisposition = Literal[
    "CONFIRMED_DEFECT", "FALSE_POSITIVE", "ACCEPTED_EXCEPTION", "FIXED_DEFECT"
]


class ReconciliationFindingRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    scheme_version_id: UUID
    blueprint_version_id: UUID
    first_job_id: UUID | None
    last_job_id: UUID | None
    subject: str
    question_id: str | None
    code: str
    scope: str
    severity: str
    blocking: bool
    message: str
    action: str | None
    #: The pages a reviewer must open to check the claim.  Empty means the
    #: finding is about the documents as a whole.
    pages: list[int] = Field(default_factory=list)
    detail: dict[str, Any] = Field(default_factory=dict)
    alignment_confidence: float | None
    observed_count: int
    resolution_status: str
    #: ``None`` until a reviewer decides; otherwise one of the four dispositions.
    disposition: str | None
    #: The exact inputs a suppression applies to, or ``None`` when the decision
    #: keeps blocking (a confirmed or fixed defect).
    suppression_key: str | None
    corrected_scheme_version_id: UUID | None
    resolved_by: UUID | None
    resolved_at: datetime | None
    resolution_note: str | None
    created_at: datetime
    updated_at: datetime


class FindingHistoryRead(BaseModel):
    """One recorded reviewer action on a finding.

    History lives in the audit trail rather than in a mutable column, so a
    resolution cannot be silently rewritten by a later one.
    """

    action: str
    actor_type: str
    actor_id: str | None
    detail: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class ReconciliationFindingDetail(ReconciliationFindingRead):
    history: list[FindingHistoryRead] = Field(default_factory=list)


class ResolutionRequest(BaseModel):
    disposition: ResolutionDisposition
    #: Required, because a resolution without a stated reason cannot be audited.
    note: str = Field(min_length=3, max_length=2000)
    #: Optimistic concurrency: a reviewer who saw a different status must
    #: reload rather than overwrite someone else's decision.
    expected_resolution_status: str | None = None
    #: Required for ``FIXED_DEFECT``: the corrected version the defect was fixed
    #: in.  It is recorded, not trusted; that version needs its own reconciliation.
    corrected_scheme_version_id: UUID | None = None
