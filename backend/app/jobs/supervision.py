"""Worker-loop liveness, queue watchdog and restart policy.

This module exists because of a specific production failure: the heartbeat
thread kept renewing its row while the only marking thread had died at startup,
so ``/status`` reported a healthy worker and every accepted job stayed CREATED.
Three consequences shape the code here:

* a heartbeat is evidence that a *process* is alive, and nothing more — the
  marking loop publishes its own signal, and readiness needs that signal;
* the queue is watched continuously, not only at worker start, so a stale job is
  noticed while it is still stale rather than after the next deploy;
* a loop that keeps dying is restarted a bounded number of times and then the
  process exits, so systemd restarts a clean process instead of a half-dead one.
"""

from __future__ import annotations

import socket
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from ..core.config import Settings
from ..core.ids import utcnow
from ..core.logging import get_logger
from ..db.models import CorrectionJob, ServiceHeartbeat
from .states import EXECUTION_FINISHED_STATES, RUNNABLE_STATES

log = get_logger("aetrix.worker.supervision")

#: Row written by the marking loop itself.  Distinct from ``worker``, which the
#: heartbeat thread writes: that is the whole point of this module.
LOOP_HEARTBEAT = "worker-loop"

#: Row written by the watchdog with the latest queue assessment.
WATCHDOG_HEARTBEAT = "queue-watchdog"

#: The loop polls once a second in production; writing a row on every poll would
#: be thousands of writes an hour for no extra information.
LOOP_WRITE_SECONDS = 10.0


def _as_utc(value: datetime | str | None) -> datetime | None:
    """Accept the ISO strings a JSON column returns as well as datetimes."""

    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def age_seconds(value: datetime | None, now: datetime) -> float | None:
    observed = _as_utc(value)
    if observed is None:
        return None
    return max(0.0, (now - observed).total_seconds())


@dataclass(frozen=True, slots=True)
class LoopState:
    """What the marking loop itself last reported."""

    writer: str
    pid: int | None
    host: str | None
    polls: int
    errors: int
    last_claim_at: datetime | None
    last_completed_at: datetime | None
    current_job: str | None
    seen_at: datetime | None


def read_loop_state(session: Session) -> LoopState | None:
    """The loop's own last report, or ``None`` if it has never written one.

    ``None`` is an answer, not an error: it means this worker's marking loop has
    not run, which is exactly the condition that used to go unnoticed.
    """

    row = session.get(ServiceHeartbeat, LOOP_HEARTBEAT)
    if row is None:
        return None
    detail: dict[str, Any] = row.detail or {}
    return LoopState(
        writer=str(detail.get("worker") or "unknown"),
        pid=detail.get("pid"),
        host=detail.get("host"),
        polls=int(detail.get("polls") or 0),
        errors=int(detail.get("errors") or 0),
        last_claim_at=_as_utc(detail.get("last_claim_at")),
        last_completed_at=_as_utc(detail.get("last_completed_at")),
        current_job=detail.get("current_job"),
        seen_at=_as_utc(row.last_seen_at),
    )


class LoopSignal:
    """Publishes the marking loop's own liveness, claim and completion times.

    A failure to write the signal is logged once and otherwise ignored: a
    database blip must never stop the loop from marking.
    """

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        worker_id: str,
        write_seconds: float = LOOP_WRITE_SECONDS,
    ) -> None:
        self._session_factory = session_factory
        self._worker_id = worker_id
        self._write_seconds = write_seconds
        self._lock = threading.Lock()
        self._last_write = 0.0
        self._warned = False
        self.polls = 0
        self.errors = 0
        self.last_claim_at: datetime | None = None
        self.last_completed_at: datetime | None = None
        self.current_job: str | None = None

    # -- observations ----------------------------------------------------
    def polled(self) -> None:
        with self._lock:
            self.polls += 1
        self._publish()

    def claimed(self, job_id: Any) -> None:
        with self._lock:
            self.last_claim_at = utcnow()
            self.current_job = str(job_id)
        self._publish(force=True)

    def settled(self, job_id: Any) -> None:
        with self._lock:
            self.last_completed_at = utcnow()
            if self.current_job == str(job_id):
                self.current_job = None
        self._publish(force=True)

    def failed(self, detail: str) -> None:
        with self._lock:
            self.errors += 1
        log.warning(
            "worker loop iteration failed",
            extra={"extra_fields": {"worker": self._worker_id, "error": detail[:300]}},
        )
        self._publish(force=True)

    # -- persistence -----------------------------------------------------
    def _publish(self, *, force: bool = False) -> None:
        now = time.monotonic()
        with self._lock:
            if not force and (now - self._last_write) < self._write_seconds:
                return
            self._last_write = now
            detail = {
                "worker": self._worker_id,
                "pid": _pid(),
                "host": socket.gethostname(),
                "polls": self.polls,
                "errors": self.errors,
                "current_job": self.current_job,
                "last_claim_at": _iso(self.last_claim_at),
                "last_completed_at": _iso(self.last_completed_at),
            }
        try:
            with self._session_factory() as session:
                session.merge(
                    ServiceHeartbeat(
                        name=LOOP_HEARTBEAT, last_seen_at=utcnow(), detail=detail
                    )
                )
                session.commit()
            self._warned = False
        except Exception:
            if not self._warned:
                log.warning(
                    "worker loop signal could not be written; readiness will not claim a live loop",
                    exc_info=True,
                )
                self._warned = True


def _pid() -> int | None:
    from os import getpid

    try:
        return getpid()
    except Exception:  # pragma: no cover - defensive
        return None


def _iso(value: datetime | None) -> str | None:
    observed = _as_utc(value)
    return observed.isoformat() if observed is not None else None


@dataclass(frozen=True, slots=True)
class QueueSnapshot:
    """Counts and ages read from the job table in one pass."""

    runnable: int
    processing: int
    expired_leases: int
    oldest_queued_seconds: float | None
    longest_running_seconds: float | None
    last_completed_at: datetime | None


def queue_snapshot(session: Session, *, now: datetime | None = None) -> QueueSnapshot:
    moment = now or datetime.now(UTC)
    runnable = [state.value for state in RUNNABLE_STATES]
    finished = [state.value for state in EXECUTION_FINISHED_STATES]

    total = session.scalar(
        select(func.count())
        .select_from(CorrectionJob)
        .where(CorrectionJob.state.in_(runnable))
    )
    processing = session.scalar(
        select(func.count())
        .select_from(CorrectionJob)
        .where(
            CorrectionJob.state.in_(runnable),
            CorrectionJob.lease_expires_at.is_not(None),
            CorrectionJob.lease_expires_at > moment,
        )
    )
    expired = session.scalar(
        select(func.count())
        .select_from(CorrectionJob)
        .where(
            CorrectionJob.lease_owner.is_not(None),
            CorrectionJob.lease_expires_at.is_not(None),
            CorrectionJob.lease_expires_at <= moment,
            CorrectionJob.state.not_in(finished),
        )
    )
    oldest = session.scalar(
        select(func.min(CorrectionJob.created_at)).where(
            CorrectionJob.state.in_(runnable),
            CorrectionJob.lease_expires_at.is_(None),
        )
    )
    started = session.scalar(
        select(func.min(CorrectionJob.started_at)).where(
            CorrectionJob.state.in_(runnable),
            CorrectionJob.lease_expires_at.is_not(None),
            CorrectionJob.lease_expires_at > moment,
        )
    )
    completed = session.scalar(
        select(func.max(CorrectionJob.finished_at)).where(
            CorrectionJob.state == "COMPLETED"
        )
    )
    return QueueSnapshot(
        runnable=int(total or 0),
        processing=int(processing or 0),
        expired_leases=int(expired or 0),
        oldest_queued_seconds=age_seconds(oldest, moment),
        longest_running_seconds=age_seconds(started, moment),
        last_completed_at=_as_utc(completed),
    )


@dataclass(frozen=True, slots=True)
class QueueAssessment:
    """The watchdog's verdict, derived only from observed values."""

    status: str
    summary: str
    detail: str
    reasons: tuple[str, ...]
    runnable: int
    processing: int
    expired_leases: int
    oldest_queued_seconds: float | None
    longest_running_seconds: float | None
    loop_age_seconds: float | None

    @property
    def healthy(self) -> bool:
        return self.status in {"ok", "processing", "backlog", "long_running"}

    def as_detail(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "summary": self.summary,
            "reasons": list(self.reasons),
            "runnable": self.runnable,
            "processing": self.processing,
            "expired_leases": self.expired_leases,
            "oldest_queued_seconds": _round(self.oldest_queued_seconds),
            "longest_running_seconds": _round(self.longest_running_seconds),
            "loop_age_seconds": _round(self.loop_age_seconds),
        }


def _round(value: float | None) -> int | None:
    return None if value is None else round(value)


def assess_queue(
    snapshot: QueueSnapshot,
    *,
    loop_age_seconds: float | None,
    loop_grace_seconds: float,
    queue_stale_seconds: float,
    stuck_job_seconds: float,
) -> QueueAssessment:
    """Classify the queue without confusing slow work with a dead worker.

    Order matters.  A live lease is the strongest evidence available that the
    loop is working (the per-job heartbeat renews it), so it is checked before
    the loop's own poll clock: a paper that takes twenty minutes must never be
    called stuck because the loop had no time to poll between provider calls.
    """

    reasons: list[str] = []
    loop_stale = loop_age_seconds is None or loop_age_seconds > loop_grace_seconds
    working = snapshot.processing > 0

    if snapshot.runnable == 0 and not working:
        return QueueAssessment(
            status="ok",
            summary="No runnable job is queued",
            detail="The queue is empty; the marking loop is polling.",
            reasons=(),
            runnable=0,
            processing=0,
            expired_leases=snapshot.expired_leases,
            oldest_queued_seconds=snapshot.oldest_queued_seconds,
            longest_running_seconds=None,
            loop_age_seconds=loop_age_seconds,
        )

    if loop_age_seconds is None and not working:
        reasons.append("the marking loop has never reported a poll")
        return QueueAssessment(
            status="loop_dead",
            summary="The marking loop is not running",
            detail=(
                "A worker heartbeat exists but the job-processing loop has never polled, "
                "so no queued job can be claimed. A heartbeat alone is not marking."
            ),
            reasons=tuple(reasons),
            runnable=snapshot.runnable,
            processing=snapshot.processing,
            expired_leases=snapshot.expired_leases,
            oldest_queued_seconds=snapshot.oldest_queued_seconds,
            longest_running_seconds=None,
            loop_age_seconds=None,
        )

    if loop_stale and not working:
        reasons.append(
            f"the marking loop last polled {int(loop_age_seconds or 0)}s ago "
            f"(grace {int(loop_grace_seconds)}s)"
        )
        return QueueAssessment(
            status="loop_dead",
            summary="The marking loop stopped polling",
            detail=(
                "The worker heartbeat is separate from the marking loop; a queued job "
                "cannot be claimed while the loop is not polling."
            ),
            reasons=tuple(reasons),
            runnable=snapshot.runnable,
            processing=0,
            expired_leases=snapshot.expired_leases,
            oldest_queued_seconds=snapshot.oldest_queued_seconds,
            longest_running_seconds=None,
            loop_age_seconds=loop_age_seconds,
        )

    if snapshot.expired_leases and not working:
        reasons.append(f"{snapshot.expired_leases} job lease(s) expired")
        return QueueAssessment(
            status="reclaiming",
            summary="Expired leases are being reclaimed",
            detail=(
                "A worker stopped renewing its lease. The reaper releases or fails those "
                "jobs on the next sweep; their progress and results are kept."
            ),
            reasons=tuple(reasons),
            runnable=snapshot.runnable,
            processing=snapshot.processing,
            expired_leases=snapshot.expired_leases,
            oldest_queued_seconds=snapshot.oldest_queued_seconds,
            longest_running_seconds=None,
            loop_age_seconds=loop_age_seconds,
        )

    if (
        snapshot.runnable
        and not working
        and (snapshot.oldest_queued_seconds or 0) > queue_stale_seconds
    ):
        reasons.append(
            f"the oldest unclaimed job has waited {int(snapshot.oldest_queued_seconds or 0)}s "
            f"(threshold {int(queue_stale_seconds)}s)"
        )
        return QueueAssessment(
            status="stalled",
            summary="A queued job is not being claimed",
            detail=(
                "The marking loop is polling and no lease is active, so the queue should "
                "have been claimed. Recorded here rather than left silent."
            ),
            reasons=tuple(reasons),
            runnable=snapshot.runnable,
            processing=0,
            expired_leases=snapshot.expired_leases,
            oldest_queued_seconds=snapshot.oldest_queued_seconds,
            longest_running_seconds=None,
            loop_age_seconds=loop_age_seconds,
        )

    if working and (snapshot.longest_running_seconds or 0) > stuck_job_seconds:
        reasons.append(
            f"a job has been running {int(snapshot.longest_running_seconds or 0)}s "
            f"(threshold {int(stuck_job_seconds)}s)"
        )
        return QueueAssessment(
            status="long_running",
            summary="A long job is still renewing its lease",
            detail=(
                "A whole-paper correction can run for many minutes. Its lease is live, so "
                "this is slow work, not a dead worker; the age is reported for visibility."
            ),
            reasons=tuple(reasons),
            runnable=snapshot.runnable,
            processing=snapshot.processing,
            expired_leases=snapshot.expired_leases,
            oldest_queued_seconds=snapshot.oldest_queued_seconds,
            longest_running_seconds=snapshot.longest_running_seconds,
            loop_age_seconds=loop_age_seconds,
        )

    if working and snapshot.runnable > snapshot.processing:
        reasons.append(f"{snapshot.runnable - snapshot.processing} job(s) waiting behind work")
        return QueueAssessment(
            status="backlog",
            summary="Jobs are queued behind a running correction",
            detail="This is normal sequencing at the configured concurrency.",
            reasons=tuple(reasons),
            runnable=snapshot.runnable,
            processing=snapshot.processing,
            expired_leases=snapshot.expired_leases,
            oldest_queued_seconds=snapshot.oldest_queued_seconds,
            longest_running_seconds=snapshot.longest_running_seconds,
            loop_age_seconds=loop_age_seconds,
        )

    return QueueAssessment(
        status="processing",
        summary="The marking loop is processing a job",
        detail="A live lease shows the job is being marked right now.",
        reasons=(),
        runnable=snapshot.runnable,
        processing=snapshot.processing,
        expired_leases=snapshot.expired_leases,
        oldest_queued_seconds=snapshot.oldest_queued_seconds,
        longest_running_seconds=snapshot.longest_running_seconds,
        loop_age_seconds=loop_age_seconds,
    )


class RestartPolicy:
    """Bounded restarts for a thread that keeps dying.

    A single restart after a crash is recovery; five in five minutes is a defect
    that a thread-level restart only hides. The policy allows the former and ends
    the process for the latter, so systemd's own supervision takes over.
    """

    def __init__(
        self,
        *,
        max_restarts: int = 5,
        window_seconds: float = 300.0,
        base_delay: float = 1.0,
        max_delay: float = 30.0,
    ) -> None:
        self.max_restarts = max_restarts
        self.window_seconds = window_seconds
        self.base_delay = base_delay
        self.max_delay = max_delay
        self._restarts: deque[float] = deque()

    def clear(self) -> None:
        self._restarts.clear()

    def allow(self, now: float) -> bool:
        while self._restarts and now - self._restarts[0] > self.window_seconds:
            self._restarts.popleft()
        return len(self._restarts) < self.max_restarts

    def record(self, now: float) -> None:
        self._restarts.append(now)

    def delay(self) -> float:
        attempt = max(1, len(self._restarts))
        return min(self.max_delay, self.base_delay * (2 ** (attempt - 1)))

    def __len__(self) -> int:
        return len(self._restarts)


def run_watchdog(
    session_factory: sessionmaker[Session],
    settings: Settings,
    stop: threading.Event,
    *,
    reap: Callable[[Session], int],
    assess: Callable[[Session], QueueAssessment] | None = None,
) -> None:
    """Sweep the queue on an interval for as long as the worker runs.

    Reaping used to happen once, before the claim loop started, so a lease that
    expired after startup stayed expired until the next deploy. The sweep is
    cheap, idempotent and part of normal operation now.
    """

    interval = settings.worker.watchdog_interval_seconds
    while not stop.wait(interval):
        try:
            with session_factory() as session:
                reaped = reap(session)
            if reaped:
                log.warning(
                    "reaper reclaimed expired leases",
                    extra={"extra_fields": {"count": reaped}},
                )
        except Exception:
            log.exception("queue sweep failed; the marking loop is unaffected")

        try:
            with session_factory() as session:
                assessment = (
                    assess(session)
                    if assess is not None
                    else _default_assessment(session, settings)
                )
                session.merge(
                    ServiceHeartbeat(
                        name=WATCHDOG_HEARTBEAT,
                        last_seen_at=utcnow(),
                        detail=assessment.as_detail(),
                    )
                )
                session.commit()
        except Exception:
            log.exception("queue watchdog could not record its assessment")
            continue

        if assessment.status in {"stalled", "loop_dead", "reclaiming"}:
            log.error(
                "queue watchdog: %s",
                assessment.summary,
                extra={
                    "extra_fields": {
                        "status": assessment.status,
                        "reasons": list(assessment.reasons),
                        "runnable": assessment.runnable,
                        "processing": assessment.processing,
                        "expired_leases": assessment.expired_leases,
                    }
                },
            )


def _default_assessment(session: Session, settings: Settings) -> QueueAssessment:
    loop = read_loop_state(session)
    snapshot = queue_snapshot(session)
    loop_age = age_seconds(loop.seen_at, datetime.now(UTC)) if loop else None
    return assess_queue(
        snapshot,
        loop_age_seconds=loop_age,
        loop_grace_seconds=settings.worker.loop_grace_seconds,
        queue_stale_seconds=settings.worker.queue_stale_seconds,
        stuck_job_seconds=settings.worker.stuck_job_seconds,
    )


def assessment_from_session(session: Session, settings: Settings) -> QueueAssessment:
    """Public helper so the status route and the watchdog agree on the verdict."""

    return _default_assessment(session, settings)
