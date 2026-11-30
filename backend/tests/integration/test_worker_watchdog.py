"""Queue recovery, reaper idempotency and finalisation survival.

These tests run against PostgreSQL because every property under test is a
property of committed state: a second reaper pass, a duplicate finalisation, a
lease released after a worker restart.  They do not call a provider.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.core.config import get_settings
from app.db.models import CorrectionJob, JobEvent, QuestionResult, ServiceHeartbeat
from app.db.repositories import JobRepository
from app.jobs.service import JobService
from app.jobs.states import JobState
from app.jobs.supervision import LoopSignal, assessment_from_session, read_loop_state
from app.services.status import read_system_status
from sqlalchemy import func, select


def _service(db_session) -> JobService:
    return JobService(db_session, get_settings())


def _job(
    db_session,
    paper,
    identity,
    *,
    key: str,
    state: JobState = JobState.VALIDATING,
    attempts: int = 0,
    max_attempts: int = 3,
    lease_owner: str | None = None,
    lease_expires_at: datetime | None = None,
    started_at: datetime | None = None,
    created_at: datetime | None = None,
    error_code: str | None = None,
) -> CorrectionJob:
    job = CorrectionJob(
        tenant_id=identity.tenant_a.id,
        assignment_id=paper.assignment.id,
        submission_id=paper.submission.id,
        blueprint_version_id=paper.blueprint.id,
        scheme_version_id=paper.scheme_version.id,
        idempotency_key=key,
        request_hash="b" * 64,
        state=state.value,
        progress=0.0,
        attempts=attempts,
        max_attempts=max_attempts,
        lease_owner=lease_owner,
        lease_expires_at=lease_expires_at,
        started_at=started_at,
        error_code=error_code,
    )
    if created_at is not None:
        job.created_at = created_at
    db_session.add(job)
    db_session.commit()
    return job


def _events(db_session, job_id) -> int:
    return int(
        db_session.scalar(
            select(func.count()).select_from(JobEvent).where(JobEvent.job_id == job_id)
        )
        or 0
    )


def _results(db_session, job_id) -> int:
    return int(
        db_session.scalar(
            select(func.count())
            .select_from(QuestionResult)
            .where(QuestionResult.job_id == job_id)
        )
        or 0
    )


def _expired() -> datetime:
    return datetime.now(UTC) - timedelta(minutes=5)


# -- reaper -----------------------------------------------------------------


def test_the_same_expired_lease_can_be_reaped_repeatedly(db_session, paper, identity) -> None:
    job = _job(
        db_session,
        paper,
        identity,
        key="reaper-repeat-0001",
        attempts=1,
        lease_owner="dead-worker",
        lease_expires_at=_expired(),
    )
    repository = JobRepository(db_session)

    first = repository.reap_expired(max_attempts=3)
    second = repository.reap_expired(max_attempts=3)

    assert first == 1
    # Nothing is left to sweep: the lease was cleared, so the row cannot be
    # selected again and cannot raise on a second pass.
    assert second == 0
    db_session.expire_all()
    reloaded = db_session.get(CorrectionJob, job.id)
    assert reloaded is not None
    assert reloaded.state == JobState.VALIDATING.value
    assert reloaded.lease_owner is None
    assert reloaded.lease_expires_at is None
    assert reloaded.error_code is None


def test_a_terminal_job_with_a_stale_lease_is_left_terminal(db_session, paper, identity) -> None:
    """The incident's exact shape: FAILED with a lease from the dead worker."""

    job = _job(
        db_session,
        paper,
        identity,
        key="reaper-terminal-0001",
        state=JobState.FAILED,
        attempts=3,
        lease_owner="dead-worker",
        lease_expires_at=_expired(),
        error_code="PIPELINE_UNAVAILABLE",
    )
    repository = JobRepository(db_session)
    before = _events(db_session, job.id)

    # The stale lease is cleared so the row leaves every later sweep; the state
    # and error are untouched and no transition is recorded.
    assert repository.reap_expired(max_attempts=3) == 1
    assert repository.reap_expired(max_attempts=3) == 0

    db_session.expire_all()
    reloaded = db_session.get(CorrectionJob, job.id)
    assert reloaded is not None
    assert reloaded.state == JobState.FAILED.value
    assert reloaded.error_code == "PIPELINE_UNAVAILABLE"
    assert reloaded.lease_owner is None
    assert _events(db_session, job.id) == before


def test_a_mixed_sweep_handles_every_row_without_raising(db_session, paper, identity) -> None:
    terminal = _job(
        db_session,
        paper,
        identity,
        key="reaper-mixed-terminal",
        state=JobState.FAILED,
        attempts=3,
        lease_owner="dead",
        lease_expires_at=_expired(),
    )
    exhausted = _job(
        db_session,
        paper,
        identity,
        key="reaper-mixed-exhausted",
        attempts=3,
        lease_owner="dead",
        lease_expires_at=_expired(),
    )

    # Both expired leases are handled: the terminal one is cleared, the
    # exhausted one fails. Neither raises, so the loop survives either row.
    assert JobRepository(db_session).reap_expired(max_attempts=3) == 2

    db_session.expire_all()
    assert db_session.get(CorrectionJob, terminal.id).state == JobState.FAILED.value
    after = db_session.get(CorrectionJob, exhausted.id)
    assert after.state == JobState.FAILED.value
    assert after.error_code == "LEASE_EXPIRED"
    assert after.retryable is False


def test_exhausted_attempts_fail_terminally_with_a_reason(
    db_session, paper, identity
) -> None:
    job = _job(
        db_session,
        paper,
        identity,
        key="reaper-exhausted-0001",
        attempts=3,
        max_attempts=3,
        lease_owner="dead",
        lease_expires_at=_expired(),
    )

    JobRepository(db_session).reap_expired(max_attempts=3)

    db_session.expire_all()
    reloaded = db_session.get(CorrectionJob, job.id)
    assert reloaded.state == JobState.FAILED.value
    assert reloaded.error_code == "LEASE_EXPIRED"
    assert reloaded.error_message


def test_a_released_job_can_be_claimed_by_the_next_worker(
    db_session, paper, identity
) -> None:
    job = _job(
        db_session,
        paper,
        identity,
        key="reaper-reclaim-0001",
        attempts=1,
        lease_owner="dead",
        lease_expires_at=_expired(),
    )
    repository = JobRepository(db_session)
    repository.reap_expired(max_attempts=3)

    claimed = repository.claim_next(worker_id="fresh-worker", lease_seconds=60)

    assert claimed is not None
    assert claimed.id == job.id
    assert claimed.lease_owner == "fresh-worker"
    assert claimed.lease_expires_at is not None


def test_a_live_lease_is_not_claimed_twice(db_session, paper, identity) -> None:
    job = _job(
        db_session,
        paper,
        identity,
        key="claim-duplicate-0001",
        lease_owner="worker-a",
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    repository = JobRepository(db_session)

    assert repository.claim_next(worker_id="worker-b", lease_seconds=60) is None
    db_session.expire_all()
    assert db_session.get(CorrectionJob, job.id).lease_owner == "worker-a"


# -- finalisation -----------------------------------------------------------


def _add_result(db_session, job, identity, *, question_id: str) -> None:
    db_session.add(
        QuestionResult(
            tenant_id=identity.tenant_a.id,
            job_id=job.id,
            question_id=question_id,
            max_marks=5,
            awarded_marks=3,
            status="AWARDED",
        )
    )
    db_session.commit()


def test_finishing_a_completed_job_twice_is_a_no_op(db_session, paper, identity) -> None:
    job = _job(
        db_session,
        paper,
        identity,
        key="finish-twice-0001",
        state=JobState.FINALIZING,
    )
    service = _service(db_session)
    service.finish(job)
    finished_at = job.finished_at
    events = _events(db_session, job.id)

    again = service.finish(job)

    assert again.state == JobState.COMPLETED.value
    assert again.finished_at == finished_at
    assert _events(db_session, job.id) == events


def test_finalisation_keeps_persisted_question_results(db_session, paper, identity) -> None:
    job = _job(
        db_session,
        paper,
        identity,
        key="finish-results-0001",
        state=JobState.FINALIZING,
    )
    _add_result(db_session, job, identity, question_id="Q1")
    _add_result(db_session, job, identity, question_id="Q2")
    service = _service(db_session)

    service.finish(job)
    # A retried finalisation after a crash must not delete what was persisted.
    service.finish(db_session.get(CorrectionJob, job.id))

    assert _results(db_session, job.id) == 2


def test_a_cancelled_job_is_not_finalised(db_session, paper, identity) -> None:
    job = _job(
        db_session,
        paper,
        identity,
        key="finish-cancelled-0001",
        state=JobState.CANCELLED,
    )

    result = _service(db_session).finish(job)

    assert result.state == JobState.CANCELLED.value
    assert result.finished_at is None


# -- loop signal and watchdog ----------------------------------------------


def test_the_loop_signal_reports_polls_claims_and_completions(
    db_session, session_factory
) -> None:
    signal = LoopSignal(session_factory, worker_id="worker-test-0", write_seconds=0)
    signal.polled()
    signal.claimed("job-123")
    signal.polled()
    signal.settled("job-123")

    state = read_loop_state(db_session)

    assert state is not None
    assert state.polls == 2
    assert state.last_claim_at is not None
    assert state.last_completed_at is not None
    assert state.current_job is None
    assert state.writer == "worker-test-0"


def test_the_watchdog_reports_a_stalled_unclaimed_job(
    db_session, paper, identity, session_factory
) -> None:
    _job(
        db_session,
        paper,
        identity,
        key="watchdog-stalled-0001",
        state=JobState.CREATED,
        created_at=datetime.now(UTC) - timedelta(hours=2),
    )
    LoopSignal(session_factory, worker_id="worker-test-0", write_seconds=0).polled()

    verdict = assessment_from_session(db_session, get_settings())

    assert verdict.status == "stalled"
    assert verdict.runnable == 1
    assert verdict.oldest_queued_seconds is not None
    assert verdict.oldest_queued_seconds > 900


def test_the_watchdog_calls_a_long_live_job_slow_not_dead(
    db_session, paper, identity
) -> None:
    _job(
        db_session,
        paper,
        identity,
        key="watchdog-long-0001",
        state=JobState.VALIDATING,
        lease_owner="worker-live",
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
        started_at=datetime.now(UTC) - timedelta(hours=2),
    )

    verdict = assessment_from_session(db_session, get_settings())

    assert verdict.status == "long_running"
    assert verdict.healthy
    assert verdict.processing == 1


def test_a_fresh_heartbeat_with_a_dead_loop_is_reported_unhealthy(
    db_session, paper, identity
) -> None:
    """The production incident, injected: process alive, marking loop gone.

    A queued job plus a fresh heartbeat used to read as a healthy worker. Now
    both the status contract and the queue verdict must refuse that claim, or the
    same silent outage can happen again.
    """

    _job(
        db_session,
        paper,
        identity,
        key="dead-loop-0001",
        state=JobState.CREATED,
        created_at=datetime.now(UTC) - timedelta(hours=1),
    )
    now = datetime.now(UTC)
    db_session.add(
        ServiceHeartbeat(name="worker", last_seen_at=now, detail={"pid": 1})
    )
    db_session.add(
        ServiceHeartbeat(
            name="worker-loop",
            last_seen_at=now - timedelta(minutes=10),
            detail={"polls": 4, "errors": 0, "current_job": None},
        )
    )
    db_session.commit()

    status = read_system_status(db_session, get_settings())

    assert status.worker.state == "unavailable"
    worker = next(
        component
        for component in status.components
        if component.name == "Background worker"
    )
    assert worker.operational == "unavailable"
    assert worker.readiness == "not_ready"

    verdict = assessment_from_session(db_session, get_settings())
    assert verdict.status == "loop_dead"


def test_the_watchdog_reports_an_empty_queue_as_ok(db_session, session_factory) -> None:
    LoopSignal(session_factory, worker_id="worker-test-0", write_seconds=0).polled()

    verdict = assessment_from_session(db_session, get_settings())

    assert verdict.status == "ok"
    assert verdict.runnable == 0
    assert verdict.expired_leases == 0
