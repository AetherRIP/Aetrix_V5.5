"""The batches of one extraction really run at the same time, and bounded.

These tests instrument the provider call itself, not the scheduling structure:
they measure how many executions were in flight together, which is the property
a naive "create the tasks, then await them one at a time" implementation would
fail.  They also pin the failure policy: one batch's failure does not cancel its
siblings, a retry repeats only the failed batch, and a deterministic refusal is
not re-requested.
"""

from __future__ import annotations

import threading
import time
import uuid

import pytest
from app.core.errors import AppError, ErrorCode
from app.correction.page_images import FittedImages
from app.documents.batch_runner import (
    BatchExecution,
    extraction_limiter,
    run_batch_plan,
)
from app.documents.batches import BATCH_MAX_PAGES, PagePlan, PlannedBatch, SourcePage
from app.prompts.registry import PromptAsset
from app.providers.base import LLMResponse, TokenUsage
from app.services.provider_calls import ProviderCallResult


def _batch(number: int, indexes: list[int]) -> PlannedBatch:
    pages = tuple(SourcePage(index, None, b"image") for index in indexes)
    fitted = FittedImages(
        images=tuple(b"image" for _ in pages),
        mime="image/png",
        method="PNG",
        scale=1.0,
        quality=None,
        total_bytes=len(pages),
    )
    return PlannedBatch(number=number, pages=pages, fitted=fitted)


def _plan(batch_sizes: list[int]) -> PagePlan:
    batches: list[PlannedBatch] = []
    first = 1
    for size in batch_sizes:
        batches.append(_batch(len(batches) + 1, list(range(first, first + size))))
        first += size
    pages = tuple(page for batch in batches for page in batch.pages)
    return PagePlan(
        source_pages=pages, max_pages_per_batch=BATCH_MAX_PAGES, batches=tuple(batches)
    )


def _provider_result(pool_id: str = "pool-a") -> ProviderCallResult:
    prompt = PromptAsset(
        prompt_id="blueprint_extraction",
        version=2,
        path="blueprint_extraction/v2.md",
        model_role="primary",
        content_hash="h",
        content="c",
    )
    return ProviderCallResult(
        response=LLMResponse(
            text="{}",
            model="gemini-test",
            usage=TokenUsage(input_tokens=1, output_tokens=2, cached_tokens=0),
            provider_request_id="request-1",
        ),
        usage_id=uuid.uuid4(),
        prompt=prompt,
        prompt_version_id=uuid.uuid4(),
        cost_usd=None,
        provider_name="fake",
        pool_id=pool_id,
    )


class _Tracker:
    """Count executions in flight, per batch, with a short real call."""

    def __init__(self, delay: float = 0.12) -> None:
        self.delay = delay
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.calls: dict[int, int] = {}

    def execute(self, batch: PlannedBatch) -> BatchExecution:
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.calls[batch.number] = self.calls.get(batch.number, 0) + 1
        try:
            time.sleep(self.delay)
            return BatchExecution(payload={"questions": []}, provider=_provider_result())
        finally:
            with self.lock:
                self.active -= 1


def test_n_one_runs_batches_sequentially() -> None:
    tracker = _Tracker()

    outcomes = run_batch_plan(
        _plan([1, 1, 1]), execute=tracker.execute, concurrency=1, sleep=lambda _: None
    )

    assert [outcome.state for outcome in outcomes] == ["SUCCEEDED"] * 3
    assert tracker.max_active == 1


def test_n_two_has_two_batches_in_flight_and_no_more() -> None:
    tracker = _Tracker()

    outcomes = run_batch_plan(
        _plan([1, 1, 1]), execute=tracker.execute, concurrency=2, sleep=lambda _: None
    )

    assert all(outcome.succeeded for outcome in outcomes)
    assert tracker.max_active == 2
    assert sorted(tracker.calls) == [1, 2, 3]


def test_a_higher_limit_runs_every_eligible_batch_together() -> None:
    tracker = _Tracker(delay=0.2)

    outcomes = run_batch_plan(
        _plan([1, 1, 1, 1]), execute=tracker.execute, concurrency=8, sleep=lambda _: None
    )

    assert len(outcomes) == 4
    assert tracker.max_active == 4


def test_the_process_limit_bounds_concurrent_requests() -> None:
    tracker = _Tracker()

    outcomes = run_batch_plan(
        _plan([1, 1, 1, 1]),
        execute=tracker.execute,
        concurrency=4,
        limiter=extraction_limiter(1),
        sleep=lambda _: None,
    )

    assert all(outcome.succeeded for outcome in outcomes)
    assert tracker.max_active == 1


def test_outcomes_keep_page_order_not_completion_order() -> None:
    tracker = _Tracker(delay=0.02)

    outcomes = run_batch_plan(
        _plan([1, 2, 1]), execute=tracker.execute, concurrency=3, sleep=lambda _: None
    )

    assert [outcome.batch.number for outcome in outcomes] == [1, 2, 3]
    assert [outcome.page_indexes for outcome in outcomes] == [(1,), (2, 3), (4,)]


def test_one_failure_does_not_cancel_the_others() -> None:
    tracker = _Tracker(delay=0.01)

    def execute(batch: PlannedBatch) -> BatchExecution:
        if batch.number == 2:
            with tracker.lock:
                tracker.calls[batch.number] = tracker.calls.get(batch.number, 0) + 1
            raise AppError(ErrorCode.EXTRACTION_INVALID, "batch two is unusable")
        return tracker.execute(batch)

    outcomes = run_batch_plan(
        _plan([1, 1, 1]), execute=execute, concurrency=3, sleep=lambda _: None
    )

    assert [outcome.state for outcome in outcomes] == ["SUCCEEDED", "FAILED", "SUCCEEDED"]
    assert tracker.calls[1] == 1 and tracker.calls[3] == 1
    # A deterministic refusal is not re-requested.
    assert tracker.calls[2] == 1
    assert outcomes[1].error_code == ErrorCode.EXTRACTION_INVALID.value


def test_only_the_failed_batch_is_retried() -> None:
    tracker = _Tracker(delay=0.01)

    def execute(batch: PlannedBatch) -> BatchExecution:
        if batch.number == 2:
            with tracker.lock:
                tracker.calls[batch.number] = tracker.calls.get(batch.number, 0) + 1
                attempt = tracker.calls[batch.number]
            if attempt == 1:
                raise AppError(ErrorCode.PROVIDER_UNAVAILABLE, "provider overloaded")
            return BatchExecution(payload={"questions": []}, provider=_provider_result())
        return tracker.execute(batch)

    outcomes = run_batch_plan(
        _plan([1, 1, 1]),
        execute=execute,
        concurrency=3,
        max_attempts=2,
        sleep=lambda _: None,
    )

    assert [outcome.state for outcome in outcomes] == ["SUCCEEDED"] * 3
    assert outcomes[1].attempts == 2
    assert outcomes[0].attempts == 1 and outcomes[2].attempts == 1
    # Only the failed batch was sent twice; the successful ones were not re-run.
    assert tracker.calls == {1: 1, 2: 2, 3: 1}


def test_retries_are_bounded() -> None:
    calls: dict[int, int] = {}
    lock = threading.Lock()

    def execute(batch: PlannedBatch) -> BatchExecution:
        with lock:
            calls[batch.number] = calls.get(batch.number, 0) + 1
        raise AppError(ErrorCode.PROVIDER_UNAVAILABLE, "still overloaded")

    outcomes = run_batch_plan(
        _plan([1]),
        execute=execute,
        concurrency=1,
        max_attempts=3,
        sleep=lambda _: None,
    )

    assert outcomes[0].state == "FAILED"
    assert outcomes[0].attempts == 3
    assert calls == {1: 3}


def test_an_internal_defect_is_reported_not_raised() -> None:
    def execute(batch: PlannedBatch) -> BatchExecution:
        raise RuntimeError("programming error")

    outcomes = run_batch_plan(
        _plan([1]), execute=execute, concurrency=1, sleep=lambda _: None
    )

    assert outcomes[0].state == "FAILED"
    assert outcomes[0].error_code == "INTERNAL"
    assert "programming error" in (outcomes[0].error_message or "")


@pytest.mark.parametrize("concurrency", [1, 2, 8])
def test_an_invalid_plan_is_refused_before_any_request(concurrency: int) -> None:
    plan = PagePlan(
        source_pages=(SourcePage(1, None, b"image"), SourcePage(2, None, b"image")),
        max_pages_per_batch=BATCH_MAX_PAGES,
        batches=(_batch(1, [1]),),
    )
    sent: list[int] = []

    with pytest.raises(ValueError):
        run_batch_plan(
            plan,
            execute=lambda batch: sent.append(batch.number),  # type: ignore[arg-type]
            concurrency=concurrency,
            sleep=lambda _: None,
        )

    assert sent == []
