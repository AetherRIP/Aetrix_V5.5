"""The assignment control centre against a real database.

These tests ask the questions the mission asks: are the counts read from rows,
does a reviewer stay out of management, does a draft really refuse a correction,
and can two reconciliation runs queue the same submission twice?
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from app.core.ids import utcnow
from app.correction.scheme_criteria import criteria_rules_hash
from app.db.models import (
    Assignment,
    AssignmentAutomation,
    ClassroomAllocation,
    ClassroomClass,
    ClassroomClassAssignment,
    CorrectionJob,
    MarkingCriterion,
    MarkSchemeVersion,
    QuestionResult,
    Submission,
    User,
)
from sqlalchemy import func, select

pytestmark = pytest.mark.integration


@pytest.fixture
def linked_paper(paper, identity, db_session):
    """The fixture paper attached to a real allocated class.

    A class-scoped account's access is proved against an allocation and a class
    assignment, which is the same pair the production endpoints read.  The
    reviewer is assigned to this class; nobody else is.
    """

    classroom = ClassroomClass(
        course_id="course-a2-maths",
        name="A2 Mathematics",
        course_state="ACTIVE",
        verification="VERIFIED",
        source="operator_recorded",
        created_by_subject="fixture",
    )
    db_session.add(classroom)
    db_session.flush()
    allocation = ClassroomAllocation(
        classroom_class_id=classroom.id,
        workspace_id=identity.tenant_a.id,
        course_id=classroom.course_id,
        class_name=classroom.name,
        workspace_name=identity.tenant_a.name,
        status="ACTIVE",
        origin="ALLOCATE",
        allocated_by_subject="fixture",
        allocated_at=utcnow(),
    )
    db_session.add(allocation)
    db_session.flush()
    db_session.add(
        ClassroomClassAssignment(
            allocation_id=allocation.id,
            workspace_id=identity.tenant_a.id,
            user_id=identity.reviewer.id,
            assigned_at=utcnow(),
        )
    )
    assignment = db_session.get(Assignment, paper.assignment.id)
    assignment.classroom_allocation_id = allocation.id
    assignment.course_id = classroom.course_id
    assignment.class_name = classroom.name
    db_session.commit()
    return SimpleNamespace(
        course_id=classroom.course_id,
        classroom=classroom,
        allocation=allocation,
        assignment=assignment,
    )


def _overview(client, auth_headers, user, assignment_id):
    return client.get(
        f"/api/v1/assignments/{assignment_id}/overview", headers=auth_headers(user)
    )


def test_overview_counts_come_from_stored_rows(paper, identity, client, auth_headers):
    response = _overview(client, auth_headers, identity.user_a, paper.assignment.id)
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["assignment"]["status"] == "PUBLISHED"
    assert body["metrics"]["submitted"] == 1
    assert body["metrics"]["not_queued"] == 1
    assert body["metrics"]["corrected"] == 0
    # The fixture assignment has no Classroom class, so there is no roster to
    # count against and no honest missing count.  It must not read as zero.
    assert body["metrics"]["roster_students"] is None
    assert body["metrics"]["missing"] is None
    assert body["mark_scheme"]["ready"] is True
    assert body["permissions"]["can_manage"] is True
    assert any("no class" in warning for warning in body["warnings"])


def test_reviewer_can_read_but_not_manage(
    linked_paper, identity, client, auth_headers
):
    reviewer = auth_headers(identity.reviewer)
    assignment_id = linked_paper.assignment.id

    assert client.get(
        f"/api/v1/assignments/{assignment_id}/overview", headers=reviewer
    ).status_code == 200
    assert (
        client.patch(
            f"/api/v1/assignments/{assignment_id}/configuration",
            json={"name": "Renamed by an assistant"},
            headers=reviewer,
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/assignments/{assignment_id}/lifecycle",
            json={"action": "CLOSE"},
            headers=reviewer,
        ).status_code
        == 403
    )
    assert (
        client.put(
            f"/api/v1/assignments/{assignment_id}/automation",
            json={"event_driven": True},
            headers=reviewer,
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/assignments/{assignment_id}/results/release",
            json={"released": True},
            headers=reviewer,
        ).status_code
        == 403
    )


def test_another_workspace_cannot_read_the_assignment(
    paper, identity, client, auth_headers
):
    other = auth_headers(identity.user_b)
    assignment_id = paper.assignment.id

    assert (
        client.get(
            f"/api/v1/assignments/{assignment_id}/overview", headers=other
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/v1/assignments/{assignment_id}/automation/check", headers=other
        ).status_code
        == 404
    )
    # A changed identifier must not become a different class's assignment.
    assert (
        client.get(
            f"/api/v1/assignments/{assignment_id}/submissions/rows", headers=other
        ).status_code
        == 404
    )


def test_a_draft_assignment_refuses_a_correction_until_published(
    paper, identity, client, auth_headers, db_session
):
    owner = auth_headers(identity.user_a)
    assignment = db_session.get(Assignment, paper.assignment.id)
    assignment.status = "DRAFT"
    db_session.commit()

    refused = client.post(
        "/api/v1/corrections",
        json={
            "assignment_id": str(paper.assignment.id),
            "submission_id": str(paper.submission.id),
        },
        headers=owner,
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "ASSIGNMENT_NOT_READY"

    published = client.post(
        f"/api/v1/assignments/{paper.assignment.id}/lifecycle",
        json={"action": "PUBLISH", "reason": "ready for students"},
        headers=owner,
    )
    assert published.status_code == 200, published.text
    assert published.json()["status"] == "PUBLISHED"
    assert published.json()["published_at"] is not None


def test_reconciliation_queues_once_and_never_twice(
    paper, identity, client, auth_headers, db_session
):
    owner = auth_headers(identity.user_a)
    url = f"/api/v1/assignments/{paper.assignment.id}/automation/check"

    first = client.post(url, headers=owner)
    assert first.status_code == 200, first.text
    assert first.json()["outcome"] == "OK"
    assert first.json()["eligible"] == 1
    assert first.json()["queued"] == 1

    second = client.post(url, headers=owner)
    assert second.status_code == 200, second.text
    # The first run gave the submission a job, so the second run finds nothing
    # eligible: repeated checks cannot duplicate work.
    assert second.json()["eligible"] == 0
    assert second.json()["queued"] == 0

    jobs = db_session.scalar(
        select(func.count())
        .select_from(CorrectionJob)
        .where(CorrectionJob.assignment_id == paper.assignment.id)
    )
    assert jobs == 1

    automation = db_session.scalar(
        select(AssignmentAutomation).where(
            AssignmentAutomation.assignment_id == paper.assignment.id
        )
    )
    assert automation is not None
    # The policy row describes the most recent check, which found nothing left
    # to queue.  The first check's result is in the activity ledger, not
    # overwritten history: a single row cannot hold every past check.
    assert automation.last_check_outcome == "OK"
    assert automation.last_check_eligible == 0
    assert automation.last_check_queued == 0

    activity = client.get(
        f"/api/v1/assignments/{paper.assignment.id}/activity", headers=owner
    )
    assert activity.status_code == 200, activity.text
    checks = [
        item for item in activity.json()["items"] if item["action"] == "automation.check_completed"
    ]
    assert len(checks) == 2
    assert checks[-1]["detail"]["queued"] == 1


def test_automation_cannot_be_enabled_without_a_ready_scheme(
    paper, identity, client, auth_headers, db_session
):
    owner = auth_headers(identity.user_a)
    assignment = db_session.get(Assignment, paper.assignment.id)
    # Detach the scheme: the assignment is then not markable, and enabling
    # automation would only queue jobs that must fail.
    assignment.scheme_version_id = None
    db_session.commit()

    response = client.put(
        f"/api/v1/assignments/{paper.assignment.id}/automation",
        json={"event_driven": True},
        headers=owner,
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "ASSIGNMENT_NOT_READY"


def test_enabling_and_pausing_automation_is_recorded(
    paper, identity, client, auth_headers
):
    owner = auth_headers(identity.user_a)
    url = f"/api/v1/assignments/{paper.assignment.id}/automation"

    enabled = client.put(
        url, json={"event_driven": True, "schedule_minutes": 60}, headers=owner
    )
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["enabled"] is True
    assert enabled.json()["event_driven"] is True
    assert enabled.json()["schedule_minutes"] == 60

    paused = client.put(
        url, json={"event_driven": False, "schedule_minutes": 0}, headers=owner
    )
    assert paused.status_code == 200, paused.text
    assert paused.json()["enabled"] is False
    assert paused.json()["paused_at"] is not None

    activity = client.get(
        f"/api/v1/assignments/{paper.assignment.id}/activity", headers=owner
    )
    assert activity.status_code == 200, activity.text
    actions = [item["action"] for item in activity.json()["items"]]
    assert "automation.enabled" in actions
    assert "automation.paused" in actions


def test_release_requires_a_corrected_result(paper, identity, client, auth_headers):
    owner = auth_headers(identity.user_a)
    response = client.post(
        f"/api/v1/assignments/{paper.assignment.id}/results/release",
        json={"released": True},
        headers=owner,
    )
    assert response.status_code == 409, response.text


def test_lifecycle_events_appear_in_the_activity_ledger(
    paper, identity, client, auth_headers
):
    owner = auth_headers(identity.user_a)
    closed = client.post(
        f"/api/v1/assignments/{paper.assignment.id}/lifecycle",
        json={"action": "CLOSE", "reason": "window closed"},
        headers=owner,
    )
    assert closed.status_code == 200, closed.text
    assert closed.json()["status"] == "CLOSED"

    activity = client.get(
        f"/api/v1/assignments/{paper.assignment.id}/activity", headers=owner
    )
    assert activity.status_code == 200, activity.text
    actions = [item["action"] for item in activity.json()["items"]]
    assert "assignment.closed" in actions


def test_a_stored_script_is_queued_when_automation_is_on(
    paper, identity, client, auth_headers, db_session
):
    """The upload is the event: storing a script queues it, with no client call.

    The engine's post-upload hook is what keeps correction moving when nobody has
    the page open, and the job it creates carries the automation actor rather than
    blaming a teacher for a sweep nobody clicked.
    """

    from tests.support import make_pdf

    owner = auth_headers(identity.user_a)
    enabled = client.put(
        f"/api/v1/assignments/{paper.assignment.id}/automation",
        json={"event_driven": True},
        headers=owner,
    )
    assert enabled.status_code == 200, enabled.text

    uploaded = client.post(
        f"/api/v1/submissions/{paper.submission.id}/documents",
        files={"file": ("student-1.pdf", make_pdf(["Question 1 working"]), "application/pdf")},
        headers=owner,
    )
    assert uploaded.status_code == 201, uploaded.text

    jobs = list(
        db_session.scalars(
            select(CorrectionJob).where(
                CorrectionJob.assignment_id == paper.assignment.id
            )
        ).all()
    )
    assert len(jobs) == 1
    assert jobs[0].scheme_version_id == paper.scheme_version.id


def test_configuration_edit_refuses_archived_assignments(
    paper, identity, client, auth_headers
):
    owner = auth_headers(identity.user_a)
    archived = client.post(
        f"/api/v1/assignments/{paper.assignment.id}/lifecycle",
        json={"action": "ARCHIVE"},
        headers=owner,
    )
    assert archived.status_code == 200, archived.text

    refused = client.patch(
        f"/api/v1/assignments/{paper.assignment.id}/configuration",
        json={"name": "Renamed after archiving"},
        headers=owner,
    )
    assert refused.status_code == 409, refused.text


def _second_scheme_version(db_session, paper, identity) -> MarkSchemeVersion:
    """A second approved version of the same scheme, with the same criteria.

    Built directly because the review workflow that produces it is exercised
    elsewhere; what these tests need is a genuinely approved second version whose
    approval digest matches its rows, or the marking gate refuses it.
    """

    original = list(
        db_session.scalars(
            select(MarkingCriterion).where(
                MarkingCriterion.scheme_version_id == paper.scheme_version.id
            )
        ).all()
    )
    version = MarkSchemeVersion(
        tenant_id=identity.tenant_a.id,
        mark_scheme_id=paper.scheme.id,
        version=2,
        status="APPROVED",
        source="REVISION",
        content_hash="c" * 64,
        approved_at=utcnow(),
        criteria_blueprint_version_id=paper.blueprint.id,
        criteria_approved_at=utcnow(),
        criteria_approved_by=identity.user_a.id,
        criteria_approval_reason="second version",
    )
    db_session.add(version)
    db_session.flush()
    copies = [
        MarkingCriterion(
            tenant_id=identity.tenant_a.id,
            scheme_version_id=version.id,
            blueprint_version_id=paper.blueprint.id,
            question_id=row.question_id,
            code=row.code,
            ordinal=row.ordinal,
            marks=row.marks,
            description=row.description,
            dependencies=[],
            alternatives=[],
            source_ref={},
        )
        for row in original
    ]
    db_session.add_all(copies)
    db_session.flush()
    version.criteria_rules_hash = criteria_rules_hash(
        copies, paper.blueprint.structure
    )
    db_session.commit()
    return version


def test_a_changed_file_is_not_remarked_by_the_default_policy(
    paper, identity, client, auth_headers, db_session
):
    """A revised upload is discovered, and then left for a person to decide.

    The default policy marks new work only.  Silently re-marking every revision
    would spend provider requests nobody asked for, so the check reports why the
    submission was skipped instead.
    """

    owner = auth_headers(identity.user_a)
    assert (
        client.put(
            f"/api/v1/assignments/{paper.assignment.id}/automation",
            json={"event_driven": True},
            headers=owner,
        ).status_code
        == 200
    )
    first = client.post(
        f"/api/v1/assignments/{paper.assignment.id}/automation/check", headers=owner
    )
    assert first.json()["queued"] == 1, first.text

    submission = db_session.get(Submission, paper.submission.id)
    submission.content_hash = "d" * 64
    db_session.commit()

    second = client.post(
        f"/api/v1/assignments/{paper.assignment.id}/automation/check", headers=owner
    )
    assert second.status_code == 200, second.text
    assert second.json()["queued"] == 0
    blocked = second.json()["blocked"]
    assert blocked, "the changed file must be reported, not silently ignored"
    assert "new submissions only" in blocked[0]["reason"]
    assert (
        db_session.scalar(
            select(func.count())
            .select_from(CorrectionJob)
            .where(CorrectionJob.assignment_id == paper.assignment.id)
        )
        == 1
    )


def test_a_changed_file_is_remarked_when_the_policy_allows_it(
    paper, identity, client, auth_headers, db_session
):
    owner = auth_headers(identity.user_a)
    assert (
        client.put(
            f"/api/v1/assignments/{paper.assignment.id}/automation",
            json={"event_driven": True, "remark_policy": "CHANGED"},
            headers=owner,
        ).status_code
        == 200
    )
    first = client.post(
        f"/api/v1/assignments/{paper.assignment.id}/automation/check", headers=owner
    )
    first_job = first.json()["queued_job_ids"][0]
    assert first.json()["queued"] == 1, first.text

    submission = db_session.get(Submission, paper.submission.id)
    submission.content_hash = "e" * 64
    db_session.commit()

    second = client.post(
        f"/api/v1/assignments/{paper.assignment.id}/automation/check", headers=owner
    )
    assert second.json()["queued"] == 1, second.text
    assert second.json()["queued_job_ids"][0] != first_job

    # The first run is history: it keeps its own row and is not rewritten by the
    # newer run.
    assert db_session.get(CorrectionJob, first_job) is not None
    assert (
        db_session.scalar(
            select(func.count())
            .select_from(CorrectionJob)
            .where(CorrectionJob.assignment_id == paper.assignment.id)
        )
        == 2
    )

    # And a third identical check finds nothing: these inputs are now marked.
    third = client.post(
        f"/api/v1/assignments/{paper.assignment.id}/automation/check", headers=owner
    )
    assert third.json()["queued"] == 0
    assert third.json()["eligible"] == 0


def test_a_new_scheme_only_remarks_when_the_policy_says_so(
    paper, identity, client, auth_headers, db_session
):
    owner = auth_headers(identity.user_a)
    assert (
        client.put(
            f"/api/v1/assignments/{paper.assignment.id}/automation",
            json={"event_driven": True},
            headers=owner,
        ).status_code
        == 200
    )
    client.post(
        f"/api/v1/assignments/{paper.assignment.id}/automation/check", headers=owner
    )

    second_version = _second_scheme_version(db_session, paper, identity)
    attached = client.post(
        f"/api/v1/assignments/{paper.assignment.id}/scheme",
        json={"scheme_version_id": str(second_version.id)},
        headers=owner,
    )
    assert attached.status_code == 200, attached.text
    assert attached.json()["scheme_version_id"] == str(second_version.id)

    # The default policy leaves the class alone when only the scheme changed.
    blocked_run = client.post(
        f"/api/v1/assignments/{paper.assignment.id}/automation/check", headers=owner
    )
    assert blocked_run.json()["queued"] == 0
    assert "mark scheme in use changed" in blocked_run.json()["blocked"][0]["reason"]

    # Choosing the policy is what authorises the re-mark.
    assert (
        client.put(
            f"/api/v1/assignments/{paper.assignment.id}/automation",
            json={"remark_policy": "ALL_ELIGIBLE"},
            headers=owner,
        ).status_code
        == 200
    )
    rerun = client.post(
        f"/api/v1/assignments/{paper.assignment.id}/automation/check", headers=owner
    )
    assert rerun.json()["queued"] == 1, rerun.text
    new_job = db_session.get(CorrectionJob, rerun.json()["queued_job_ids"][0])
    assert new_job.scheme_version_id == second_version.id
    old_jobs = list(
        db_session.scalars(
            select(CorrectionJob).where(
                CorrectionJob.assignment_id == paper.assignment.id,
                CorrectionJob.id != new_job.id,
            )
        ).all()
    )
    assert len(old_jobs) == 1
    assert old_jobs[0].scheme_version_id == paper.scheme_version.id


def test_attaching_an_unapproved_scheme_is_refused(
    paper, identity, client, auth_headers, db_session
):
    draft = MarkSchemeVersion(
        tenant_id=identity.tenant_a.id,
        mark_scheme_id=paper.scheme.id,
        version=3,
        status="DRAFT",
        source="UPLOAD",
        content_hash="f" * 64,
    )
    db_session.add(draft)
    db_session.commit()

    refused = client.post(
        f"/api/v1/assignments/{paper.assignment.id}/scheme",
        json={"scheme_version_id": str(draft.id)},
        headers=auth_headers(identity.user_a),
    )
    assert refused.status_code == 409, refused.text


def test_an_archived_assignment_cannot_adopt_a_scheme(
    paper, identity, client, auth_headers, db_session
):
    owner = auth_headers(identity.user_a)
    second_version = _second_scheme_version(db_session, paper, identity)
    client.post(
        f"/api/v1/assignments/{paper.assignment.id}/lifecycle",
        json={"action": "ARCHIVE"},
        headers=owner,
    )
    refused = client.post(
        f"/api/v1/assignments/{paper.assignment.id}/scheme",
        json={"scheme_version_id": str(second_version.id)},
        headers=owner,
    )
    assert refused.status_code == 409, refused.text


def test_a_second_run_for_the_same_inputs_reuses_the_run(
    paper, identity, db_session
):
    """Two different keys, one run: an in-flight job is never duplicated."""

    from app.core.config import get_settings
    from app.core.security import Principal
    from app.jobs.service import JobService
    from app.schemas.api import CorrectionCreate

    actor = Principal(
        user_id=identity.user_a.id,
        tenant_id=identity.tenant_a.id,
        subject=identity.user_a.subject,
        role=identity.user_a.role,
    )
    service = JobService(db_session, get_settings())
    first = service.create(
        actor,
        CorrectionCreate(
            assignment_id=paper.assignment.id,
            submission_id=paper.submission.id,
            idempotency_key="manual-000001",
        ),
    )
    second = service.create(
        actor,
        CorrectionCreate(
            assignment_id=paper.assignment.id,
            submission_id=paper.submission.id,
            idempotency_key="manual-000002",
        ),
    )
    assert first.created is True
    assert second.created is False
    assert second.job.id == first.job.id


def test_a_teacher_outside_the_class_cannot_reach_the_assignment(
    linked_paper, identity, client, auth_headers, db_session
):
    outsider = User(
        tenant_id=identity.tenant_a.id, subject="teacher-outside", role="TEACHER"
    )
    db_session.add(outsider)
    db_session.commit()
    headers = auth_headers(outsider)
    assignment_id = linked_paper.assignment.id

    assert (
        client.get(f"/api/v1/assignments/{assignment_id}/overview", headers=headers).status_code
        == 404
    )
    assert (
        client.patch(
            f"/api/v1/assignments/{assignment_id}/configuration",
            json={"name": "Not mine to rename"},
            headers=headers,
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/v1/assignments/{assignment_id}/results/release",
            json={"released": True},
            headers=headers,
        ).status_code
        == 404
    )


def test_an_assistant_cannot_release_grades(
    linked_paper, identity, client, auth_headers
):
    refused = client.post(
        f"/api/v1/assignments/{linked_paper.assignment.id}/results/release",
        json={"released": True},
        headers=auth_headers(identity.reviewer),
    )
    assert refused.status_code == 403, refused.text


def test_an_unauthenticated_request_is_rejected(paper, client):
    assert (
        client.get(f"/api/v1/assignments/{paper.assignment.id}/overview").status_code
        == 401
    )


def test_a_guessed_assignment_identifier_is_not_found(paper, identity, client, auth_headers):
    """A UUID the caller was never given is answered as missing, on every route.

    Guessing an identifier must not distinguish "exists but not yours" from
    "does not exist": both are 404, and the refusal is the server's, not the
    frontend's.
    """

    import uuid as _uuid

    guessed = _uuid.uuid4()
    headers = auth_headers(identity.user_a)
    for path in (
        f"/api/v1/assignments/{guessed}/overview",
        f"/api/v1/assignments/{guessed}/automation",
        f"/api/v1/assignments/{guessed}/results",
        f"/api/v1/assignments/{guessed}/activity",
    ):
        response = client.get(path, headers=headers)
        assert response.status_code == 404, (path, response.text)
    for action, body in (
        ("lifecycle", {"action": "PUBLISH"}),
        ("automation/check", {}),
        ("results/release", {"released": True}),
    ):
        response = client.post(
            f"/api/v1/assignments/{guessed}/{action}", json=body, headers=headers
        )
        assert response.status_code == 404, (action, response.text)


def test_a_scheme_version_from_another_workspace_is_not_found(
    paper, identity, client, auth_headers, db_session
):
    """A version identifier from another workspace cannot be attached by guessing.

    The lookup is scoped to the caller's tenant, so the row this names is not
    visible here at all: the answer is 404, not a 409 that would confirm a
    version with that identifier exists somewhere.
    """

    foreign = MarkSchemeVersion(
        tenant_id=identity.tenant_b.id,
        mark_scheme_id=paper.scheme.id,
        version=9,
        status="APPROVED",
        source="UPLOAD",
        content_hash="e" * 64,
    )
    db_session.add(foreign)
    db_session.commit()

    refused = client.post(
        f"/api/v1/assignments/{paper.assignment.id}/scheme",
        json={"scheme_version_id": str(foreign.id)},
        headers=auth_headers(identity.user_a),
    )
    assert refused.status_code == 404, refused.text


# --- the permission matrix -------------------------------------------------
#
# Assignment Control Centre routes are covered above.  These tests cover the
# mark-scheme routes that sit outside that router, and the roles the centre's own
# tests did not exercise, so the matrix is complete rather than representative.


def _matrix_user(db_session, identity, role: str) -> User:
    user = User(tenant_id=identity.tenant_a.id, subject=f"matrix-{role.lower()}", role=role)
    db_session.add(user)
    db_session.commit()
    return user


def _upload_scheme(client, headers, exam_id, title: str):
    from tests.support import make_pdf

    return client.post(
        f"/api/v1/exams/{exam_id}/schemes",
        data={"title": title},
        files={
            "file": (
                "scheme.pdf",
                make_pdf(["M1 for the method", "A1 for the answer"]),
                "application/pdf",
            )
        },
        headers=headers,
    )


def test_uploading_a_scheme_and_approving_it_are_different_permissions(
    paper, identity, client, auth_headers, db_session
):
    """An assistant may feed the engine; only a manager may bless what it marks.

    Upload is deliberately wider than approval: an assistant uploads so marking
    can continue, and approval stays with a teacher or administrator.
    """

    reviewer = auth_headers(identity.reviewer)
    uploaded = _upload_scheme(client, reviewer, paper.exam.id, "Assistant upload")
    assert uploaded.status_code == 201, uploaded.text
    version_id = uploaded.json()["version"]["id"]
    assert uploaded.json()["version"]["status"] == "DRAFT"

    refused = client.post(
        f"/api/v1/schemes/{version_id}/approve",
        json={"reason": "an assistant may not approve its own upload"},
        headers=reviewer,
    )
    assert refused.status_code == 403, refused.text

    for role in ("OWNER", "ADMIN", "PLATFORM_OWNER"):
        manager = _matrix_user(db_session, identity, role)
        headers = auth_headers(manager)
        upload = _upload_scheme(client, headers, paper.exam.id, f"Scheme by {role}")
        assert upload.status_code == 201, (role, upload.text)
        approved = client.post(
            f"/api/v1/schemes/{upload.json()['version']['id']}/approve",
            json={"reason": f"approved by {role}"},
            headers=headers,
        )
        assert approved.status_code == 200, (role, approved.text)
        assert approved.json()["status"] == "APPROVED"

    viewer = _matrix_user(db_session, identity, "VIEWER")
    denied = _upload_scheme(client, auth_headers(viewer), paper.exam.id, "Viewer upload")
    assert denied.status_code == 403, denied.text


def test_criteria_authoring_is_reserved_for_managers(
    paper, identity, client, auth_headers, db_session
):
    manager = auth_headers(identity.user_a)
    upload = _upload_scheme(client, manager, paper.exam.id, "Criteria authoring")
    assert upload.status_code == 201, upload.text
    version_id = upload.json()["version"]["id"]

    created = client.post(
        f"/api/v1/schemes/{version_id}/criteria",
        json={
            "blueprint_version_id": str(paper.blueprint.id),
            "question_id": "2",
            "code": "M1",
            "marks": 1,
            "description": "M1 for the method",
        },
        headers=manager,
    )
    assert created.status_code == 201, created.text
    criterion_id = created.json()["id"]

    reviewer = auth_headers(identity.reviewer)
    refused = client.patch(
        f"/api/v1/schemes/{version_id}/criteria/{criterion_id}",
        json={"description": "changed by an assistant"},
        headers=reviewer,
    )
    assert refused.status_code == 403, refused.text
    assert (
        client.delete(
            f"/api/v1/schemes/{version_id}/criteria/{criterion_id}", headers=reviewer
        ).status_code
        == 403
    )

    edited = client.patch(
        f"/api/v1/schemes/{version_id}/criteria/{criterion_id}",
        json={"description": "M1 for a correct method"},
        headers=manager,
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["description"] == "M1 for a correct method"


def test_scheme_routes_refuse_another_workspace_and_anonymous_callers(
    paper, identity, client, auth_headers, db_session
):
    """A scheme version is visible only inside the workspace that owns it."""

    foreign = MarkSchemeVersion(
        tenant_id=identity.tenant_b.id,
        mark_scheme_id=paper.scheme.id,
        version=7,
        status="DRAFT",
        source="UPLOAD",
        content_hash="9" * 64,
    )
    db_session.add(foreign)
    db_session.commit()

    owner = auth_headers(identity.user_a)
    for path in (
        f"/api/v1/schemes/{foreign.id}",
        f"/api/v1/schemes/{foreign.id}/criteria",
    ):
        assert client.get(path, headers=owner).status_code == 404, path
    assert (
        client.post(
            f"/api/v1/schemes/{foreign.id}/approve",
            json={"reason": "not mine"},
            headers=owner,
        ).status_code
        == 404
    )

    for path in (
        f"/api/v1/schemes/{paper.scheme_version.id}",
        f"/api/v1/schemes/{paper.scheme_version.id}/criteria",
    ):
        assert client.get(path).status_code == 401, path
    assert (
        client.post(
            f"/api/v1/schemes/{paper.scheme_version.id}/approve",
            json={"reason": "anonymous"},
        ).status_code
        == 401
    )


def test_administration_roles_manage_and_a_viewer_is_read_only(
    paper, identity, client, auth_headers, db_session
):
    assignment_id = paper.assignment.id
    for role in ("ADMIN", "PLATFORM_OWNER"):
        manager = auth_headers(_matrix_user(db_session, identity, role))
        renamed = client.patch(
            f"/api/v1/assignments/{assignment_id}/configuration",
            json={"name": f"Renamed by a platform {role.lower()}"},
            headers=manager,
        )
        assert renamed.status_code == 200, (role, renamed.text)

    viewer = auth_headers(identity.viewer)
    # A viewer is a read-only colleague: it may read workspace work that is not
    # scoped to a class, and it may change nothing.  Its overview must say so
    # rather than leaving the UI to guess.
    overview = client.get(
        f"/api/v1/assignments/{assignment_id}/overview", headers=viewer
    )
    assert overview.status_code == 200, overview.text
    assert overview.json()["permissions"]["can_manage"] is False
    assert overview.json()["permissions"]["can_review"] is False
    for action, body in (
        ("configuration", {"name": "Renamed by a viewer"}),
        ("results/release", {"released": True}),
    ):
        method = client.patch if action == "configuration" else client.post
        refused = method(
            f"/api/v1/assignments/{assignment_id}/{action}", json=body, headers=viewer
        )
        assert refused.status_code == 403, (action, refused.text)
    assert client.post(
        f"/api/v1/assignments/{assignment_id}/automation/check", headers=viewer
    ).status_code == 403


def test_a_viewer_cannot_read_a_class_scoped_assignment(
    linked_paper, identity, client, auth_headers
):
    """A viewer holds no class assignment, so a class's work stays closed."""

    refused = client.get(
        f"/api/v1/assignments/{linked_paper.assignment.id}/overview",
        headers=auth_headers(identity.viewer),
    )
    assert refused.status_code == 404, refused.text


# --------------------------------------------------------------- result contract
#
# The production defect these tests exist for: two questions were each awarded
# 2/2 by the marking pass, both awards were withheld for human review, the
# submission page said 0 / 0 — and the Results tab said 4 / 4 · 100%.  Withheld
# marks are not awarded marks, and a run that has decided nothing has not scored
# the paper.


def _stored_job(db_session, paper, *, state: str, key: str, submission=None):
    job = CorrectionJob(
        tenant_id=paper.assignment.tenant_id,
        assignment_id=paper.assignment.id,
        submission_id=(submission or paper.submission).id,
        blueprint_version_id=paper.blueprint.id,
        scheme_version_id=paper.scheme_version.id,
        state=state,
        progress=1.0,
        attempts=1,
        idempotency_key=key,
        request_hash="f" * 64,
    )
    db_session.add(job)
    db_session.flush()
    # The API reads through its own session, so a stored row is visible to it
    # only once the fixture's transaction is committed.
    db_session.commit()
    return job


def _stored_result(
    db_session,
    job,
    question_id: str,
    *,
    max_marks: int,
    awarded: int,
    review_required: bool = False,
):
    if review_required:
        status, state = "REVIEW_REQUIRED", "NEEDS_REVIEW"
    elif awarded:
        status, state = "AWARDED", "MARKED"
    else:
        status, state = "ZERO", "CONFIRMED_ZERO"
    row = QuestionResult(
        tenant_id=job.tenant_id,
        job_id=job.id,
        question_id=question_id,
        max_marks=max_marks,
        awarded_marks=awarded,
        status=status,
        processing_state=state,
        confidence=0.99,
        review_required=review_required,
        scheme_concerns=[],
    )
    db_session.add(row)
    db_session.flush()
    db_session.commit()
    return row


def _extra_submission(db_session, assignment, student_ref: str) -> Submission:
    submission = Submission(
        tenant_id=assignment.tenant_id,
        assignment_id=assignment.id,
        student_ref=student_ref,
        status="REGISTERED",
        content_hash="c" * 64,
    )
    db_session.add(submission)
    db_session.flush()
    db_session.commit()
    return submission


def _results(client, auth_headers, user, assignment_id):
    response = client.get(
        f"/api/v1/assignments/{assignment_id}/results", headers=auth_headers(user)
    )
    assert response.status_code == 200, response.text
    return response.json()


def _row_for(body, submission_id):
    return next(row for row in body["items"] if row["submission_id"] == str(submission_id))


def test_withheld_awards_are_never_reported_as_awarded(
    paper, identity, client, auth_headers, db_session
):
    """The exact production shape: 2 + 2 proposed, both withheld."""

    job = _stored_job(db_session, paper, state="REVIEW_REQUIRED", key="withheld")
    _stored_result(db_session, job, "1", max_marks=2, awarded=2, review_required=True)
    _stored_result(db_session, job, "2", max_marks=2, awarded=2, review_required=True)

    row = _row_for(
        _results(client, auth_headers, identity.user_a, paper.assignment.id),
        paper.submission.id,
    )

    assert row["total_awarded"] is None
    assert row["percentage"] is None
    assert row["decided"] == 0
    assert row["undecided"] == 2
    assert row["decided_max"] == 0
    assert row["total_max"] == 4
    assert row["awaiting_review"] == 2
    assert row["state"] == "AWAITING_REVIEW"


def test_decided_and_withheld_marks_are_reported_separately(
    paper, identity, client, auth_headers, db_session
):
    job = _stored_job(db_session, paper, state="REVIEW_REQUIRED", key="mixed")
    _stored_result(db_session, job, "1", max_marks=2, awarded=2)
    _stored_result(db_session, job, "2", max_marks=2, awarded=2, review_required=True)

    row = _row_for(
        _results(client, auth_headers, identity.user_a, paper.assignment.id),
        paper.submission.id,
    )

    # Two marks are decided, two are not; the percentage is over the decided
    # marks only, and the possible total stays a separate number.
    assert row["total_awarded"] == 2
    assert row["decided_max"] == 2
    assert row["percentage"] == 100.0
    assert row["total_max"] == 4
    assert row["decided"] == 1
    assert row["undecided"] == 1
    assert row["state"] == "PARTIALLY_MARKED"


def test_a_fully_marked_paper_reports_its_whole_score(
    paper, identity, client, auth_headers, db_session
):
    job = _stored_job(db_session, paper, state="COMPLETED", key="full")
    _stored_result(db_session, job, "1", max_marks=2, awarded=2)
    _stored_result(db_session, job, "2", max_marks=2, awarded=0)

    row = _row_for(
        _results(client, auth_headers, identity.user_a, paper.assignment.id),
        paper.submission.id,
    )

    assert row["total_awarded"] == 2
    assert row["decided_max"] == 4
    assert row["percentage"] == 50.0
    assert row["decided"] == 2
    assert row["undecided"] == 0
    assert row["state"] == "FULLY_MARKED"


def test_a_failed_run_is_a_failure_not_a_zero(
    paper, identity, client, auth_headers, db_session
):
    _stored_job(
        db_session,
        paper,
        state="FAILED",
        key="failed",
    )

    body = _results(client, auth_headers, identity.user_a, paper.assignment.id)
    row = _row_for(body, paper.submission.id)

    assert row["state"] == "FAILED"
    assert row["total_awarded"] is None
    assert row["percentage"] is None
    assert body["failed"] == 1


def test_a_run_with_no_stored_rows_is_not_scored(
    paper, identity, client, auth_headers, db_session
):
    _stored_job(db_session, paper, state="COMPLETED", key="empty")

    row = _row_for(
        _results(client, auth_headers, identity.user_a, paper.assignment.id),
        paper.submission.id,
    )

    assert row["state"] == "NOT_SCORED"
    assert row["total_awarded"] is None
    assert row["percentage"] is None


def test_each_submission_reports_its_own_completion_state(
    paper, identity, client, auth_headers, db_session
):
    withheld = _extra_submission(db_session, paper.assignment, "student-withheld")
    marked = _extra_submission(db_session, paper.assignment, "student-marked")

    first = _stored_job(db_session, paper, state="REVIEW_REQUIRED", key="one")
    _stored_result(db_session, first, "1", max_marks=2, awarded=2, review_required=True)
    _stored_result(db_session, first, "2", max_marks=2, awarded=2, review_required=True)

    second = _stored_job(
        db_session, paper, state="COMPLETED", key="two", submission=withheld
    )
    _stored_result(db_session, second, "1", max_marks=2, awarded=2)
    _stored_result(db_session, second, "2", max_marks=2, awarded=1)

    third = _stored_job(db_session, paper, state="COMPLETED", key="three", submission=marked)
    _stored_result(db_session, third, "1", max_marks=2, awarded=0)
    _stored_result(db_session, third, "2", max_marks=2, awarded=0)

    body = _results(client, auth_headers, identity.user_a, paper.assignment.id)

    assert _row_for(body, paper.submission.id)["state"] == "AWAITING_REVIEW"
    assert _row_for(body, withheld.id)["state"] == "FULLY_MARKED"
    assert _row_for(body, withheld.id)["total_awarded"] == 3
    assert _row_for(body, marked.id)["state"] == "FULLY_MARKED"
    assert _row_for(body, marked.id)["total_awarded"] == 0


def test_release_state_reaches_the_results_read(
    paper, identity, client, auth_headers, db_session
):
    job = _stored_job(db_session, paper, state="COMPLETED", key="release")
    _stored_result(db_session, job, "1", max_marks=2, awarded=2)
    _stored_result(db_session, job, "2", max_marks=2, awarded=2)

    private = _results(client, auth_headers, identity.user_a, paper.assignment.id)
    assert private["released_at"] is None

    released = client.post(
        f"/api/v1/assignments/{paper.assignment.id}/results/release",
        json={"released": True},
        headers=auth_headers(identity.user_a),
    )
    assert released.status_code == 200, released.text

    published = _results(client, auth_headers, identity.user_a, paper.assignment.id)
    assert published["released_at"] is not None
    # Releasing changes visibility only: the marks are the same rows.
    assert _row_for(published, paper.submission.id)["total_awarded"] == 4


def test_submission_list_uses_the_same_decided_figures(
    paper, identity, client, auth_headers, db_session
):
    job = _stored_job(db_session, paper, state="REVIEW_REQUIRED", key="list")
    _stored_result(db_session, job, "1", max_marks=2, awarded=2, review_required=True)

    response = client.get(
        f"/api/v1/assignments/{paper.assignment.id}/submissions/rows",
        headers=auth_headers(identity.user_a),
    )
    assert response.status_code == 200, response.text
    row = next(
        item
        for item in response.json()["items"]
        if item["submission_id"] == str(paper.submission.id)
    )

    assert row["total_awarded"] is None
    assert row["total_max"] == 0
    assert row["awaiting_review"] == 1


def test_the_assignment_overview_reads_scheme_readiness_in_one_batch(
    paper, identity, client, auth_headers, db_session, monkeypatch
):
    """The overview answers a page of rows without a query per row.

    The measured production outlier was four round trips per assignment over a
    remote pooler.  This pins the batched read: every row is answered by the
    batch, and the single-row path is never entered for a page.
    """

    from app.services import assignment_control as module

    for index in range(5):
        db_session.add(
            Assignment(
                tenant_id=identity.tenant_a.id,
                exam_id=paper.assignment.exam_id,
                name=f"Overview row {index}",
                completion_threshold=0.8,
                review_mode="BALANCED",
                created_by=identity.user_a.id,
                blueprint_version_id=paper.blueprint.id,
                scheme_version_id=paper.scheme_version.id,
            )
        )
    db_session.commit()

    row_by_row = []
    original = module.AssignmentControlService._mark_scheme_state

    def spy(self, assignment):
        row_by_row.append(assignment.id)
        return original(self, assignment)

    monkeypatch.setattr(module.AssignmentControlService, "_mark_scheme_state", spy)

    response = client.get(
        f"/api/v1/workspaces/{identity.tenant_a.id}/assignments/overview",
        headers=auth_headers(identity.user_a),
    )
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert len(items) == 6
    assert row_by_row == []
    assert all(item["mark_scheme"]["ready"] is True for item in items)
    assert all(item["mark_scheme"]["version"] == 1 for item in items)
