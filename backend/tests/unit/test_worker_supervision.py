"""The watchdog must tell slow work from a dead worker, and restarts must end.

These tests exercise the pure decisions: no database, no threads, no provider.
The behaviour they pin down is the incident's: a heartbeat is not marking, a
live lease is, and a loop that keeps dying must stop being restarted quietly.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.jobs.supervision import LoopState, QueueSnapshot, RestartPolicy, assess_queue
from app.services.status import _loop_verdict


def _snapshot(**overrides: object) -> QueueSnapshot:
    values: dict[str, object] = {
        "runnable": 0,
        "processing": 0,
        "expired_leases": 0,
        "oldest_queued_seconds": None,
        "longest_running_seconds": None,
        "last_completed_at": None,
    }
    values.update(overrides)
    return QueueSnapshot(**values)  # type: ignore[arg-type]


def _assess(snapshot: QueueSnapshot, *, loop_age: float | None = 2.0):
    return assess_queue(
        snapshot,
        loop_age_seconds=loop_age,
        loop_grace_seconds=180,
        queue_stale_seconds=900,
        stuck_job_seconds=3600,
    )


# -- queue assessment -------------------------------------------------------


def test_an_empty_queue_is_healthy() -> None:
    verdict = _assess(_snapshot())
    assert verdict.status == "ok"
    assert verdict.healthy


def test_a_queued_job_without_a_loop_is_dead_not_busy() -> None:
    verdict = _assess(_snapshot(runnable=1, oldest_queued_seconds=5), loop_age=None)
    assert verdict.status == "loop_dead"
    assert not verdict.healthy
    assert "never reported a poll" in verdict.reasons[0]


def test_a_loop_that_stopped_polling_with_a_queued_job_is_dead() -> None:
    verdict = _assess(_snapshot(runnable=2, oldest_queued_seconds=400), loop_age=600)
    assert verdict.status == "loop_dead"
    assert verdict.summary == "The marking loop stopped polling"
    assert "cannot be claimed" in verdict.detail


def test_a_long_job_with_a_live_lease_is_not_called_dead() -> None:
    """The loop has no time to poll while it marks; the lease speaks for it."""

    verdict = _assess(
        _snapshot(runnable=1, processing=1, longest_running_seconds=4000),
        loop_age=600,
    )
    assert verdict.status == "long_running"
    assert verdict.healthy
    assert "lease is live" in verdict.detail


def test_an_expired_lease_is_reported_as_reclaiming() -> None:
    verdict = _assess(
        _snapshot(runnable=1, expired_leases=1, oldest_queued_seconds=30),
        loop_age=3,
    )
    assert verdict.status == "reclaiming"
    assert not verdict.healthy


def test_an_unclaimed_job_past_the_threshold_is_stalled() -> None:
    verdict = _assess(_snapshot(runnable=1, oldest_queued_seconds=1200), loop_age=1)
    assert verdict.status == "stalled"
    assert "not being claimed" in verdict.summary


def test_a_young_unclaimed_job_is_not_stalled() -> None:
    verdict = _assess(_snapshot(runnable=1, oldest_queued_seconds=30), loop_age=1)
    assert verdict.status == "processing"
    assert verdict.healthy


def test_waiting_jobs_behind_a_running_one_are_a_backlog() -> None:
    verdict = _assess(
        _snapshot(runnable=3, processing=1, oldest_queued_seconds=60), loop_age=1
    )
    assert verdict.status == "backlog"
    assert verdict.healthy


def test_the_assessment_serialises_without_datetimes() -> None:
    verdict = _assess(_snapshot(runnable=1, processing=1, longest_running_seconds=12))
    detail = verdict.as_detail()
    assert detail["processing"] == 1
    assert detail["longest_running_seconds"] == 12
    assert isinstance(detail["reasons"], list)


# -- the status verdict -----------------------------------------------------


def _loop(seen_at: datetime, *, polls: int = 9, current_job: str | None = None) -> LoopState:
    return LoopState(
        writer="test",
        pid=1,
        host="host",
        polls=polls,
        errors=0,
        last_claim_at=None,
        last_completed_at=None,
        current_job=current_job,
        seen_at=seen_at,
    )


def _settings() -> SimpleNamespace:
    return SimpleNamespace(worker=SimpleNamespace(loop_grace_seconds=180))


def test_a_worker_that_never_polled_is_not_operational() -> None:
    live, text = _loop_verdict(None, None, _settings(), datetime.now(UTC))
    assert live is False
    assert "never reported a poll" in text


def test_a_recent_poll_is_operational() -> None:
    now = datetime.now(UTC)
    live, text = _loop_verdict(_loop(now), None, _settings(), now)
    assert live is True
    assert "polled" in text


def test_a_stale_poll_without_a_lease_is_not_operational() -> None:
    now = datetime.now(UTC)
    live, text = _loop_verdict(
        _loop(now - timedelta(seconds=600)), None, _settings(), now
    )
    assert live is False
    assert "not claiming jobs" in text


def test_a_stale_poll_with_a_live_lease_is_working() -> None:
    now = datetime.now(UTC)
    queue = _assess(_snapshot(runnable=1, processing=1), loop_age=600)
    live, text = _loop_verdict(
        _loop(now - timedelta(seconds=600)), queue, _settings(), now
    )
    assert live is True
    assert "working" in text


# -- restart policy ---------------------------------------------------------


def test_restarts_are_bounded_inside_the_window() -> None:
    policy = RestartPolicy(max_restarts=2, window_seconds=300, base_delay=1, max_delay=30)
    now = 1000.0
    assert policy.allow(now)
    policy.record(now)
    assert policy.allow(now)
    policy.record(now)
    assert not policy.allow(now)


def test_restarts_outside_the_window_free_the_budget() -> None:
    policy = RestartPolicy(max_restarts=1, window_seconds=60)
    policy.record(0.0)
    assert not policy.allow(1.0)
    assert policy.allow(120.0)


def test_backoff_doubles_and_is_capped() -> None:
    policy = RestartPolicy(max_restarts=10, base_delay=1.0, max_delay=8.0)
    delays = []
    for index in range(6):
        policy.record(float(index))
        delays.append(policy.delay())
    assert delays == [1.0, 2.0, 4.0, 8.0, 8.0, 8.0]


def test_the_window_is_pruned_by_allow() -> None:
    policy = RestartPolicy(max_restarts=5, window_seconds=10)
    policy.record(0.0)
    assert policy.allow(100.0)
    assert len(policy) == 0
