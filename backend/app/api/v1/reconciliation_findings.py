"""Reconciliation findings: the reviewer-facing side of scheme auditing.

These routes expose what the engine already detected, and let an authorised
reviewer record a decision.  They never re-mark a paper and never rewrite the
scheme.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from ...core.security import Principal
from ...db.session import get_db_session
from ...schemas.reconciliation_review import (
    ReconciliationFindingDetail,
    ReconciliationFindingRead,
    ResolutionRequest,
)
from ...services.reconciliation_review import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    ReconciliationReviewService,
)
from ..deps import get_principal

router = APIRouter(tags=["reconciliation"])


@router.get(
    "/scheme-versions/{scheme_version_id}/reconciliation-findings",
    response_model=list[ReconciliationFindingRead],
)
def list_findings(
    scheme_version_id: uuid.UUID,
    status: str | None = Query(default=None),
    severity: str | None = Query(default=None),
    code: str | None = Query(default=None),
    question_id: str | None = Query(default=None),
    blocking: bool | None = Query(default=None),
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(default=0, ge=0),
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
) -> list[ReconciliationFindingRead]:
    return ReconciliationReviewService(session).list_findings(
        principal,
        scheme_version_id,
        status=status,
        severity=severity,
        code=code,
        question_id=question_id,
        blocking=blocking,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/reconciliation-findings/{finding_id}",
    response_model=ReconciliationFindingDetail,
)
def get_finding(
    finding_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
) -> ReconciliationFindingDetail:
    return ReconciliationReviewService(session).get_finding(principal, finding_id)


@router.post(
    "/reconciliation-findings/{finding_id}/resolution",
    response_model=ReconciliationFindingDetail,
)
def resolve_finding(
    finding_id: uuid.UUID,
    payload: ResolutionRequest,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
) -> ReconciliationFindingDetail:
    return ReconciliationReviewService(session).resolve(principal, finding_id, payload)
