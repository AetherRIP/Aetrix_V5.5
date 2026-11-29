"""Exam, blueprint, assignment and submission endpoints.

Blueprint approval is a two-step operation on purpose: save a draft, then
approve the exact draft.  An approval request whose structure does not hash to
the stored draft is rejected, so an approved version always corresponds to
content a teacher actually saw.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from ...core.errors import AppError, ErrorCode
from ...core.security import Principal
from ...db.repositories import (
    AssignmentRepository,
    JobRepository,
    SubmissionRepository,
    TenantRepository,
)
from ...db.session import get_db_session
from ...schemas.api import (
    AssignmentCreate,
    AssignmentRead,
    ExamCreate,
    ExamRead,
    JobRead,
    SubmissionCreate,
    SubmissionRead,
    WorkspaceRead,
)
from ...schemas.blueprint import BlueprintPut, BlueprintRead
from ...schemas.extraction import BlueprintApprovalRequest, BlueprintReviewRead
from ...services.classroom_access import allowed_course_ids
from ...services.classroom_job_access import (
    require_assignment_access,
    require_submission_access,
    visible_jobs,
)
from ...services.exams import (
    AssignmentService,
    BlueprintService,
    ExamService,
    SubmissionService,
)
from ..deps import get_principal

router = APIRouter(tags=["exams"])


def _workspace_read(
    principal: Principal, session: Session, workspace_id: uuid.UUID
) -> WorkspaceRead:
    if workspace_id != principal.tenant_id:
        raise AppError(ErrorCode.NOT_FOUND, "Workspace not found.")
    tenant = TenantRepository(session).get(principal.tenant_id)
    if tenant is None:
        raise AppError(ErrorCode.NOT_FOUND, "Workspace not found.")
    return WorkspaceRead(
        id=tenant.id,
        name=tenant.name,
        slug=tenant.slug,
        role=principal.role,
        is_demo=tenant.is_demo,
    )


@router.get("/workspaces", response_model=list[WorkspaceRead])
def list_workspaces(
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
) -> list[WorkspaceRead]:
    return [_workspace_read(principal, session, principal.tenant_id)]


@router.get("/workspaces/{workspace_id}", response_model=WorkspaceRead)
def get_workspace(
    workspace_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
) -> WorkspaceRead:
    return _workspace_read(principal, session, workspace_id)


@router.get("/workspaces/{workspace_id}/assignments", response_model=list[AssignmentRead])
def list_workspace_assignments(
    workspace_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
) -> list[AssignmentRead]:
    _workspace_read(principal, session, workspace_id)
    allowed = allowed_course_ids(session, principal)
    rows = AssignmentRepository(session).list(principal.tenant_id)
    if allowed is not None:
        # A class-scoped account sees the assignments of its own classes only.
        # Legacy rows with no course stay out of that list rather than looking
        # like work for a class the account does not hold.
        rows = [row for row in rows if row.course_id in allowed]
    return [AssignmentRead.model_validate(row) for row in rows]


@router.get("/assignments/{assignment_id}", response_model=AssignmentRead)
def get_assignment(
    assignment_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
) -> AssignmentRead:
    assignment = AssignmentRepository(session).get(principal.tenant_id, assignment_id)
    if assignment is None:
        raise AppError(ErrorCode.NOT_FOUND, "Assignment not found.")
    require_assignment_access(session, principal, assignment.id)
    return AssignmentRead.model_validate(assignment)


@router.get(
    "/assignments/{assignment_id}/submissions", response_model=list[SubmissionRead]
)
def list_assignment_submissions(
    assignment_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
) -> list[SubmissionRead]:
    assignment = AssignmentRepository(session).get(principal.tenant_id, assignment_id)
    if assignment is None:
        raise AppError(ErrorCode.NOT_FOUND, "Assignment not found.")
    require_assignment_access(session, principal, assignment.id)
    return [
        SubmissionRead.model_validate(row)
        for row in SubmissionRepository(session).list_for_assignment(
            principal.tenant_id, assignment_id
        )
    ]


@router.get("/submissions/{submission_id}", response_model=SubmissionRead)
def get_submission(
    submission_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
) -> SubmissionRead:
    submission = SubmissionRepository(session).get(principal.tenant_id, submission_id)
    if submission is None:
        raise AppError(ErrorCode.NOT_FOUND, "Submission not found.")
    require_submission_access(session, principal, submission)
    return SubmissionRead.model_validate(submission)


@router.get("/submissions/{submission_id}/corrections", response_model=list[JobRead])
def list_submission_corrections(
    submission_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
) -> list[JobRead]:
    submission = SubmissionRepository(session).get(principal.tenant_id, submission_id)
    if submission is None:
        raise AppError(ErrorCode.NOT_FOUND, "Submission not found.")
    require_submission_access(session, principal, submission)
    return [
        JobRead.model_validate(row)
        for row in JobRepository(session).list_for_submission(
            principal.tenant_id, submission_id
        )
    ]


@router.get("/workspaces/{workspace_id}/corrections", response_model=list[JobRead])
def list_workspace_corrections(
    workspace_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
) -> list[JobRead]:
    _workspace_read(principal, session, workspace_id)
    return [
        JobRead.model_validate(row)
        for row in visible_jobs(
            session, principal, JobRepository(session).list(principal.tenant_id)
        )
    ]


@router.post("/exams", response_model=ExamRead, status_code=status.HTTP_201_CREATED)
def create_exam(
    payload: ExamCreate,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
) -> ExamRead:
    exam = ExamService(session).create(principal, payload)
    return ExamRead.model_validate(exam)


@router.get("/exams", response_model=list[ExamRead])
def list_exams(
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
) -> list[ExamRead]:
    return [
        ExamRead.model_validate(exam) for exam in ExamService(session).list(principal.tenant_id)
    ]


@router.get("/exams/{exam_id}/blueprint", response_model=BlueprintRead)
def get_blueprint(
    exam_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
) -> BlueprintRead:
    blueprint = BlueprintService(session).get_latest(principal.tenant_id, exam_id)
    return BlueprintRead.model_validate(blueprint)


@router.get("/exams/{exam_id}/blueprints", response_model=list[BlueprintRead])
def list_blueprint_versions(
    exam_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
) -> list[BlueprintRead]:
    """Every stored version of this exam's blueprint, newest first.

    Superseded and older approved versions are kept and listed: preserving the
    history is what lets a reviewer compare a draft with what marking used before.
    """

    return [
        BlueprintRead.model_validate(row)
        for row in BlueprintService(session).versions(principal.tenant_id, exam_id)
    ]


@router.get("/exams/{exam_id}/blueprint/draft", response_model=BlueprintRead)
def get_blueprint_draft(
    exam_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
) -> BlueprintRead:
    """The newest extracted draft, which the approved read deliberately hides."""

    draft = BlueprintService(session).latest_draft(principal.tenant_id, exam_id)
    if draft is None:
        raise AppError(
            ErrorCode.NOT_FOUND, "This exam has no draft blueprint to review."
        )
    return BlueprintRead.model_validate(draft)


@router.get("/exams/{exam_id}/blueprint/review", response_model=BlueprintReviewRead)
def review_blueprint(
    exam_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
) -> BlueprintReviewRead:
    """The draft, the approved version and the difference between them."""

    draft, approved, differences = BlueprintService(session).review(
        principal.tenant_id, exam_id
    )
    return BlueprintReviewRead(
        draft=BlueprintRead.model_validate(draft) if draft is not None else None,
        approved=(
            BlueprintRead.model_validate(approved) if approved is not None else None
        ),
        differences=differences,
    )


@router.post(
    "/exams/{exam_id}/blueprint/versions/{version_id}/approval",
    response_model=BlueprintRead,
)
def approve_blueprint_version(
    exam_id: uuid.UUID,
    version_id: uuid.UUID,
    payload: BlueprintApprovalRequest,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
) -> BlueprintRead:
    """Approve one explicit draft version through the authorized gate.

    The same rules apply whether this is called by the screen or by anything
    else: a teacher role in the tenant, a canonical structure, a draft status,
    and no newer approved version that the draft would roll back.
    """

    blueprint = BlueprintService(session).approve_version(
        principal, exam_id, version_id, reason=payload.reason
    )
    return BlueprintRead.model_validate(blueprint)


@router.put("/exams/{exam_id}/blueprint", response_model=BlueprintRead)
def put_blueprint(
    exam_id: uuid.UUID,
    payload: BlueprintPut,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
) -> BlueprintRead:
    blueprint = BlueprintService(session).put(principal, exam_id, payload)
    return BlueprintRead.model_validate(blueprint)


@router.post("/assignments", response_model=AssignmentRead, status_code=status.HTTP_201_CREATED)
def create_assignment(
    payload: AssignmentCreate,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
) -> AssignmentRead:
    # The service checks the role before it checks the class, so an account
    # without exam authority sees 403 rather than a validation message.
    assignment = AssignmentService(session).create(principal, payload)
    return AssignmentRead.model_validate(assignment)


@router.post("/submissions", response_model=SubmissionRead, status_code=status.HTTP_201_CREATED)
def register_submission(
    payload: SubmissionCreate,
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
) -> SubmissionRead:
    submission = SubmissionService(session).create(principal, payload)
    return SubmissionRead.model_validate(submission)
