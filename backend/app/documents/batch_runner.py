"""Run an extraction's planned batches, with bounded real parallelism.

The batches of one scheme are independent provider requests, so they are
dispatched together and awaited together: a 70-page scheme read sequentially
costs the sum of three requests, and read two at a time costs roughly two.

Two limits are kept apart, because they protect different things:

* the **per-job** limit (:func:`run_batch_plan`'s ``concurrency``) bounds how
  many batches one extraction may have in flight;
* the **process-wide** limit (:func:`extraction_limiter`) bounds how many batch
  requests this application process makes in total, so a second teacher's
  extraction cannot multiply the first one's concurrency without bound.

Provider spend is bounded a third time, per credential and model, by the
database quota reservations the lease already takes; that is the only limit that
spans processes and is unchanged by this module.

A failing batch does not cancel its siblings: every outcome is reported, and the
caller decides what a partial result means (it never means a complete scheme).
Only a provider failure that may succeed on another attempt is retried, and only
inside the batch's own bounded attempt count; a malformed reply is deterministic
and is not re-requested.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..core.errors import AppError, ErrorCode
from ..core.ids import utcnow
from ..providers.json import parse_json_text
from ..services.provider_calls import ProviderCallResult
from .batches import PagePlan, PlannedBatch

#: Batch states.  They name the outcome of one request, not a stored row.
SUCCEEDED = "SUCCEEDED"
FAILED = "FAILED"

#: Failures worth one more batch attempt.  A structurally invalid or malformed
#: reply is deterministic: repeating it would spend a request to be refused the
#: same way, which is exactly what a bounded retry policy must not do.
RETRYABLE_FAILURES = frozenset(
    {ErrorCode.PROVIDER_UNAVAILABLE, ErrorCode.SERVICE_NOT_READY}
)

_GLOBAL_LIMITERS: dict[int, threading.BoundedSemaphore] = {}
_GLOBAL_LIMITERS_LOCK = threading.Lock()

#: One lease lock for every extraction in this process.  Quota is counted in the
#: database, but two threads can read the same count before either reservation
#: commits; sharing the lock across extractions closes that window, not only the
#: window inside one document's batches.
_EXTRACTION_ACQUIRE_LOCK = threading.Lock()


def extraction_acquire_lock() -> threading.Lock:
    """The process-wide lock that makes a lease's read-and-reserve atomic."""

    return _EXTRACTION_ACQUIRE_LOCK


def extraction_limiter(max_parallel: int) -> threading.BoundedSemaphore:
    """The process-wide limiter for this deployment's configured ceiling.

    Keyed by the configured value so a test that changes the setting does not
    inherit a semaphore sized for another configuration.  One semaphore per
    process is deliberate: the database quota reservation is what spans worker
    processes, and inventing a second cross-process counter for the same money
    would be a second place for the two to disagree.
    """

    cap = max(1, int(max_parallel))
    with _GLOBAL_LIMITERS_LOCK:
        limiter = _GLOBAL_LIMITERS.get(cap)
        if limiter is None:
            limiter = threading.BoundedSemaphore(cap)
            _GLOBAL_LIMITERS[cap] = limiter
        return limiter


@dataclass(frozen=True, slots=True)
class BatchExecution:
    """One successful batch: its parsed reply and the provider call behind it."""

    payload: dict[str, Any]
    provider: ProviderCallResult


@dataclass(frozen=True, slots=True)
class BatchOutcome:
    """The durable, inspectable record of one batch request."""

    batch: PlannedBatch
    state: str
    attempts: int
    started_at: datetime
    finished_at: datetime
    duration_ms: int
    payload: dict[str, Any] | None = None
    provider: ProviderCallResult | None = None
    error_code: str | None = None
    error_message: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.state == SUCCEEDED

    @property
    def page_indexes(self) -> tuple[int, ...]:
        return self.batch.page_indexes

    def describe(self) -> dict[str, Any]:
        """What the API, the UI and the audit event may show about this batch.

        The pool is named by its identifier, never by the key: the key itself
        never leaves the credential lease.
        """

        provider = self.provider
        return {
            "number": self.batch.number,
            "pages": list(self.page_indexes),
            "image_only_pages": list(self.batch.image_only_pages),
            "state": self.state,
            "attempts": self.attempts,
            "duration_ms": self.duration_ms,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat(),
            "model": provider.response.model if provider is not None else None,
            "pool_id": provider.pool_id if provider is not None else None,
            "request_id": (
                provider.response.provider_request_id if provider is not None else None
            ),
            "usage_id": str(provider.usage_id) if provider is not None else None,
            "input_tokens": (
                provider.response.usage.input_tokens if provider is not None else None
            ),
            "output_tokens": (
                provider.response.usage.output_tokens if provider is not None else None
            ),
            "prompt_version": provider.prompt.version if provider is not None else None,
            "error_code": self.error_code,
            "error": self.error_message,
        }


def _failure(
    batch: PlannedBatch,
    *,
    attempts: int,
    started_at: datetime,
    started_clock: float,
    code: str | None,
    message: str,
) -> BatchOutcome:
    return BatchOutcome(
        batch=batch,
        state=FAILED,
        attempts=attempts,
        started_at=started_at,
        finished_at=utcnow(),
        duration_ms=int((time.perf_counter() - started_clock) * 1000),
        error_code=code,
        error_message=message,
    )


def _run_one(
    batch: PlannedBatch,
    *,
    execute: Callable[[PlannedBatch], BatchExecution],
    max_attempts: int,
    limiter: threading.BoundedSemaphore | None,
    sleep: Callable[[float], None],
) -> BatchOutcome:
    started_at = utcnow()
    started_clock = time.perf_counter()
    attempts = 0
    while attempts < max_attempts:
        attempts += 1
        try:
            with limiter if limiter is not None else nullcontext():
                execution = execute(batch)
        except AppError as error:
            if error.code in RETRYABLE_FAILURES and attempts < max_attempts:
                # Bounded backoff before re-asking.  The provider call already
                # honours a Retry-After; this wait is for the whole batch.
                sleep(min(2.0 ** (attempts - 1), 4.0))
                continue
            return _failure(
                batch,
                attempts=attempts,
                started_at=started_at,
                started_clock=started_clock,
                code=error.code.value,
                message=error.message,
            )
        except Exception as error:  # one batch's defect must not cancel its siblings
            return _failure(
                batch,
                attempts=attempts,
                started_at=started_at,
                started_clock=started_clock,
                code="INTERNAL",
                message=f"{type(error).__name__}: {error}",
            )
        else:
            return BatchOutcome(
                batch=batch,
                state=SUCCEEDED,
                attempts=attempts,
                started_at=started_at,
                finished_at=utcnow(),
                duration_ms=int((time.perf_counter() - started_clock) * 1000),
                payload=execution.payload,
                provider=execution.provider,
            )
    # Unreachable while max_attempts >= 1, which the setting enforces.
    return _failure(
        batch,
        attempts=attempts,
        started_at=started_at,
        started_clock=started_clock,
        code="INTERNAL",
        message="no attempt was made",
    )


def run_batch_plan(
    plan: PagePlan,
    *,
    execute: Callable[[PlannedBatch], BatchExecution],
    concurrency: int,
    max_attempts: int = 1,
    limiter: threading.BoundedSemaphore | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> list[BatchOutcome]:
    """Dispatch the plan's batches concurrently and return one outcome per batch.

    ``execute`` runs in a worker thread and must create its own database session:
    a SQLAlchemy session is not shareable between threads, which is also why the
    caller builds one provider-call service per thread.

    Outcomes are returned in batch order regardless of completion order, so the
    merge sees the document's own page order.
    """

    plan.validate()
    return run_batches(
        plan.batches,
        execute=execute,
        concurrency=concurrency,
        max_attempts=max_attempts,
        limiter=limiter,
        sleep=sleep,
    )


def run_batches(
    batches: Sequence[PlannedBatch],
    *,
    execute: Callable[[PlannedBatch], BatchExecution],
    concurrency: int,
    max_attempts: int = 1,
    limiter: threading.BoundedSemaphore | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> list[BatchOutcome]:
    """Run a subset of an already-validated plan's batches concurrently.

    A resumed extraction has some batches stored and only the rest to read, so
    the dispatcher has to accept a subset.  The subset is built by the caller
    from a plan that was validated as a whole, so coverage is still checked
    exactly once, against the whole document.
    """

    if not batches:
        return []
    workers = max(1, min(int(concurrency), len(batches)))
    outcomes: dict[int, BatchOutcome] = {}
    collected = threading.Lock()

    def run(batch: PlannedBatch) -> None:
        outcome = _run_one(
            batch,
            execute=execute,
            max_attempts=max(1, int(max_attempts)),
            limiter=limiter,
            sleep=sleep,
        )
        with collected:
            outcomes[batch.number] = outcome

    if workers == 1:
        for batch in batches:
            run(batch)
    else:
        with ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="aetrix-extraction-batch"
        ) as pool:
            futures = [pool.submit(run, batch) for batch in batches]
            for future in futures:
                # ``run`` records failures itself; this only surfaces a bug in
                # the runner, which must not be mistaken for a provider failure.
                future.result()
    return [outcomes[batch.number] for batch in batches]


def failed_outcomes(outcomes: Sequence[BatchOutcome]) -> list[BatchOutcome]:
    return [outcome for outcome in outcomes if not outcome.succeeded]


def payload_from(result: ProviderCallResult, *, label: str) -> dict[str, Any]:
    """One batch's JSON reply, or a typed refusal naming the usage row.

    A reply that is not a JSON object is a property of that request, not of the
    document, so the usage id travels with the refusal: the ledger row is what a
    person can inspect afterwards.
    """

    try:
        payload = parse_json_text(result.response.text)
    except ValueError as error:
        raise AppError(
            ErrorCode.EXTRACTION_INVALID,
            f"{label} was not valid JSON.",
            details={"usage_id": str(result.usage_id)},
        ) from error
    if not isinstance(payload, dict):
        raise AppError(
            ErrorCode.EXTRACTION_INVALID,
            f"{label} was not a JSON object.",
            details={"usage_id": str(result.usage_id)},
        )
    return payload
