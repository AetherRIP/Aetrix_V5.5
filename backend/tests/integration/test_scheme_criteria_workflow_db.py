"""The criteria workflow against PostgreSQL.

The decisions are unit-tested; these tests prove what only a real database
shows: a scheme version with no approved criteria cannot become an assignment,
approving reviewed criteria records the digest the marking gate recomputes, a
properly configured assignment can produce a correction job, and a Classroom
coursework's points cannot disagree with the approved paper.

They need a disposable loopback PostgreSQL (``AETRIX_TEST_DATABASE_URL``); no
Google or model call is made here.
"""

from __future__ import annotations

import json
import pathlib
import uuid
from decimal import Decimal
from typing import Any, cast

import pytest
from app.core.config import get_settings
from app.core.errors import AppError, ErrorCode
from app.core.ids import utcnow
from app.core.security import Principal
from app.correction.scheme_criteria import (
    REASON_CRITERIA_NOT_APPROVED,
    REASON_CRITERIA_RULES_CHANGED,
    criteria_rules_hash,
)
from app.db.extraction_models import ExtractionJob
from app.db.models import (
    Assignment,
    ClassroomAllocation,
    ClassroomClass,
    ClassroomCourseworkLink,
    ExamBlueprintVersion,
    MarkingCriterion,
    MarkScheme,
    MarkSchemeVersion,
    Submission,
)
from app.jobs.service import JobService
from app.prompts.registry import PromptRegistry
from app.schemas.api import AssignmentCreate, CorrectionCreate
from app.schemas.classroom_integration import CourseworkCreate
from app.services.classroom_assignments import ClassroomCourseworkService
from app.services.exams import AssignmentService
from app.services.scheme_criteria import (
    SchemeCriteriaService,
    readiness_of_assignment,
)
from app.storage import build_storage
from sqlalchemy import func, select

from tests.support import FakeProvider, make_pdf, run_extraction_job

pytestmark = pytest.mark.integration

COURSE_ID = "600100"
PROMPTS = pathlib.Path(__file__).resolve().parents[2] / "prompts"


def _principal(identity) -> Principal:
    return Principal(
        user_id=identity.user_a.id,
        tenant_id=identity.tenant_a.id,
        subject=identity.user_a.subject,
        role="OWNER",
    )


def _approval_only_service(db_session) -> SchemeCriteriaService:
    """The service as the approval screen uses it.

    ``approve`` reads rows, re-validates them and writes the review trail; it
    never calls a provider, so the transcription collaborators are placeholders.
    """

    settings = get_settings()
    return SchemeCriteriaService(
        db_session,
        settings,
        build_storage(settings),
        registry=cast(Any, PromptRegistry(PROMPTS)),
        provider_calls=cast(Any, None),
    )


def _scheme_version_without_approval(db_session, identity, paper) -> MarkSchemeVersion:
    """An approved-document scheme version with rows but no criteria review."""

    scheme = MarkScheme(
        tenant_id=identity.tenant_a.id,
        exam_id=paper.exam.id,
        title="Unreviewed scheme",
    )
    db_session.add(scheme)
    db_session.flush()
    version = MarkSchemeVersion(
        tenant_id=identity.tenant_a.id,
        mark_scheme_id=scheme.id,
        version=1,
        status="APPROVED",
        source="FIXTURE",
        content_hash="c" * 64,
        approved_at=utcnow(),
    )
    db_session.add(version)
    db_session.flush()

    source_rows = list(
        db_session.scalars(
            select(MarkingCriterion).where(
                MarkingCriterion.scheme_version_id == paper.scheme_version.id
            )
        )
    )
    db_session.add_all(
        [
            MarkingCriterion(
                tenant_id=identity.tenant_a.id,
                scheme_version_id=version.id,
                blueprint_version_id=paper.blueprint.id,
                question_id=row.question_id,
                code=row.code,
                ordinal=row.ordinal,
                marks=row.marks,
                description=row.description,
                dependencies=list(row.dependencies),
                alternatives=list(row.alternatives),
                source_ref=dict(row.source_ref),
                source_page=row.source_page,
                source_quote=row.source_quote,
            )
            for row in source_rows
        ]
    )
    db_session.commit()
    return version


def _allocated_course(db_session, identity) -> ClassroomClass:
    classroom = ClassroomClass(
        course_id=COURSE_ID,
        name="Year 10 Algebra",
        section="A",
        course_state="ACTIVE",
        verification="VERIFIED",
        source="google_classroom",
        owner_email="central@example.org",
        teacher_name="Central Account",
        synced_at=utcnow(),
        created_by_subject="operator",
    )
    db_session.add(classroom)
    db_session.flush()
    db_session.add(
        ClassroomAllocation(
            classroom_class_id=classroom.id,
            workspace_id=identity.tenant_a.id,
            course_id=COURSE_ID,
            class_name="Year 10 Algebra",
            workspace_name="Alpha",
            status="ACTIVE",
            origin="ALLOCATE",
            allocated_by_subject="operator",
            allocated_at=utcnow(),
        )
    )
    db_session.commit()
    return classroom


# -- the assignment gate ------------------------------------------------------
def test_an_assignment_is_refused_until_its_criteria_are_approved(
    db_session, identity, paper
) -> None:
    version = _scheme_version_without_approval(db_session, identity, paper)

    with pytest.raises(AppError) as raised:
        AssignmentService(db_session).create(
            _principal(identity),
            AssignmentCreate(
                exam_id=paper.exam.id,
                blueprint_version_id=paper.blueprint.id,
                scheme_version_id=version.id,
                name="Never markable",
            ),
            allow_unassigned=True,
        )

    assert raised.value.code is ErrorCode.ASSIGNMENT_NOT_READY
    assert raised.value.details["reason"] == REASON_CRITERIA_NOT_APPROVED


def test_a_scheme_from_another_paper_cannot_configure_an_assignment(
    db_session, identity, paper
) -> None:
    from app.db.models import Exam

    other_exam = Exam(tenant_id=identity.tenant_a.id, title="Another paper")
    db_session.add(other_exam)
    db_session.flush()
    other_scheme = MarkScheme(
        tenant_id=identity.tenant_a.id, exam_id=other_exam.id, title="Other scheme"
    )
    db_session.add(other_scheme)
    db_session.flush()
    other_version = MarkSchemeVersion(
        tenant_id=identity.tenant_a.id,
        mark_scheme_id=other_scheme.id,
        version=1,
        status="APPROVED",
        source="FIXTURE",
        content_hash="d" * 64,
        approved_at=utcnow(),
    )
    db_session.add(other_version)
    db_session.commit()

    with pytest.raises(AppError) as raised:
        AssignmentService(db_session).create(
            _principal(identity),
            AssignmentCreate(
                exam_id=paper.exam.id,
                blueprint_version_id=paper.blueprint.id,
                scheme_version_id=other_version.id,
                name="Mismatched pair",
            ),
            allow_unassigned=True,
        )

    assert raised.value.code is ErrorCode.NOT_FOUND


# -- review and approval ------------------------------------------------------
def test_approving_reviewed_criteria_records_the_rules_it_covered(
    db_session, identity, paper
) -> None:
    version = _scheme_version_without_approval(db_session, identity, paper)

    approved = _approval_only_service(db_session).approve(
        _principal(identity),
        version.id,
        blueprint_version_id=paper.blueprint.id,
        reason="Reviewed every printed mark point against the approved paper.",
    )

    rows = list(
        db_session.scalars(
            select(MarkingCriterion).where(
                MarkingCriterion.scheme_version_id == version.id
            )
        )
    )
    assert approved.criteria_approved_at is not None
    assert approved.criteria_approved_by == identity.user_a.id
    assert approved.criteria_blueprint_version_id == paper.blueprint.id
    assert approved.criteria_blueprint_hash == paper.blueprint.content_hash
    assert approved.criteria_rules_hash == criteria_rules_hash(
        rows, paper.blueprint.structure
    )


def test_criteria_that_do_not_cover_the_named_blueprint_are_refused(
    db_session, identity, paper
) -> None:
    version = _scheme_version_without_approval(db_session, identity, paper)
    other_blueprint = ExamBlueprintVersion(
        tenant_id=identity.tenant_a.id,
        exam_id=paper.exam.id,
        version=2,
        status="APPROVED",
        structure={"questions": [], "total_marks": 0},
        total_marks=0,
        content_hash="e" * 64,
        approved_at=utcnow(),
        approval_reason="fixture",
    )
    db_session.add(other_blueprint)
    db_session.commit()

    with pytest.raises(AppError) as raised:
        _approval_only_service(db_session).approve(
            _principal(identity),
            version.id,
            blueprint_version_id=other_blueprint.id,
            reason="Approved against the wrong paper on purpose.",
        )

    assert raised.value.code is ErrorCode.CONFLICT
    assert raised.value.details["problems"]


def test_approval_requires_a_reason(db_session, identity, paper) -> None:
    version = _scheme_version_without_approval(db_session, identity, paper)

    with pytest.raises(AppError) as raised:
        _approval_only_service(db_session).approve(
            _principal(identity),
            version.id,
            blueprint_version_id=paper.blueprint.id,
            reason="   ",
        )

    assert raised.value.code is ErrorCode.VALIDATION_ERROR


# -- a properly configured assignment produces a job --------------------------
def test_approved_criteria_let_the_assignment_and_a_correction_job_exist(
    db_session, identity, paper
) -> None:
    version = _scheme_version_without_approval(db_session, identity, paper)
    _approval_only_service(db_session).approve(
        _principal(identity),
        version.id,
        blueprint_version_id=paper.blueprint.id,
        reason="Reviewed and approved against the approved paper.",
    )

    assignment = AssignmentService(db_session).create(
        _principal(identity),
        AssignmentCreate(
            exam_id=paper.exam.id,
            blueprint_version_id=paper.blueprint.id,
            scheme_version_id=version.id,
            name="Workflow assignment",
        ),
        allow_unassigned=True,
    )
    submission = Submission(
        tenant_id=identity.tenant_a.id,
        assignment_id=assignment.id,
        student_ref="student-workflow",
        status="PROCESSED",
        content_hash="f" * 64,
    )
    db_session.add(submission)
    db_session.commit()

    creation = JobService(db_session, get_settings()).create(
        _principal(identity),
        CorrectionCreate(
            assignment_id=assignment.id,
            submission_id=submission.id,
            idempotency_key=f"workflow:{uuid.uuid4()}",
        ),
    )

    assert creation.created is True
    assert creation.job.state == "CREATED"
    assert creation.job.blueprint_version_id == paper.blueprint.id
    assert creation.job.scheme_version_id == version.id


# -- Classroom publication ----------------------------------------------------
def test_coursework_points_must_equal_the_approved_paper_total(
    db_session, identity, paper
) -> None:
    classroom = _allocated_course(db_session, identity)
    service = ClassroomCourseworkService(db_session, get_settings())

    with pytest.raises(AppError) as raised:
        service.create(
            _principal(identity),
            CourseworkCreate(
                assignment_id=paper.assignment.id,
                classroom_class_id=classroom.id,
                title="Smoke coursework",
                max_points=Decimal(6),
            ),
        )

    assert raised.value.code is ErrorCode.CONFLICT
    assert raised.value.details["blueprint_total"] == paper.blueprint.total_marks


def test_coursework_defaults_to_the_approved_paper_total(
    db_session, identity, paper
) -> None:
    classroom = _allocated_course(db_session, identity)

    link = ClassroomCourseworkService(db_session, get_settings()).create(
        _principal(identity),
        CourseworkCreate(
            assignment_id=paper.assignment.id,
            classroom_class_id=classroom.id,
            title="Configured coursework",
        ),
    )

    assert link.max_points == paper.blueprint.total_marks


def test_a_coursework_is_refused_before_its_criteria_are_approved(
    db_session, identity, paper
) -> None:
    version = _scheme_version_without_approval(db_session, identity, paper)
    assignment = Assignment(
        tenant_id=identity.tenant_a.id,
        exam_id=paper.exam.id,
        blueprint_version_id=paper.blueprint.id,
        scheme_version_id=version.id,
        name="Unmarkable assignment",
        completion_threshold=0.8,
        review_mode="BALANCED",
    )
    db_session.add(assignment)
    db_session.commit()
    classroom = _allocated_course(db_session, identity)

    with pytest.raises(AppError) as raised:
        ClassroomCourseworkService(db_session, get_settings()).create(
            _principal(identity),
            CourseworkCreate(
                assignment_id=assignment.id,
                classroom_class_id=classroom.id,
                title="Should not publish",
            ),
        )

    assert raised.value.code is ErrorCode.ASSIGNMENT_NOT_READY
    assert raised.value.details["reason"] == REASON_CRITERIA_NOT_APPROVED


def test_a_stored_coursework_is_refused_at_publication_when_its_criteria_lapse(
    db_session, identity, paper
) -> None:
    """The publish step asks the gate again, not just the draft step.

    A coursework drafted while the criteria were approved must not reach Google
    after that approval lapses.  The refusal happens before any token is
    fetched, so nothing is published and the link stays a draft.
    """

    classroom = _allocated_course(db_session, identity)
    service = ClassroomCourseworkService(db_session, get_settings())
    created = service.create(
        _principal(identity),
        CourseworkCreate(
            assignment_id=paper.assignment.id,
            classroom_class_id=classroom.id,
            title="Lapsed coursework",
        ),
    )
    version = db_session.get(MarkSchemeVersion, paper.scheme_version.id)
    assert version is not None
    version.criteria_approved_at = None
    db_session.commit()

    with pytest.raises(AppError) as raised:
        service.publish(_principal(identity), created.id)

    assert raised.value.code is ErrorCode.ASSIGNMENT_NOT_READY
    assert raised.value.details["reason"] == REASON_CRITERIA_NOT_APPROVED
    stored = db_session.get(ClassroomCourseworkLink, created.id)
    assert stored is not None
    assert stored.state == "DRAFT"
    assert stored.coursework_id is None


def test_a_stored_coursework_whose_points_drifted_is_refused_at_publication(
    db_session, identity, paper
) -> None:
    classroom = _allocated_course(db_session, identity)
    service = ClassroomCourseworkService(db_session, get_settings())
    created = service.create(
        _principal(identity),
        CourseworkCreate(
            assignment_id=paper.assignment.id,
            classroom_class_id=classroom.id,
            title="Drifted coursework",
        ),
    )
    stored = db_session.get(ClassroomCourseworkLink, created.id)
    assert stored is not None
    stored.max_points = Decimal(6)
    db_session.commit()

    with pytest.raises(AppError) as raised:
        service._require_matching_points(stored, paper.blueprint.total_marks)

    assert raised.value.code is ErrorCode.CONFLICT


# -- extraction: only a transcription that covers the paper is stored ---------
def _criteria_payload(*, description_tag: str = "") -> dict[str, Any]:
    """A complete transcription of the fixture paper's seven mark points."""

    def point(question_id: str, code: str, ordinal: int, marks: int) -> dict[str, Any]:
        return {
            "code": code,
            "marks": marks,
            "ordinal": ordinal,
            "description": f"{description_tag}{code} for {question_id}",
            "expected_answer": f"printed answer for {question_id} {code}",
        }

    return {
        "questions": [
            {
                "question_id": "1a",
                "criteria": [point("1a", "M1", 0, 1), point("1a", "A1", 1, 1)],
            },
            {
                "question_id": "1b",
                "criteria": [
                    point("1b", "M1", 0, 1),
                    point("1b", "M2", 1, 1),
                    point("1b", "A1", 2, 1),
                ],
            },
            {
                "question_id": "2",
                "criteria": [point("2", "M1", 0, 2), point("2", "A1", 1, 3)],
            },
        ],
        "total_marks": 10,
    }


def _uploaded_scheme(
    client, headers, exam_id, *, title: str = "Scanned scheme"
) -> uuid.UUID:
    """A real uploaded mark scheme, processed and ready to transcribe.

    The durable path renders the document's stored pages when the worker starts,
    so the scheme has to exist the way a teacher's upload exists instead of as a
    stub object the old synchronous service could be handed.
    """

    upload = client.post(
        f"/api/v1/exams/{exam_id}/schemes",
        headers=headers,
        data={"title": title},
        files={
            "file": (
                "scheme.pdf",
                make_pdf(["Question 1 Page 1 of 1"]),
                "application/pdf",
            )
        },
    )
    assert upload.status_code == 201, upload.text
    version_id = uuid.UUID(upload.json()["version"]["id"])
    approved = client.post(
        f"/api/v1/schemes/{version_id}/approve",
        headers=headers,
        json={"reason": "checked"},
    )
    assert approved.status_code == 200, approved.text
    return version_id


def _start_criteria_job(
    client,
    headers,
    version_id: uuid.UUID,
    blueprint_version_id: uuid.UUID,
    *,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Start a transcription and require the durable contract: 202 and a job."""

    body: dict[str, Any] = {"blueprint_version_id": str(blueprint_version_id)}
    if idempotency_key is not None:
        body["idempotency_key"] = idempotency_key
    response = client.post(
        f"/api/v1/schemes/{version_id}/criteria/extractions",
        headers=headers,
        json=body,
    )
    assert response.status_code == 202, response.text
    accepted = response.json()
    assert accepted["status"] == "ACCEPTED"
    return accepted


def _run_worker(client, session_factory, payload: dict[str, Any]) -> FakeProvider:
    """One worker pass with a fixture reply, as the queue would run it."""

    provider = FakeProvider(json.dumps(payload))
    run_extraction_job(session_factory, client.app.state.settings, provider)
    return provider


def _job(client, headers, job_id: str) -> dict[str, Any]:
    """The job as a polling browser reads it: stored state, batches, events."""

    response = client.get(f"/api/v1/extraction-jobs/{job_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _refusal(job: dict[str, Any]) -> dict[str, Any]:
    """The refusal the job itself recorded, so the reason is not inferred."""

    failures = [event for event in job["events"] if event["to_state"] == "FAILED"]
    assert failures, job
    return failures[-1]["detail"]


def _stored_rows(db_session, version: MarkSchemeVersion) -> list[MarkingCriterion]:
    return list(
        db_session.scalars(
            select(MarkingCriterion).where(
                MarkingCriterion.scheme_version_id == version.id
            )
        )
    )


def test_extraction_stores_the_rows_that_cover_the_paper(
    client, session_factory, db_session, identity, paper, auth_headers, provider_credential
) -> None:
    headers = auth_headers(identity.user_a)
    version_id = _uploaded_scheme(client, headers, paper.exam.id)

    accepted = _start_criteria_job(client, headers, version_id, paper.blueprint.id)
    assert accepted["created"] is True
    queued = accepted["job"]
    assert queued["state"] == "QUEUED"
    assert queued["extraction_type"] == "CRITERIA"
    assert queued["prompt_id"] == "scheme_criteria_extraction"
    assert queued["blueprint_version_id"] == str(paper.blueprint.id)
    # Nothing has been read at the moment the browser is told to poll.
    assert queued["batch_count"] == 0
    assert queued["completed_batches"] == 0
    assert queued["plan"] == {}
    assert len(queued["source_document_hash"]) == 64

    # A repeated click is the same job, not a second transcription to pay for.
    repeated = _start_criteria_job(client, headers, version_id, paper.blueprint.id)
    assert repeated["created"] is False
    assert repeated["job"]["id"] == queued["id"]

    provider = _run_worker(client, session_factory, _criteria_payload())

    job = _job(client, headers, queued["id"])
    assert job["state"] == "SUCCEEDED", job
    assert job["batch_count"] == 1
    assert job["completed_batches"] == 1
    assert job["result_summary"]["kind"] == "CRITERIA"
    assert job["result_summary"]["criteria"] == 7
    assert job["result_summary"]["complete"] is True
    assert job["result_summary"]["total_marks"] == 10
    # The registered prompt is what was asked for, not an inline string.
    prompt = PromptRegistry(PROMPTS).load("scheme_criteria_extraction")
    assert job["prompt_version"] == prompt.version
    assert job["prompt_hash"] == prompt.content_hash
    batch = job["batches"][0]
    assert batch["state"] == "SUCCEEDED"
    assert (batch["first_page"], batch["last_page"]) == (1, 1)
    assert batch["prompt_version"] == prompt.version
    assert batch["model"] == provider.requests[0].model
    assert batch["usage_id"] is not None
    # One batch, one request: the job did not silently re-send.
    assert len(provider.requests) == 1

    db_session.expire_all()
    version = db_session.get(MarkSchemeVersion, version_id)
    assert version is not None
    stored = _stored_rows(db_session, version)
    assert len(stored) == 7
    by_question: dict[str, int] = {}
    for row in stored:
        by_question[row.question_id] = by_question.get(row.question_id, 0) + row.marks
    assert by_question == {"1a": 2, "1b": 3, "2": 5}
    # The scheme's printed answer survives transcription; it is part of the
    # rules the digest and the marking comparison use.
    answers = {(row.question_id, row.code): row.expected_answer for row in stored}
    assert answers[("1a", "M1")] == "printed answer for 1a M1"
    assert all(answers.values())
    # Transcription is not approval: the review trail stays empty.
    assert version.criteria_approved_at is None
    assert version.criteria_rules_hash is None


def test_an_incomplete_extraction_stores_nothing(
    client, session_factory, db_session, identity, paper, auth_headers, provider_credential
) -> None:
    headers = auth_headers(identity.user_a)
    version_id = _uploaded_scheme(client, headers, paper.exam.id)
    accepted = _start_criteria_job(client, headers, version_id, paper.blueprint.id)

    payload = _criteria_payload()
    payload["questions"] = payload["questions"][:-1]  # question 2 is missing
    provider = _run_worker(client, session_factory, payload)

    job = _job(client, headers, accepted["job"]["id"])
    assert job["state"] == "FAILED"
    assert job["error_code"] == ErrorCode.EXTRACTION_INVALID.value
    assert job["failure_class"] == "VALIDATION"
    assert job["retryable"] is False
    assert job["result_summary"] == {}
    assert job["result_blueprint_version_id"] is None
    # The validator's own finding travels in the job, naming what to fix.
    assert _refusal(job)["details"]["problems"]
    assert provider.requests  # the transcription was attempted
    db_session.expire_all()
    version = db_session.get(MarkSchemeVersion, version_id)
    assert _stored_rows(db_session, version) == []


def test_a_refused_re_extraction_leaves_the_approved_rows_untouched(
    client, session_factory, db_session, identity, paper, auth_headers, provider_credential
) -> None:
    headers = auth_headers(identity.user_a)
    version_id = _uploaded_scheme(client, headers, paper.exam.id)
    first = _start_criteria_job(client, headers, version_id, paper.blueprint.id)
    _run_worker(client, session_factory, _criteria_payload())
    assert _job(client, headers, first["job"]["id"])["state"] == "SUCCEEDED"

    _approval_only_service(db_session).approve(
        _principal(identity),
        version_id,
        blueprint_version_id=paper.blueprint.id,
        reason="Reviewed the printed mark points.",
    )
    db_session.expire_all()
    version = db_session.get(MarkSchemeVersion, version_id)
    before = sorted(row.id for row in _stored_rows(db_session, version))

    payload = _criteria_payload(description_tag="second pass ")
    payload["questions"] = payload["questions"][:-1]
    second = _start_criteria_job(
        client,
        headers,
        version_id,
        paper.blueprint.id,
        idempotency_key=f"second-pass:{uuid.uuid4()}",
    )
    assert second["job"]["id"] != first["job"]["id"]
    _run_worker(client, session_factory, payload)

    job = _job(client, headers, second["job"]["id"])
    assert job["state"] == "FAILED"
    assert job["error_code"] == ErrorCode.EXTRACTION_INVALID.value
    db_session.expire_all()
    version = db_session.get(MarkSchemeVersion, version_id)
    assert sorted(row.id for row in _stored_rows(db_session, version)) == before
    assert version.criteria_approved_at is not None
    assert readiness_of_assignment(
        db_session,
        tenant_id=identity.tenant_a.id,
        blueprint_version_id=paper.blueprint.id,
        scheme_version_id=version.id,
    ).ready


def test_re_extraction_replaces_the_rows_and_clears_the_approval(
    client, session_factory, db_session, identity, paper, auth_headers, provider_credential
) -> None:
    headers = auth_headers(identity.user_a)
    version_id = _uploaded_scheme(client, headers, paper.exam.id)
    first = _start_criteria_job(client, headers, version_id, paper.blueprint.id)
    _run_worker(client, session_factory, _criteria_payload())
    assert _job(client, headers, first["job"]["id"])["state"] == "SUCCEEDED"

    _approval_only_service(db_session).approve(
        _principal(identity),
        version_id,
        blueprint_version_id=paper.blueprint.id,
        reason="Reviewed the printed mark points.",
    )
    db_session.expire_all()
    version = db_session.get(MarkSchemeVersion, version_id)
    before = sorted(row.id for row in _stored_rows(db_session, version))

    # An explicit key is how a person asks for the work again before the
    # document changes; the derived key would collapse onto the finished job.
    second = _start_criteria_job(
        client,
        headers,
        version_id,
        paper.blueprint.id,
        idempotency_key=f"re-transcribed:{uuid.uuid4()}",
    )
    assert second["created"] is True
    _run_worker(
        client, session_factory, _criteria_payload(description_tag="re-transcribed ")
    )
    assert _job(client, headers, second["job"]["id"])["state"] == "SUCCEEDED"

    db_session.expire_all()
    version = db_session.get(MarkSchemeVersion, version_id)
    rows = _stored_rows(db_session, version)
    assert len(rows) == 7
    # Replaced, not appended: the old identities are gone.
    assert not (set(before) & {row.id for row in rows})
    assert all(row.description.startswith("re-transcribed ") for row in rows)
    assert version.criteria_approved_at is None
    assert version.criteria_approved_by is None
    assert version.criteria_approval_reason is None
    assert version.criteria_blueprint_version_id is None
    assert version.criteria_rules_hash is None
    verdict = readiness_of_assignment(
        db_session,
        tenant_id=identity.tenant_a.id,
        blueprint_version_id=paper.blueprint.id,
        scheme_version_id=version.id,
    )
    assert not verdict.ready
    assert verdict.reason == REASON_CRITERIA_NOT_APPROVED


# -- a changed rule invalidates the approval ----------------------------------
def test_a_criterion_changed_after_approval_blocks_the_assignment(
    client, session_factory, db_session, identity, paper, auth_headers, provider_credential
) -> None:
    headers = auth_headers(identity.user_a)
    version_id = _uploaded_scheme(client, headers, paper.exam.id)
    started = _start_criteria_job(client, headers, version_id, paper.blueprint.id)
    _run_worker(client, session_factory, _criteria_payload())
    assert _job(client, headers, started["job"]["id"])["state"] == "SUCCEEDED"

    _approval_only_service(db_session).approve(
        _principal(identity),
        version_id,
        blueprint_version_id=paper.blueprint.id,
        reason="Reviewed the printed mark points.",
    )
    db_session.expire_all()
    version = db_session.get(MarkSchemeVersion, version_id)
    row = _stored_rows(db_session, version)[0]
    row.description = "edited after the review"
    db_session.commit()

    verdict = readiness_of_assignment(
        db_session,
        tenant_id=identity.tenant_a.id,
        blueprint_version_id=paper.blueprint.id,
        scheme_version_id=version.id,
    )
    assert not verdict.ready
    assert verdict.reason == REASON_CRITERIA_RULES_CHANGED

    with pytest.raises(AppError) as raised:
        AssignmentService(db_session).create(
            _principal(identity),
            AssignmentCreate(
                exam_id=paper.exam.id,
                blueprint_version_id=paper.blueprint.id,
                scheme_version_id=version.id,
                name="Edited criteria",
            ),
            allow_unassigned=True,
        )

    assert raised.value.code is ErrorCode.ASSIGNMENT_NOT_READY
    assert raised.value.details["reason"] == REASON_CRITERIA_RULES_CHANGED


# -- tenant boundaries --------------------------------------------------------
def _other_principal(identity) -> Principal:
    return Principal(
        user_id=identity.user_b.id,
        tenant_id=identity.tenant_b.id,
        subject=identity.user_b.subject,
        role="OWNER",
    )


def test_another_tenant_cannot_read_or_approve_the_criteria(
    client, session_factory, db_session, identity, paper, auth_headers, provider_credential
) -> None:
    headers = auth_headers(identity.user_a)
    version_id = _uploaded_scheme(client, headers, paper.exam.id)
    started = _start_criteria_job(client, headers, version_id, paper.blueprint.id)
    _run_worker(client, session_factory, _criteria_payload())
    assert _job(client, headers, started["job"]["id"])["state"] == "SUCCEEDED"

    service = _approval_only_service(db_session)
    # Both reads are tenant-scoped, so the other workspace reads no criteria at
    # all rather than reading this workspace's.
    assert service.criteria(identity.tenant_b.id, version_id) == []
    with pytest.raises(AppError) as get_refused:
        service.get_version(identity.tenant_b.id, version_id)
    with pytest.raises(AppError) as approve_refused:
        service.approve(
            _other_principal(identity),
            version_id,
            blueprint_version_id=paper.blueprint.id,
            reason="Approved from the wrong workspace.",
        )
    for raised in (get_refused, approve_refused):
        assert raised.value.code is ErrorCode.NOT_FOUND
    db_session.expire_all()
    version = db_session.get(MarkSchemeVersion, version_id)
    assert version.criteria_approved_at is None
    assert len(_stored_rows(db_session, version)) == 7
    assert service.criteria(identity.tenant_a.id, version_id)


def test_another_tenant_cannot_extract_against_a_foreign_blueprint(
    client, db_session, identity, paper, auth_headers
) -> None:
    headers = auth_headers(identity.user_a)
    version_id = _uploaded_scheme(client, headers, paper.exam.id)

    # The other workspace cannot queue work against this scheme at all: the job
    # service refuses before a row is written, so no provider request can follow.
    refused = client.post(
        f"/api/v1/schemes/{version_id}/criteria/extractions",
        headers=auth_headers(identity.user_b),
        json={"blueprint_version_id": str(paper.blueprint.id)},
    )

    assert refused.status_code == 404, refused.text
    assert refused.json()["error"]["code"] == "NOT_FOUND"
    assert db_session.scalar(
        select(func.count())
        .select_from(ExtractionJob)
        .where(ExtractionJob.tenant_id == identity.tenant_b.id)
    ) == 0
    version = db_session.get(MarkSchemeVersion, version_id)
    assert _stored_rows(db_session, version) == []


def test_another_tenant_cannot_build_an_assignment_or_coursework(
    db_session, identity, paper
) -> None:
    classroom = _allocated_course(db_session, identity)

    with pytest.raises(AppError) as assignment_refused:
        AssignmentService(db_session).create(
            _other_principal(identity),
            AssignmentCreate(
                exam_id=paper.exam.id,
                blueprint_version_id=paper.blueprint.id,
                scheme_version_id=paper.scheme_version.id,
                name="Foreign assignment",
            ),
            allow_unassigned=True,
        )
    with pytest.raises(AppError) as coursework_refused:
        ClassroomCourseworkService(db_session, get_settings()).create(
            _other_principal(identity),
            CourseworkCreate(
                assignment_id=paper.assignment.id,
                classroom_class_id=classroom.id,
                title="Foreign coursework",
            ),
        )

    assert assignment_refused.value.code is ErrorCode.NOT_FOUND
    assert coursework_refused.value.code is ErrorCode.NOT_FOUND
