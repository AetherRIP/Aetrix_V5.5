"""A reviewer's disposition affects the next run only for the exact inputs.

These tests drive the pipeline's own reconciliation entry points: the stored
decision is read, its suppression key is compared with the inputs this job
compared, and only a match removes the finding's blocking effect.  Nothing here
rewrites the stored finding or an earlier job's awards.
"""

from __future__ import annotations

import uuid

from app.core.config import get_settings
from app.core.security import Principal
from app.correction import reconciliation, resolutions
from app.correction.aetrix.pipeline import AetrixPipeline, _reconciliation_identity
from app.db.models import ReconciliationFindingRecord
from app.jobs.service import JobService
from app.schemas.api import CorrectionCreate
from sqlalchemy import select


def _principal(user) -> Principal:
    return Principal(
        user_id=user.id, tenant_id=user.tenant_id, subject=user.subject, role=user.role
    )


def _job(db_session, paper, identity):
    return JobService(db_session, get_settings()).create(
        _principal(identity.user_a),
        CorrectionCreate(
            assignment_id=paper.assignment.id,
            submission_id=paper.submission.id,
            idempotency_key=f"resolution-{uuid.uuid4().hex[:12]}",
        ),
    ).job


def _key(paper, *, code="PAPER_QUESTION_ABSENT", subject="1", scheme_hash=None):
    return resolutions.suppression_key(
        scheme_version_id=paper.scheme_version.id,
        blueprint_version_id=paper.blueprint.id,
        scheme_content_hash=(
            paper.scheme_version.content_hash if scheme_hash is None else scheme_hash
        ),
        blueprint_content_hash=paper.blueprint.content_hash,
        code=code,
        subject=subject,
    )


def _finding_row(
    db_session,
    paper,
    identity,
    job,
    *,
    disposition: str,
    suppression_key: str | None,
    code: str = "PAPER_QUESTION_ABSENT",
    subject: str = "1",
):
    row = ReconciliationFindingRecord(
        tenant_id=identity.tenant_a.id,
        scheme_version_id=paper.scheme_version.id,
        blueprint_version_id=paper.blueprint.id,
        last_job_id=job.id,
        subject=subject,
        question_id=subject or None,
        code=code,
        source_identity=_reconciliation_identity(
            db_session, job, code=code, subject=subject, paper_hash="p" * 64
        ),
        scope="QUESTION" if subject else "PAPER",
        severity="BLOCKING",
        blocking=True,
        message="Question 1 is absent from the question paper.",
        detail={"outcome": "CONFIRMED_DISCREPANCY"},
        resolution_status=resolutions.STATUS_FOR_DISPOSITION[disposition],
        disposition=disposition,
        suppression_key=suppression_key,
        resolution_note="reviewed",
    )
    db_session.add(row)
    db_session.commit()
    return row


def _blocking_report(question_id: str = "1") -> reconciliation.ReconciliationReport:
    finding = reconciliation.ReconciliationFinding(
        code=reconciliation.CODE_PAPER_QUESTION_ABSENT,
        message="Question 1 is absent from the question paper.",
        scope=reconciliation.SCOPE_QUESTION,
        severity=reconciliation.SEVERITY_BLOCKING,
        question_ids=(question_id,),
        pages=(1,),
        detail={"outcome": "CONFIRMED_DISCREPANCY"},
    )
    return reconciliation.ReconciliationReport(
        findings=(finding,),
        readiness=reconciliation.READINESS_QUESTION_REVIEW,
        matched=("2",),
        paper_total=5,
        scheme_total=5,
        held_questions=(question_id,),
        paper_hold=False,
    )


def test_a_false_positive_stops_blocking_the_same_inputs(
    db_session, identity, paper
) -> None:
    job = _job(db_session, paper, identity)
    _finding_row(
        db_session,
        paper,
        identity,
        job,
        disposition=resolutions.DISPOSITION_FALSE_POSITIVE,
        suppression_key=_key(paper),
    )

    effective, suppressed = AetrixPipeline()._apply_resolutions(
        db_session, job, _blocking_report(), paper_hash="p" * 64
    )

    assert effective.blocking == ()
    assert effective.held_questions == ()
    assert effective.readiness == reconciliation.READINESS_READY
    assert suppressed == [
        {
            "finding_id": suppressed[0]["finding_id"],
            "code": "PAPER_QUESTION_ABSENT",
            "subject": "1",
            "disposition": "FALSE_POSITIVE",
        }
    ]


def test_a_dismissal_does_not_survive_a_changed_scheme_version(
    db_session, identity, paper
) -> None:
    job = _job(db_session, paper, identity)
    # The dismissal was recorded against different scheme content.
    row = _finding_row(
        db_session,
        paper,
        identity,
        job,
        disposition=resolutions.DISPOSITION_FALSE_POSITIVE,
        suppression_key=_key(paper, scheme_hash="z" * 64),
    )
    row.source_identity = _reconciliation_identity(
        db_session,
        job,
        code=row.code,
        subject=row.subject,
        paper_hash="z" * 64,
    )
    db_session.commit()

    effective, suppressed = AetrixPipeline()._apply_resolutions(
        db_session, job, _blocking_report(), paper_hash="p" * 64
    )

    assert effective.held_questions == ("1",)
    assert suppressed == []


def test_a_confirmed_defect_keeps_blocking_even_with_a_key(
    db_session, identity, paper
) -> None:
    job = _job(db_session, paper, identity)
    _finding_row(
        db_session,
        paper,
        identity,
        job,
        disposition=resolutions.DISPOSITION_CONFIRMED,
        suppression_key=_key(paper),
    )

    effective, suppressed = AetrixPipeline()._apply_resolutions(
        db_session, job, _blocking_report(), paper_hash="p" * 64
    )

    assert effective.held_questions == ("1",)
    assert suppressed == []


def test_an_accepted_exception_suppresses_its_own_scope_only(
    db_session, identity, paper
) -> None:
    job = _job(db_session, paper, identity)
    _finding_row(
        db_session,
        paper,
        identity,
        job,
        disposition=resolutions.DISPOSITION_ACCEPTED_EXCEPTION,
        suppression_key=_key(paper, subject="1"),
    )

    # The same report, but the blocking finding is about question 2.
    effective, _ = AetrixPipeline()._apply_resolutions(
        db_session, job, _blocking_report(question_id="2"), paper_hash="p" * 64
    )

    assert effective.held_questions == ("2",)


def test_a_recurrence_keeps_the_stored_disposition(db_session, identity, paper) -> None:
    job = _job(db_session, paper, identity)
    row = _finding_row(
        db_session,
        paper,
        identity,
        job,
        disposition=resolutions.DISPOSITION_FALSE_POSITIVE,
        suppression_key=_key(paper),
    )
    stored_disposition = row.disposition
    stored_key = row.suppression_key

    AetrixPipeline()._persist_reconciliation(
        db_session, job, _blocking_report(), paper_hash="p" * 64
    )
    db_session.commit()

    refreshed = db_session.scalar(
        select(ReconciliationFindingRecord).where(
            ReconciliationFindingRecord.id == row.id
        )
    )
    assert refreshed is not None
    # A later run re-observing the finding must not silently reopen or erase the
    # reviewer's decision.
    assert refreshed.disposition == stored_disposition
    assert refreshed.suppression_key == stored_key
    assert refreshed.observed_count >= 2


def test_a_changed_paper_creates_a_new_finding_and_keeps_the_dismissal(
    db_session, identity, paper
) -> None:
    job = _job(db_session, paper, identity)
    first = _finding_row(
        db_session,
        paper,
        identity,
        job,
        disposition=resolutions.DISPOSITION_FALSE_POSITIVE,
        suppression_key=_key(paper),
    )
    report = _blocking_report()

    # 3. The same paper re-observed: reuse the row and count the recurrence.
    AetrixPipeline()._persist_reconciliation(
        db_session, job, report, paper_hash="p" * 64
    )
    db_session.commit()
    assert first.observed_count == 2
    assert first.disposition == resolutions.DISPOSITION_FALSE_POSITIVE

    # 4-9. The paper is re-ingested: same scheme, same blueprint, same question
    # number and code, but different evidence.
    AetrixPipeline()._persist_reconciliation(
        db_session, job, report, paper_hash="q" * 64
    )
    db_session.commit()
    rows = list(
        db_session.scalars(
            select(ReconciliationFindingRecord).order_by(
                ReconciliationFindingRecord.created_at,
                ReconciliationFindingRecord.id,
            )
        )
    )
    assert len(rows) == 2, "a changed paper must not reuse the dismissed row"
    old, new = rows
    assert old.id == first.id
    assert old.disposition == resolutions.DISPOSITION_FALSE_POSITIVE
    assert new.disposition is None
    assert new.resolution_status == "OPEN"
    assert new.blocking is True
    assert new.observed_count == 1

    # 10. Re-running the new paper reuses the new row, not a third one.
    AetrixPipeline()._persist_reconciliation(
        db_session, job, report, paper_hash="q" * 64
    )
    db_session.commit()
    assert new.observed_count == 2
    assert len(list(db_session.scalars(select(ReconciliationFindingRecord)))) == 2

    # The old dismissal still does not suppress the new paper's finding.
    effective, suppressed = AetrixPipeline()._apply_resolutions(
        db_session, job, report, paper_hash="q" * 64
    )
    assert effective.held_questions == ("1",)
    assert suppressed == []
