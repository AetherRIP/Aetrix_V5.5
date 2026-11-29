"""Durable request budgets for one correction operation.

The provider path enforces a ceiling, but a ceiling counted in a local variable
is only true for one worker call.  A reclaimed lease, a worker restart or a
duplicate delivery each build a new ``ProviderCallService`` and would start the
count again -- which is exactly how a six-request marking route can spend more
than six requests while every individual call looks bounded.

This module owns the durable row instead:

* ``open_or_resume_marking`` returns the job's existing marking operation, so a
  resume continues the same allowance;
* ``open_or_resume_verification`` does the same for the verification manifest,
  which is a separate allowance and never counted against marking;
* ``try_reserve`` is one atomic ``UPDATE ... WHERE reserved < max``: two workers
  cannot both spend the last request, and no reservation is committed after the
  allowance is gone;
* ``begin_new_operation`` is the *only* way a fresh allowance appears, and it is
  called from an explicit, authorised retry -- never from a worker retry.

Nothing here calls a provider or changes an award.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..core.config import Settings
from ..core.ids import utcnow
from ..db.models import CorrectionJob, CorrectionOperation

KIND_MARKING = "MARKING"
KIND_VERIFICATION = "VERIFICATION"

STATUS_OPEN = "OPEN"
STATUS_CLOSED = "CLOSED"
STATUS_EXHAUSTED = "EXHAUSTED"

#: Kinds whose requests are verification, not marking.  ``double_check`` buys a
#: second marking but it is a verification task: counting it against the marking
#: route would let a checker consume a marking model's only opportunity.
VERIFICATION_PURPOSES = frozenset(
    {"transcription", "double_check", "criterion_adjudication", "review"}
)


class BudgetExhausted(RuntimeError):
    """A durable operation allowance is spent.

    Deliberately not an ``AppError``: the provider path maps retryable provider
    codes onto a job-level retry, and a spent allowance is not a reason to park a
    paper that already holds marks.  Stages catch this, stop buying requests, and
    leave the remaining checks explicitly unfinished.
    """

    def __init__(self, operation: CorrectionOperation) -> None:
        self.kind = operation.kind
        self.operation_id = str(operation.id)
        self.max_requests = int(operation.max_requests)
        self.reserved_requests = int(operation.reserved_requests)
        super().__init__(
            f"The {operation.kind.lower()} request allowance for this job is "
            f"spent ({operation.reserved_requests} of {operation.max_requests} "
            "requests reserved). No further provider request was sent."
        )

    def describe(self) -> dict[str, Any]:
        return {
            "budget_exhausted": True,
            "kind": self.kind,
            "operation_id": self.operation_id,
            "max_requests": self.max_requests,
            "reserved_requests": self.reserved_requests,
            "remaining_requests": 0,
            "message": str(self),
        }


def marking_allowance(settings: Settings) -> int:
    """The hard ceiling for one marking operation (one request per model + retry)."""

    return max(1, int(settings.provider.max_requests_per_operation))


def verification_manifest(
    settings: Settings,
    *,
    question_count: int,
    double_check_budget: int,
) -> dict[str, Any]:
    """The planned verification tasks, before any request is bought.

    One independent reading per scoreable question at most (a batch request
    covers several), one second marking per selected question, and one
    criterion adjudication per awarded question when that stage is required.
    The retry allowance is added on top and is bounded by configuration, so the
    manifest -- not an arbitrary global number -- is what the allowance is
    derived from.
    """

    questions = max(0, int(question_count))
    readings = questions
    second_opinions = max(0, int(double_check_budget))
    adjudications = (
        questions if bool(settings.marking.criterion_adjudication_enabled) else 0
    )
    planned = readings + second_opinions + adjudications
    retries = max(0, int(settings.marking.verification_retry_allowance))
    return {
        "questions": questions,
        "tasks": {
            "independent_reading": readings,
            "double_check": second_opinions,
            "criterion_adjudication": adjudications,
        },
        "planned_requests": planned,
        "retry_allowance": retries,
        "maximum_requests": max(1, planned + retries),
    }


def _latest(session: Session, job_id: uuid.UUID, kind: str) -> CorrectionOperation | None:
    return session.scalars(
        select(CorrectionOperation)
        .where(
            CorrectionOperation.job_id == job_id,
            CorrectionOperation.kind == kind,
        )
        .order_by(CorrectionOperation.operation_number.desc())
        .limit(1)
    ).first()


def open_or_resume(
    session: Session,
    job: CorrectionJob,
    *,
    kind: str,
    max_requests: int,
    attempt_number: int = 1,
) -> CorrectionOperation:
    """The job's operation of this kind, created once and then reused.

    An automatic retry, a reclaimed lease and a duplicate delivery all land here
    and all get the same row, so the allowance survives the worker.
    """

    existing = _latest(session, job.id, kind)
    if existing is not None and existing.status == STATUS_OPEN:
        return existing
    if existing is not None:
        # A closed operation was closed by an explicit retry, which is the only
        # path allowed to grant another allowance.  Continue from the next
        # number rather than rewriting the closed row's history.
        return begin_new_operation(
            session,
            job,
            kind=kind,
            max_requests=max_requests,
            attempt_number=attempt_number,
        )
    operation = CorrectionOperation(
        tenant_id=job.tenant_id,
        job_id=job.id,
        kind=kind,
        operation_number=1,
        attempt_number=max(1, int(attempt_number)),
        max_requests=max(1, int(max_requests)),
        status=STATUS_OPEN,
        opened_at=utcnow(),
    )
    session.add(operation)
    session.commit()
    session.refresh(operation)
    return operation


def begin_new_operation(
    session: Session,
    job: CorrectionJob,
    *,
    kind: str,
    max_requests: int,
    attempt_number: int = 1,
) -> CorrectionOperation:
    """Open the next operation after an explicit, authorised retry.

    The previous row is closed, never reset: its usage history stays readable and
    the new allowance is visibly a second one.
    """

    previous = _latest(session, job.id, kind)
    number = 1 if previous is None else int(previous.operation_number) + 1
    if previous is not None:
        previous.status = (
            STATUS_EXHAUSTED
            if int(previous.reserved_requests) >= int(previous.max_requests)
            else STATUS_CLOSED
        )
        previous.closed_at = utcnow()
    operation = CorrectionOperation(
        tenant_id=job.tenant_id,
        job_id=job.id,
        kind=kind,
        operation_number=number,
        attempt_number=max(1, int(attempt_number)),
        max_requests=max(1, int(max_requests)),
        status=STATUS_OPEN,
        previous_operation_id=previous.id if previous is not None else None,
        opened_at=utcnow(),
    )
    session.add(operation)
    session.commit()
    session.refresh(operation)
    return operation


def close_operations(session: Session, job: CorrectionJob) -> list[CorrectionOperation]:
    """Close every open allowance for a job.  Only an explicit retry calls this."""

    closed: list[CorrectionOperation] = []
    for operation in operations_for_job(session, job):
        if operation.status != STATUS_OPEN:
            continue
        operation.status = (
            STATUS_EXHAUSTED
            if int(operation.reserved_requests) >= int(operation.max_requests)
            else STATUS_CLOSED
        )
        operation.closed_at = utcnow()
        closed.append(operation)
    session.commit()
    return closed


def try_reserve(
    session: Session,
    operation: CorrectionOperation,
    *,
    model: str,
    pool_id: str | None = None,
) -> bool:
    """Reserve one request atomically.  ``False`` means the allowance is spent."""

    result = session.execute(
        update(CorrectionOperation)
        .where(
            CorrectionOperation.id == operation.id,
            CorrectionOperation.reserved_requests < CorrectionOperation.max_requests,
        )
        .values(reserved_requests=CorrectionOperation.reserved_requests + 1)
    )
    if result.rowcount != 1:
        session.rollback()
        return False
    session.commit()
    session.refresh(operation)
    models = list(operation.models_attempted or [])
    if model and model not in models:
        models.append(model)
        operation.models_attempted = models
    if pool_id:
        pools = list(operation.pools or [])
        if pool_id not in pools:
            pools.append(pool_id)
            operation.pools = pools
    session.commit()
    return True


def release(session: Session, operation: CorrectionOperation) -> None:
    """Give back a reservation no request was sent against (no key was leased)."""

    session.execute(
        update(CorrectionOperation)
        .where(
            CorrectionOperation.id == operation.id,
            CorrectionOperation.reserved_requests > 0,
        )
        .values(reserved_requests=CorrectionOperation.reserved_requests - 1)
    )
    session.commit()
    session.refresh(operation)


def settle(
    session: Session,
    operation_id: uuid.UUID,
    *,
    success: bool,
    transient_retry: bool = False,
) -> None:
    """Record the outcome of a reserved request.  Never rewrites a reservation."""

    values: dict[str, Any] = {
        "completed_requests": CorrectionOperation.completed_requests
        + (1 if success else 0),
        "failed_requests": CorrectionOperation.failed_requests + (0 if success else 1),
    }
    if transient_retry:
        values["transient_retries_used"] = (
            CorrectionOperation.transient_retries_used + 1
        )
    session.execute(
        update(CorrectionOperation)
        .where(CorrectionOperation.id == operation_id)
        .values(**values)
    )
    session.commit()


def describe(operation: CorrectionOperation, *, job_finished: bool = False) -> dict[str, Any]:
    """A reader-facing summary.  Counts are requests, never task rows."""

    reserved = int(operation.reserved_requests)
    maximum = int(operation.max_requests)
    if reserved >= maximum:
        status = STATUS_EXHAUSTED
    elif operation.status == STATUS_CLOSED or job_finished:
        status = STATUS_CLOSED
    else:
        status = STATUS_OPEN
    return {
        "id": str(operation.id),
        "kind": operation.kind,
        "operation_number": int(operation.operation_number),
        "attempt_number": int(operation.attempt_number),
        "status": status,
        "max_requests": maximum,
        "reserved_requests": reserved,
        "completed_requests": int(operation.completed_requests),
        "failed_requests": int(operation.failed_requests),
        "transient_retries_used": int(operation.transient_retries_used),
        "remaining_requests": max(0, maximum - reserved),
        "models_attempted": list(operation.models_attempted or []),
        "pools": list(operation.pools or []),
        "previous_operation_id": (
            str(operation.previous_operation_id)
            if operation.previous_operation_id
            else None
        ),
        # ISO strings: this dict is also written into a job event's JSON column,
        # and a datetime is not serialisable there.
        "opened_at": (
            operation.opened_at.isoformat() if operation.opened_at else None
        ),
        "closed_at": (
            operation.closed_at.isoformat() if operation.closed_at else None
        ),
    }


def operations_for_job(session: Session, job: CorrectionJob) -> list[CorrectionOperation]:
    return list(
        session.scalars(
            select(CorrectionOperation)
            .where(CorrectionOperation.job_id == job.id)
            .order_by(CorrectionOperation.kind.asc(), CorrectionOperation.operation_number.asc())
        )
    )


__all__ = [
    "KIND_MARKING",
    "KIND_VERIFICATION",
    "STATUS_CLOSED",
    "STATUS_EXHAUSTED",
    "STATUS_OPEN",
    "VERIFICATION_PURPOSES",
    "BudgetExhausted",
    "begin_new_operation",
    "close_operations",
    "describe",
    "marking_allowance",
    "open_or_resume",
    "operations_for_job",
    "release",
    "settle",
    "try_reserve",
    "verification_manifest",
]
