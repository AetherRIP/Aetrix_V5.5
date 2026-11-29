"""Durable request budgets, against real PostgreSQL.

These tests use the same loopback database the rest of the integration suite
uses.  They prove the property an in-process counter could not: a reservation is
atomic, a resumed execution continues the same allowance, and only an explicit
retry opens a new one.
"""

from __future__ import annotations

import pytest
from app.core.config import get_settings
from app.db.models import CorrectionJob
from app.services import operation_budget

pytestmark = pytest.mark.integration


def _job(db_session, paper, identity, *, key: str = "budget-0001") -> CorrectionJob:
    job = CorrectionJob(
        tenant_id=identity.tenant_a.id,
        assignment_id=paper.assignment.id,
        submission_id=paper.submission.id,
        blueprint_version_id=paper.blueprint.id,
        scheme_version_id=paper.scheme_version.id,
        idempotency_key=key,
        request_hash="b" * 64,
        state="CREATED",
    )
    db_session.add(job)
    db_session.commit()
    return job


def test_marking_allowance_is_created_once_and_reused(db_session, paper, identity) -> None:
    job = _job(db_session, paper, identity)
    settings = get_settings()

    first = operation_budget.open_or_resume(
        db_session,
        job,
        kind=operation_budget.KIND_MARKING,
        max_requests=operation_budget.marking_allowance(settings),
        attempt_number=1,
    )
    # A reclaimed lease is a *new* attempt; it must not open a new allowance.
    second = operation_budget.open_or_resume(
        db_session,
        job,
        kind=operation_budget.KIND_MARKING,
        max_requests=operation_budget.marking_allowance(settings),
        attempt_number=2,
    )

    assert first.id == second.id
    assert first.operation_number == 1
    assert first.max_requests == settings.provider.max_requests_per_operation == 6


def test_reservation_stops_exactly_at_the_ceiling(db_session, paper, identity) -> None:
    job = _job(db_session, paper, identity, key="budget-0002")
    operation = operation_budget.open_or_resume(
        db_session, job, kind=operation_budget.KIND_MARKING, max_requests=6
    )

    accepted = [
        operation_budget.try_reserve(db_session, operation, model=f"model-{index}")
        for index in range(6)
    ]
    assert accepted == [True] * 6
    # Request seven is impossible: no model is leased and no request is sent.
    assert operation_budget.try_reserve(db_session, operation, model="model-7") is False

    db_session.refresh(operation)
    assert operation.reserved_requests == 6
    assert operation.remaining_requests == 0
    assert operation_budget.describe(operation)["status"] == "EXHAUSTED"


def test_a_second_worker_cannot_spend_the_last_request(
    db_session, session_factory, paper, identity
) -> None:
    job = _job(db_session, paper, identity, key="budget-0003")
    operation = operation_budget.open_or_resume(
        db_session, job, kind=operation_budget.KIND_MARKING, max_requests=1
    )
    operation_id = operation.id

    first_worker = session_factory()
    second_worker = session_factory()
    try:
        first_row = first_worker.get(operation_budget.CorrectionOperation, operation_id)
        second_row = second_worker.get(
            operation_budget.CorrectionOperation, operation_id
        )
        assert operation_budget.try_reserve(first_worker, first_row, model="a") is True
        assert operation_budget.try_reserve(second_worker, second_row, model="b") is False
    finally:
        first_worker.close()
        second_worker.close()


def test_explicit_retry_opens_a_second_operation_without_rewriting_history(
    db_session, paper, identity
) -> None:
    job = _job(db_session, paper, identity, key="budget-0004")
    first = operation_budget.open_or_resume(
        db_session, job, kind=operation_budget.KIND_MARKING, max_requests=6
    )
    for index in range(6):
        operation_budget.try_reserve(db_session, first, model=f"m{index}")

    operation_budget.close_operations(db_session, job)
    second = operation_budget.open_or_resume(
        db_session, job, kind=operation_budget.KIND_MARKING, max_requests=6
    )

    assert second.id != first.id
    assert second.operation_number == 2
    assert second.previous_operation_id == first.id
    db_session.refresh(first)
    # The spent allowance keeps its history and cannot be spent again.
    assert first.reserved_requests == 6
    assert first.status == operation_budget.STATUS_EXHAUSTED
    assert second.reserved_requests == 0
    assert second.remaining_requests == 6


def test_verification_allowance_is_separate_from_marking(db_session, paper, identity) -> None:
    job = _job(db_session, paper, identity, key="budget-0005")
    settings = get_settings()
    marking = operation_budget.open_or_resume(
        db_session, job, kind=operation_budget.KIND_MARKING, max_requests=6
    )
    manifest = operation_budget.verification_manifest(
        settings, question_count=40, double_check_budget=12
    )
    verification = operation_budget.open_or_resume(
        db_session,
        job,
        kind=operation_budget.KIND_VERIFICATION,
        max_requests=manifest["maximum_requests"],
    )

    for index in range(6):
        operation_budget.try_reserve(db_session, marking, model=f"m{index}")

    assert operation_budget.try_reserve(db_session, marking, model="m7") is False
    # Marking being spent says nothing about the verification allowance.
    assert operation_budget.try_reserve(
        db_session, verification, model="gemini-3.1-flash-lite"
    ) is True
    db_session.refresh(verification)
    assert verification.reserved_requests == 1
    assert verification.max_requests == 40 + 12 + settings.marking.verification_retry_allowance


def test_verification_manifest_is_derived_from_the_planned_tasks() -> None:
    settings = get_settings()
    manifest = operation_budget.verification_manifest(
        settings, question_count=39, double_check_budget=12
    )

    assert manifest["tasks"]["independent_reading"] == 39
    assert manifest["tasks"]["double_check"] == 12
    assert manifest["planned_requests"] == 39 + 12
    assert manifest["retry_allowance"] <= 5
    assert manifest["maximum_requests"] == 39 + 12 + manifest["retry_allowance"]


def test_settlement_records_outcomes_and_never_resets_the_reservation(
    db_session, paper, identity
) -> None:
    job = _job(db_session, paper, identity, key="budget-0006")
    operation = operation_budget.open_or_resume(
        db_session, job, kind=operation_budget.KIND_VERIFICATION, max_requests=3
    )
    assert operation_budget.try_reserve(db_session, operation, model="lite") is True
    operation_budget.settle(db_session, operation.id, success=True)
    operation_budget.settle(
        db_session, operation.id, success=False, transient_retry=True
    )

    db_session.refresh(operation)
    assert operation.reserved_requests == 1
    assert operation.completed_requests == 1
    assert operation.failed_requests == 1
    assert operation.transient_retries_used == 1

    # A released reservation gives the slot back: no request left the process.
    assert operation_budget.try_reserve(db_session, operation, model="lite") is True
    operation_budget.release(db_session, operation)
    db_session.refresh(operation)
    assert operation.reserved_requests == 1


def test_exhausted_allowance_is_not_a_provider_outage(db_session, paper, identity) -> None:
    job = _job(db_session, paper, identity, key="budget-0007")
    operation = operation_budget.open_or_resume(
        db_session, job, kind=operation_budget.KIND_VERIFICATION, max_requests=1
    )
    operation_budget.try_reserve(db_session, operation, model="lite")
    db_session.refresh(operation)

    with pytest.raises(operation_budget.BudgetExhausted) as raised:
        raise operation_budget.BudgetExhausted(operation)

    described = raised.value.describe()
    assert described["budget_exhausted"] is True
    assert described["remaining_requests"] == 0
    assert described["operation_id"] == str(operation.id)
    # It is not an AppError, so the provider path cannot turn it into a retry.
    assert not hasattr(raised.value, "code")


def test_operations_are_scoped_to_their_job(db_session, paper, identity) -> None:
    first = _job(db_session, paper, identity, key="budget-0008")
    second = _job(db_session, paper, identity, key="budget-0009")
    one = operation_budget.open_or_resume(
        db_session, first, kind=operation_budget.KIND_MARKING, max_requests=6
    )
    other = operation_budget.open_or_resume(
        db_session, second, kind=operation_budget.KIND_MARKING, max_requests=6
    )

    assert one.id != other.id
    assert {
        row.id for row in operation_budget.operations_for_job(db_session, first)
    } == {one.id}
