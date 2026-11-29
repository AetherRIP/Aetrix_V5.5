"""Lifecycle of a durable scheme-extraction job.

Extraction is a long, paid, multi-request operation, so it is a stored job rather
than an HTTP request: the browser asks for a job, the worker runs it, and the
review screen polls the persisted state.  These names are part of the API
contract and are stored as checked strings on ``extraction_jobs``.

The states are deliberately narrower than a queue's: they describe what the
extraction is doing *to a document*, so a reviewer polling the job can tell
"reading page batches" from "merging what came back" without reading logs.

``RETRY_WAIT`` is a parked state, not a failure: a provider outage leaves the
successful batches stored and asks for another attempt, and only an explicit
retry (or the worker's bounded budget) moves it on.  ``SUCCEEDED`` is reached
only after the merged structure has passed the same completeness gate the
synchronous path used, so a stored success can never mean "the provider replied".
"""

from __future__ import annotations

from enum import StrEnum


class ExtractionJobState(StrEnum):
    QUEUED = "QUEUED"
    VALIDATING = "VALIDATING"
    PLANNING = "PLANNING"
    RUNNING = "RUNNING"
    MERGING = "MERGING"
    VALIDATING_RESULT = "VALIDATING_RESULT"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    RETRY_WAIT = "RETRY_WAIT"


class ExtractionBatchState(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


#: States a worker may claim.  ``RETRY_WAIT`` is claimed only once its backoff
#: has elapsed (the repository decides that), and ``FAILED`` never resumes on its
#: own: retrying is a person's decision.
RUNNABLE_STATES: frozenset[ExtractionJobState] = frozenset(
    {
        ExtractionJobState.QUEUED,
        ExtractionJobState.VALIDATING,
        ExtractionJobState.PLANNING,
        ExtractionJobState.RUNNING,
        ExtractionJobState.MERGING,
        ExtractionJobState.VALIDATING_RESULT,
        ExtractionJobState.RETRY_WAIT,
    }
)

#: A job that has stopped executing.  ``finished_at`` is stamped here: a parked
#: job is finished *as an attempt* even though a person may retry it.
FINISHED_STATES: frozenset[ExtractionJobState] = frozenset(
    {
        ExtractionJobState.SUCCEEDED,
        ExtractionJobState.FAILED,
        ExtractionJobState.CANCELLED,
    }
)

#: States with no outgoing transition at all.  ``FAILED`` is deliberately absent:
#: retrying a failed extraction re-reads only its failed batches, so it is a
#: resumable state rather than a dead end.
TERMINAL_STATES: frozenset[ExtractionJobState] = frozenset(
    {ExtractionJobState.SUCCEEDED, ExtractionJobState.CANCELLED}
)

_TRANSITIONS: dict[ExtractionJobState, frozenset[ExtractionJobState]] = {
    ExtractionJobState.QUEUED: frozenset(
        {ExtractionJobState.VALIDATING, ExtractionJobState.FAILED, ExtractionJobState.CANCELLED}
    ),
    ExtractionJobState.VALIDATING: frozenset(
        {ExtractionJobState.PLANNING, ExtractionJobState.FAILED, ExtractionJobState.CANCELLED}
    ),
    ExtractionJobState.PLANNING: frozenset(
        {
            ExtractionJobState.RUNNING,
            ExtractionJobState.FAILED,
            ExtractionJobState.RETRY_WAIT,
            ExtractionJobState.CANCELLED,
        }
    ),
    # RUNNING is re-entered by a crash-recovery claim on the same job: the lease
    # expired, another worker picked the work up, and the batch rows decide what
    # is still missing.
    ExtractionJobState.RUNNING: frozenset(
        {
            ExtractionJobState.RUNNING,
            ExtractionJobState.MERGING,
            ExtractionJobState.FAILED,
            ExtractionJobState.RETRY_WAIT,
            ExtractionJobState.CANCELLED,
        }
    ),
    ExtractionJobState.MERGING: frozenset(
        {
            ExtractionJobState.VALIDATING_RESULT,
            ExtractionJobState.FAILED,
            ExtractionJobState.RETRY_WAIT,
            ExtractionJobState.CANCELLED,
        }
    ),
    ExtractionJobState.VALIDATING_RESULT: frozenset(
        {
            ExtractionJobState.SUCCEEDED,
            ExtractionJobState.FAILED,
            ExtractionJobState.RETRY_WAIT,
            ExtractionJobState.CANCELLED,
        }
    ),
    ExtractionJobState.RETRY_WAIT: frozenset(
        {
            ExtractionJobState.VALIDATING,
            ExtractionJobState.FAILED,
            ExtractionJobState.CANCELLED,
        }
    ),
    ExtractionJobState.SUCCEEDED: frozenset(),
    ExtractionJobState.FAILED: frozenset(
        {ExtractionJobState.VALIDATING, ExtractionJobState.CANCELLED}
    ),
    ExtractionJobState.CANCELLED: frozenset(),
}

_PROGRESS: dict[ExtractionJobState, float] = {
    ExtractionJobState.QUEUED: 0.0,
    ExtractionJobState.VALIDATING: 0.05,
    ExtractionJobState.PLANNING: 0.1,
    ExtractionJobState.RUNNING: 0.35,
    ExtractionJobState.MERGING: 0.8,
    ExtractionJobState.VALIDATING_RESULT: 0.9,
    ExtractionJobState.SUCCEEDED: 1.0,
    ExtractionJobState.FAILED: 1.0,
    ExtractionJobState.CANCELLED: 1.0,
    ExtractionJobState.RETRY_WAIT: 0.35,
}


class IllegalExtractionTransition(RuntimeError):
    def __init__(self, current: ExtractionJobState, target: ExtractionJobState) -> None:
        super().__init__(f"illegal extraction transition {current} -> {target}")
        self.current = current
        self.target = target


def can_transition(current: ExtractionJobState, target: ExtractionJobState) -> bool:
    return target in _TRANSITIONS[current]


def ensure_transition(current: ExtractionJobState, target: ExtractionJobState) -> None:
    if not can_transition(current, target):
        raise IllegalExtractionTransition(current, target)


def progress_for(state: ExtractionJobState) -> float:
    return _PROGRESS[state]


__all__ = [
    "FINISHED_STATES",
    "RUNNABLE_STATES",
    "TERMINAL_STATES",
    "ExtractionBatchState",
    "ExtractionJobState",
    "IllegalExtractionTransition",
    "can_transition",
    "ensure_transition",
    "progress_for",
]
