"""Assignment control centre endpoints.

Every route here names one assignment and is scoped to it.  The class and
workspace checks live in the service, so a changed identifier in a URL reads as
a missing assignment rather than as another class's work.
"""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from ...core.config import Settings, get_settings
from ...core.security import Principal
from ...db.session import get_db_session
from ...schemas.api import AssignmentRead
from ...schemas.assignment_control import (
    AssignmentActivityPage,
    AssignmentConfigurationUpdate,
    AssignmentListPage,
    AssignmentOverview,
    AssignmentResults,
    AssignmentReviewPage,
    AssignmentStatus,
    AutomationState,
    AutomationUpdate,
    GradeReleaseRequest,
    LifecycleRequest,
    ReconcileReport,
    SchemeAttachment,
    SubmissionPage,
)
from ...services.assignment_control import AssignmentControlService
from ..deps import get_principal

router = APIRouter(tags=["assignment control"])


def _service(session: Session, settings: Settings) -> AssignmentControlService:
    return AssignmentControlService(session, settings)


@router.get(
    "/workspaces/{workspace_id}/assignments/overview",
    response_model=AssignmentListPage,
)
def list_assignment_overview(
    workspace_id: uuid.UUID,
    course_id: str | None = Query(default=None, max_length=200),
    status: AssignmentStatus | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AssignmentListPage:
    """Assignments the caller may see, with the counts a list row needs.

    This is the class page's list and the All Assignments page behind one query,
    so neither has to read every assignment an account can reach and filter in
    the browser.
    """

    service = _service(session, settings)
    items, has_more = service.list_overview(
        principal,
        workspace_id,
        course_id=course_id,
        status=status,
        limit=limit,
        offset=offset,
    )
    return AssignmentListPage(items=items, limit=limit, offset=offset, has_more=has_more)


@router.get("/assignments/{assignment_id}/overview", response_model=AssignmentOverview)
def get_assignment_overview(
    assignment_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AssignmentOverview:
    return _service(session, settings).overview(principal, assignment_id)


@router.patch(
    "/assignments/{assignment_id}/configuration", response_model=AssignmentRead
)
def update_assignment_configuration(
    assignment_id: uuid.UUID,
    payload: AssignmentConfigurationUpdate,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AssignmentRead:
    assignment = _service(session, settings).update_configuration(
        principal, assignment_id, payload
    )
    return AssignmentRead.model_validate(assignment)


@router.post("/assignments/{assignment_id}/scheme", response_model=AssignmentRead)
def attach_assignment_scheme(
    assignment_id: uuid.UUID,
    payload: SchemeAttachment,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AssignmentRead:
    """Make an approved scheme version the one this assignment marks against.

    Jobs already created keep the version they started with; only later runs use
    the newly attached one.
    """

    assignment = _service(session, settings).attach_scheme(
        principal, assignment_id, payload.scheme_version_id
    )
    return AssignmentRead.model_validate(assignment)


@router.post("/assignments/{assignment_id}/lifecycle", response_model=AssignmentRead)
def change_assignment_lifecycle(
    assignment_id: uuid.UUID,
    payload: LifecycleRequest,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AssignmentRead:
    assignment = _service(session, settings).lifecycle(principal, assignment_id, payload)
    return AssignmentRead.model_validate(assignment)


@router.get("/assignments/{assignment_id}/automation", response_model=AutomationState)
def get_assignment_automation(
    assignment_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AutomationState:
    return _service(session, settings).automation_state_for(principal, assignment_id)


@router.put("/assignments/{assignment_id}/automation", response_model=AutomationState)
def update_assignment_automation(
    assignment_id: uuid.UUID,
    payload: AutomationUpdate,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AutomationState:
    return _service(session, settings).update_automation(
        principal, assignment_id, payload
    )


@router.post(
    "/assignments/{assignment_id}/automation/check", response_model=ReconcileReport
)
def run_assignment_check(
    assignment_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> ReconcileReport:
    """Run one reconciliation now, with the same rules as the worker's sweep.

    A repeated click creates no second job: the engine's idempotency key is
    derived from the submission, its file version and the scheme version, and the
    database enforces it.
    """

    return _service(session, settings).run_check(principal, assignment_id)


@router.get(
    "/assignments/{assignment_id}/submissions/rows", response_model=SubmissionPage
)
def list_assignment_submission_rows(
    assignment_id: uuid.UUID,
    state: Literal[
        "all",
        "submitted",
        "missing",
        "late",
        "processing",
        "completed",
        "review",
        "failed",
        "not_queued",
    ] = Query(default="all"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> SubmissionPage:
    items, has_more, due_date = _service(session, settings).submissions_page(
        principal, assignment_id, state=state, limit=limit, offset=offset
    )
    return SubmissionPage(
        items=items,
        limit=limit,
        offset=offset,
        has_more=has_more,
        due_date=due_date,
    )


@router.get("/assignments/{assignment_id}/results", response_model=AssignmentResults)
def get_assignment_results(
    assignment_id: uuid.UUID,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AssignmentResults:
    return _service(session, settings).results_page(
        principal, assignment_id, limit=limit, offset=offset
    )


@router.post(
    "/assignments/{assignment_id}/results/release", response_model=AssignmentRead
)
def release_assignment_results(
    assignment_id: uuid.UUID,
    payload: GradeReleaseRequest,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AssignmentRead:
    assignment = _service(session, settings).release_results(
        principal, assignment_id, payload
    )
    return AssignmentRead.model_validate(assignment)


@router.get(
    "/assignments/{assignment_id}/review", response_model=AssignmentReviewPage
)
def get_assignment_review_queue(
    assignment_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AssignmentReviewPage:
    return _service(session, settings).review_page(principal, assignment_id)


@router.get("/assignments/{assignment_id}/activity", response_model=AssignmentActivityPage)
def get_assignment_activity(
    assignment_id: uuid.UUID,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AssignmentActivityPage:
    return _service(session, settings).activity(
        principal, assignment_id, limit=limit, offset=offset
    )
