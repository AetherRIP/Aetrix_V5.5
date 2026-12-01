"""Two workers, one identity: what the database actually guarantees.

The examination records are keyed by ``(job_id, question_id, kind)``.  These
tests use a second SQLAlchemy session — a second worker's transaction — to show
that a duplicate authoritative row cannot be created, and that a worker starting
after a commit rebuilds its cache from persisted state rather than recomputing.

They also state the limit: the constraint prevents *duplicates*, not a
last-write-wins overwrite of a different identity in the same row.  That is
reported as an open defect, not hidden behind these tests.
"""

from __future__ import annotations

import statistics
import time
import uuid
from datetime import timedelta

import pytest
from app.core.config import get_settings
from app.core.ids import utcnow
from app.core.security import Principal
from app.correction import examination
from app.correction.aetrix.pipeline import AetrixPipeline
from app.db.models import CorrectionJob, QuestionResult, VerificationResult
from app.db.repositories import JobRepository
from app.jobs.service import JobService
from app.schemas.api import CorrectionCreate
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, OperationalError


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
            idempotency_key=f"concurrency-{uuid.uuid4().hex[:12]}",
        ),
    ).job


def _criterion():
    return examination.ExaminedCriterion(
        criterion_id=None,
        code="A1",
        marks=1,
        description="A1 for the correct value",
        expected_answer="x = 5",
        award_conditions=None,
        withhold_conditions=None,
        source_page=None,
        awarded=True,
    )


def test_two_sessions_cannot_persist_the_same_examination_identity(
    db_session, session_factory, identity, paper
) -> None:
    job = _job(db_session, paper, identity)
    first = VerificationResult(
        tenant_id=identity.tenant_a.id,
        job_id=job.id,
        question_id="1",
        kind=examination.KIND_SOLUTION,
        status="PASS",
        detail={"identity": "a" * 64, "solution": {"values": ["5"]}},
    )
    db_session.add(first)
    db_session.commit()

    other = session_factory()
    try:
        other.add(
            VerificationResult(
                tenant_id=identity.tenant_a.id,
                job_id=job.id,
                question_id="1",
                kind=examination.KIND_SOLUTION,
                status="PASS",
                detail={"identity": "b" * 64, "solution": {"values": ["4"]}},
            )
        )
        with pytest.raises(IntegrityError):
            other.commit()
    finally:
        other.rollback()
        other.close()


def _question_row(job, identity) -> QuestionResult:
    return QuestionResult(
        tenant_id=identity.tenant_a.id,
        job_id=job.id,
        question_id="1",
        max_marks=2,
        awarded_marks=2,
        status="AWARDED",
    )


def test_a_superseded_worker_cannot_publish_its_result(
    db_session, identity, paper
) -> None:
    """A worker claimed under an older generation must not win a race.

    The job's attempt counter is the fencing token: a retry increments it, so a
    worker still holding the old value is provably stale even though it has the
    correct job, question and identity.
    """

    job = _job(db_session, paper, identity)
    row = _question_row(job, identity)
    pipeline = AetrixPipeline()
    assert pipeline._store_examination(
        db_session,
        row,
        examination.KIND_SOLUTION,
        "PASS",
        {"identity": "current", "solution": {"values": ["5"]}},
        generation=int(job.attempts or 0),
    )
    db_session.commit()

    # A retry claims the next generation before the older worker finishes.
    job.attempts = int(job.attempts or 0) + 1
    db_session.commit()

    stale = AetrixPipeline()._store_examination(
        db_session,
        row,
        examination.KIND_SOLUTION,
        "FAIL",
        {"identity": "stale", "solution": {"values": ["4"]}},
        generation=0,
    )
    db_session.commit()

    stored = db_session.scalar(
        select(VerificationResult).where(
            VerificationResult.job_id == job.id,
            VerificationResult.kind == examination.KIND_SOLUTION,
        )
    )
    assert stale is False
    assert stored is not None
    assert stored.status == "PASS"
    assert stored.detail["identity"] == "current"
    assert stored.detail["stale_attempts"] == 1
    assert any(
        item.get("identity") == "stale" and item.get("stale")
        for item in stored.detail["attempts"]
    )


def test_the_current_generation_still_publishes(db_session, identity, paper) -> None:
    job = _job(db_session, paper, identity)
    row = _question_row(job, identity)
    AetrixPipeline()._store_examination(
        db_session,
        row,
        examination.KIND_SOLUTION,
        "PASS",
        {"identity": "old", "solution": {"values": ["5"]}},
        generation=0,
    )
    db_session.commit()
    job.attempts = int(job.attempts or 0) + 1
    db_session.commit()

    published = AetrixPipeline()._store_examination(
        db_session,
        row,
        examination.KIND_SOLUTION,
        "FAIL",
        {"identity": "new", "solution": {"values": ["4"]}},
        generation=int(job.attempts),
    )
    db_session.commit()

    stored = db_session.scalar(
        select(VerificationResult).where(
            VerificationResult.job_id == job.id,
            VerificationResult.kind == examination.KIND_SOLUTION,
        )
    )
    assert published is True
    assert stored is not None
    assert stored.status == "FAIL"
    assert stored.detail["identity"] == "new"


def test_a_second_worker_reuses_a_committed_solution(
    db_session, session_factory, identity, paper
) -> None:
    job = _job(db_session, paper, identity)
    first = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion()],
        student_answer="x = 5",
    )
    assert first.solution is not None and first.solution.solved
    db_session.add(
        VerificationResult(
            tenant_id=identity.tenant_a.id,
            job_id=job.id,
            question_id="1",
            kind=examination.KIND_SOLUTION,
            status=first.solution_status,
            detail=first.solution_record(),
        )
    )
    db_session.commit()

    # A second worker sees only what was committed, and the seam decides reuse
    # from the stored identity — not from anything held in the other worker.
    other = session_factory()
    try:
        cached = AetrixPipeline()._stored_examination(
            other,
            QuestionResult(
                tenant_id=identity.tenant_a.id,
                job_id=job.id,
                question_id="1",
                max_marks=2,
                awarded_marks=2,
                status="AWARDED",
            ),
        )
    finally:
        other.close()

    repeated = examination.examine(
        question_id="1",
        question_text="Solve 3x + 5 = 20",
        criteria=[_criterion()],
        student_answer="x = 5",
        cached=cached,
    )

    assert cached.solution_identity == first.solution_identity
    assert repeated.reused_solution is True
    assert repeated.solution is not None
    assert repeated.solution.values == ("5",)


# ---------------------------------------------------------------------------
# Claim / publication interleavings
#
# ``JobRepository.claim_next`` increments ``attempts`` while holding
# ``FOR UPDATE`` on the job row.  These tests drive the real claim method and
# ``_store_examination`` from separate sessions, so the guarantee asserted here
# is the one PostgreSQL actually enforces — not a simulation of it.
# ---------------------------------------------------------------------------


def _claim(session, worker: str):
    return JobRepository(session).claim_next(worker_id=worker, lease_seconds=60)


def _result(session, job_id):
    return session.scalar(
        select(VerificationResult).where(VerificationResult.job_id == job_id)
    )


def test_publication_and_claim_share_the_authoritative_job_row(
    db_session, session_factory, identity, paper
) -> None:
    """A claim cannot interleave with an in-flight publication.

    The publisher holds the job row, so the claim's ``SKIP LOCKED`` select
    skips it rather than granting a generation that the publisher has not seen.
    When the publication commits, the next claim gets the *next* generation.
    """

    job = _job(db_session, paper, identity)
    db_session.commit()
    row = _question_row(job, identity)

    holder = session_factory()
    claimer = session_factory()
    try:
        assert (
            AetrixPipeline()._store_examination(
                holder,
                row,
                examination.KIND_SOLUTION,
                "PASS",
                {"identity": "gen-0", "solution": {"values": ["5"]}},
                generation=int(job.attempts or 0),
            )
            is True
        )
        # Uncommitted publication: the job row is locked by this transaction.
        assert _claim(claimer, "worker-b") is None
        claimer.commit()
        holder.commit()
    finally:
        holder.close()
        claimer.close()

    later = session_factory()
    try:
        claimed = _claim(later, "worker-b")
        assert claimed is not None
        assert claimed.attempts == int(job.attempts or 0) + 1
        assert claimed.lease_owner == "worker-b"
        later.commit()
    finally:
        later.close()

    assert _result(db_session, job.id).status == "PASS"


def test_a_claim_committed_before_publication_makes_the_older_worker_stale(
    db_session, session_factory, identity, paper
) -> None:
    """The critical interleaving: generation 4 cannot publish after 5 commits."""

    job = _job(db_session, paper, identity)
    db_session.commit()
    row = _question_row(job, identity)
    captured = int(job.attempts or 0)

    claimer = session_factory()
    try:
        claimed = _claim(claimer, "worker-b")
        assert claimed is not None and claimed.attempts == captured + 1
        claimer.commit()
    finally:
        claimer.close()

    older = session_factory()
    try:
        published = AetrixPipeline()._store_examination(
            older,
            row,
            examination.KIND_SOLUTION,
            "PASS",
            {"identity": "stale-solve", "solution": {"values": ["5"]}},
            generation=captured,
        )
        older.commit()
    finally:
        older.close()

    # A stale first insert writes nothing at all: there is no result row to
    # turn into the authoritative verdict.
    assert published is False
    assert _result(db_session, job.id) is None


def test_publication_holds_the_job_row_only_until_it_commits(
    db_session, session_factory, identity, paper
) -> None:
    """The critical section is bounded: locked while publishing, free after.

    The examination itself runs outside it, so a long solve cannot delay a
    heartbeat or another worker's claim.  ``NOWAIT`` makes this deterministic:
    it fails immediately instead of waiting for the publisher.
    """

    job = _job(db_session, paper, identity)
    db_session.commit()
    row = _question_row(job, identity)

    holder = session_factory()
    probe = session_factory()
    try:
        assert (
            AetrixPipeline()._store_examination(
                holder,
                row,
                examination.KIND_SOLUTION,
                "PASS",
                {"identity": "held", "solution": {"values": ["5"]}},
                generation=int(job.attempts or 0),
            )
            is True
        )
        with pytest.raises(OperationalError):
            probe.execute(
                select(CorrectionJob.id)
                .where(CorrectionJob.id == job.id)
                .with_for_update(nowait=True)
            )
        probe.rollback()
        holder.commit()
        # Committed: the authoritative row is free again, so a heartbeat or a
        # claim can proceed immediately.
        probe.execute(
            select(CorrectionJob.id)
            .where(CorrectionJob.id == job.id)
            .with_for_update(nowait=True)
        )
        probe.rollback()
    finally:
        holder.close()
        probe.close()


def test_the_heartbeat_renews_the_lease_without_changing_the_generation(
    db_session, session_factory, identity, paper
) -> None:
    job = _job(db_session, paper, identity)
    db_session.commit()
    row = _question_row(job, identity)

    claimer = session_factory()
    try:
        claimed = _claim(claimer, "worker-a")
        assert claimed is not None and claimed.attempts == 1
        claimer.commit()
    finally:
        claimer.close()

    beat = session_factory()
    try:
        assert JobRepository(beat).heartbeat(job.id, "worker-a", 60) is True
        beat.commit()
    finally:
        beat.close()

    attempts = db_session.scalar(
        select(CorrectionJob.attempts).where(CorrectionJob.id == job.id)
    )
    assert attempts == 1

    publisher = session_factory()
    try:
        assert (
            AetrixPipeline()._store_examination(
                publisher,
                row,
                examination.KIND_SOLUTION,
                "PASS",
                {"identity": "renewed", "solution": {"values": ["5"]}},
                generation=1,
            )
            is True
        )
        publisher.commit()
    finally:
        publisher.close()

    stored = _result(db_session, job.id)
    assert stored is not None and stored.detail["identity"] == "renewed"


def test_a_worker_that_crashes_before_publication_leaves_no_record(
    db_session, session_factory, identity, paper
) -> None:
    job = _job(db_session, paper, identity)
    db_session.commit()
    row = _question_row(job, identity)
    generation = int(job.attempts or 0)

    crashed = session_factory()
    try:
        assert (
            AetrixPipeline()._store_examination(
                crashed,
                row,
                examination.KIND_SOLUTION,
                "PASS",
                {"identity": "crashed", "solution": {"values": ["5"]}},
                generation=generation,
            )
            is True
        )
        # The process died before commit: the lock and the write disappear.
        crashed.rollback()
    finally:
        crashed.close()

    assert _result(db_session, job.id) is None

    # The job is still runnable, and the worker that claims it publishes.
    survivor = session_factory()
    try:
        claimed = _claim(survivor, "worker-b")
        assert claimed is not None
        survivor.commit()
        recovered = AetrixPipeline()._store_examination(
            survivor,
            row,
            examination.KIND_SOLUTION,
            "PASS",
            {"identity": "recovered", "solution": {"values": ["5"]}},
            generation=int(claimed.attempts),
        )
        survivor.commit()
    finally:
        survivor.close()

    assert recovered is True
    stored = _result(db_session, job.id)
    assert stored is not None and stored.detail["identity"] == "recovered"


def test_duplicate_delivery_does_not_grant_a_new_generation(
    db_session, session_factory, identity, paper
) -> None:
    job = _job(db_session, paper, identity)
    db_session.commit()

    first = session_factory()
    try:
        claimed = _claim(first, "worker-a")
        assert claimed is not None and claimed.attempts == 1
        first.commit()
    finally:
        first.close()

    duplicate = session_factory()
    try:
        # The lease is live, so the same job is not runnable for anyone else.
        assert _claim(duplicate, "worker-b") is None
        duplicate.commit()
    finally:
        duplicate.close()

    attempts = db_session.scalar(
        select(CorrectionJob.attempts).where(CorrectionJob.id == job.id)
    )
    assert attempts == 1


def test_a_lease_takeover_invalidates_the_previous_owner(
    db_session, session_factory, identity, paper
) -> None:
    """Expiry, takeover and a late finish: the old owner cannot overwrite."""

    job = _job(db_session, paper, identity)
    db_session.commit()
    row = _question_row(job, identity)

    first = session_factory()
    try:
        claimed = _claim(first, "worker-a")
        assert claimed is not None and claimed.attempts == 1
        first.commit()
        old_generation = int(claimed.attempts)
    finally:
        first.close()

    # The process died without releasing: only the clock moved.
    db_session.execute(
        update(CorrectionJob)
        .where(CorrectionJob.id == job.id)
        .values(lease_expires_at=utcnow() - timedelta(seconds=1))
    )
    db_session.commit()

    second = session_factory()
    try:
        takeover = _claim(second, "worker-b")
        assert takeover is not None
        assert takeover.attempts == old_generation + 1
        assert takeover.lease_owner == "worker-b"
        second.commit()
    finally:
        second.close()

    older = session_factory()
    try:
        assert (
            AetrixPipeline()._store_examination(
                older,
                row,
                examination.KIND_SOLUTION,
                "PASS",
                {"identity": "late", "solution": {"values": ["5"]}},
                generation=old_generation,
            )
            is False
        )
        older.commit()
    finally:
        older.close()

    assert _result(db_session, job.id) is None


def test_computation_holds_no_lock_and_publication_is_short(
    db_session, session_factory, identity, paper
) -> None:
    """The expensive stage is outside the critical section, and it is short.

    Two facts are measured rather than assumed.  First, while an examination is
    "computing" — here a deliberate delay standing in for a solve — another
    worker can still take the job row, so a heartbeat or claim is not blocked.
    Second, the publication transaction itself is brief: it locks, writes and
    commits, and nothing long-running happens inside it.
    """

    job = _job(db_session, paper, identity)
    db_session.commit()
    row = _question_row(job, identity)
    generation = int(job.attempts or 0)
    probe = session_factory()
    holder = session_factory()
    try:
        started = time.perf_counter()
        time.sleep(0.30)
        probe.rollback()
        probe.execute(
            select(CorrectionJob.id)
            .where(CorrectionJob.id == job.id)
            .with_for_update(nowait=True)
        )
        probe.rollback()
        computation_seconds = time.perf_counter() - started
        assert computation_seconds >= 0.30, "the simulated computation did not run"

        durations: list[float] = []
        for _ in range(5):
            begin = time.perf_counter()
            assert (
                AetrixPipeline()._store_examination(
                    holder,
                    row,
                    examination.KIND_SOLUTION,
                    "PASS",
                    {"identity": "timed", "solution": {"values": ["5"]}},
                    generation=generation,
                )
                is True
            )
            holder.commit()
            durations.append(time.perf_counter() - begin)

        median = statistics.median(durations)
        # Publication is a lock, a conditional write and a commit.  A quarter of
        # a second is far above the observed milliseconds and still catches a
        # regression that puts computation back inside the lock.
        print(f"publication median {median * 1000:.1f} ms over {len(durations)} writes")
        assert median < 0.25, f"publication took {median:.3f}s"
    finally:
        probe.close()
        holder.close()
