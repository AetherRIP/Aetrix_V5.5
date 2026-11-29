"""The extraction half of the worker: claim a job, read it, store it.

The runner reuses the correction worker's disciplines rather than inventing a
second scheduler: one process loop, one lease per job, ``FOR UPDATE SKIP
LOCKED`` claims, a heartbeat, and a reaper for workers that disappeared.  What is
different is what the job does — page planning, a bounded number of Gemini
requests, a deterministic merge — and the fact that **each batch's reply is
committed as it arrives**.  That last property is the whole point: a job that
loses its worker, its lease or its process resumes from the batches already
stored instead of paying for the same pages again.

A job reaches ``SUCCEEDED`` only after ``finalize`` — the same merge and
completeness gate the synchronous path used — has produced a stored draft.  A
provider reply is not a result.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..core.config import Settings
from ..core.errors import AppError, ErrorCode
from ..core.ids import utcnow
from ..core.logging import get_logger, log_context
from ..core.security import Principal
from ..db.extraction_models import ExtractionBatch, ExtractionJob
from ..db.extraction_repository import ExtractionBatchRepository, ExtractionJobRepository
from ..db.models import User
from ..documents.batch_runner import (
    SUCCEEDED,
    BatchOutcome,
    extraction_limiter,
    run_batches,
)
from ..jobs.states import JobState  # noqa: F401  (shared worker vocabulary)
from ..prompts.registry import PromptRegistry
from ..providers.base import LLMProvider
from ..services.provider_calls import ProviderCallService
from ..services.scheme_criteria import SchemeCriteriaService
from ..storage.base import Storage
from .blueprint_extraction import BlueprintExtractionService
from .extraction_jobs import BLUEPRINT, ExtractionJobService, stored_provider
from .extraction_states import ExtractionJobState

log = get_logger("aetrix.extraction")

#: Codes that mean "this may work later", so the job waits instead of failing.
_RETRYABLE_CODES = frozenset(
    {ErrorCode.PROVIDER_UNAVAILABLE, ErrorCode.SERVICE_NOT_READY}
)


@dataclass(frozen=True, slots=True)
class _Parked(Exception):
    """Internal control flow: the job stopped and has already been recorded."""

    state: ExtractionJobState


class ExtractionJobRunner:
    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        settings: Settings,
        storage: Storage,
        registry: PromptRegistry,
        provider: LLMProvider,
        worker_id: str,
        stop_event: threading.Event | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._storage = storage
        self._registry = registry
        self._provider = provider
        self._sleep = sleep
        self.worker_id = worker_id
        self._stop = stop_event or threading.Event()

    # -- loop ------------------------------------------------------------
    def run_once(self) -> str | None:
        with self._session_factory() as session:
            job = ExtractionJobRepository(session).claim_next(
                worker_id=self.worker_id,
                lease_seconds=self._settings.worker.lease_seconds,
            )
        if job is None:
            return None
        tenant_id, job_id = job.tenant_id, job.id
        with log_context(tenant_id=str(tenant_id), job_id=str(job_id)):
            heartbeat = self._start_heartbeat(job_id)
            try:
                self._execute(tenant_id, job_id)
            except _Parked:
                pass
            except Exception as error:  # never let one job stop the loop
                log.exception("extraction job failed unexpectedly")
                self._record_failure(
                    tenant_id,
                    job_id,
                    code="INTERNAL",
                    message=f"{type(error).__name__}: {error}",
                    retryable=True,
                    failure_class="INTERNAL",
                )
            finally:
                self._stop_heartbeat(heartbeat)
        return str(job_id)

    def run_forever(self) -> None:
        with self._session_factory() as session:
            reaped = ExtractionJobRepository(session).reap_expired(
                max_attempts=self._settings.worker.max_attempts
            )
        if reaped:
            log.warning(
                "recovered extraction jobs whose worker disappeared",
                extra={"extra_fields": {"count": reaped}},
            )
        while not self._stop.is_set():
            try:
                processed = self.run_once()
            except Exception:
                log.exception("extraction loop error")
                processed = None
            if processed is None:
                self._stop.wait(self._settings.worker.poll_interval_seconds)
        log.info("extraction worker stopped", extra={"extra_fields": {"worker": self.worker_id}})

    # -- one job ---------------------------------------------------------
    def _execute(self, tenant_id: uuid.UUID, job_id: uuid.UUID) -> None:
        session = self._session_factory()
        try:
            jobs = ExtractionJobRepository(session)
            batches = ExtractionBatchRepository(session)
            job = jobs.get(tenant_id, job_id, for_update=True)
            if job is None:
                return
            if job.cancel_requested:
                self._cancel(session, job, jobs)
                return
            principal = self._principal(session, job)
            state = ExtractionJobState(job.state)

            # VALIDATING / PLANNING: resolve the document and its page plan.
            if state in {
                ExtractionJobState.QUEUED,
                ExtractionJobState.VALIDATING,
                ExtractionJobState.FAILED,
            }:
                if state is not ExtractionJobState.VALIDATING:
                    job.error_code = None
                    job.error_message = None
                    jobs.transition(
                        job,
                        ExtractionJobState.VALIDATING,
                        detail={"worker": self.worker_id, "attempt": job.attempts},
                        actor=f"worker:{self.worker_id}",
                    )
                    session.commit()
                try:
                    prepared, service = self._prepare(session, job, principal)
                except AppError as error:
                    self._park_app_error(session, job, jobs, error)
                    raise _Parked(ExtractionJobState.FAILED) from error
                jobs.transition(
                    job,
                    ExtractionJobState.PLANNING,
                    detail={"worker": self.worker_id},
                    actor=f"worker:{self.worker_id}",
                )
                job.plan = prepared.plan.describe()
                job.batch_count = len(prepared.plan.batches)
                batches.plan_rows(
                    job,
                    prepared.plan.batches,
                    fingerprint=job.fingerprint,
                    prompt_version=job.prompt_version,
                    prompt_hash=job.prompt_hash,
                )
                session.commit()
                jobs.transition(
                    job,
                    ExtractionJobState.RUNNING,
                    detail={
                        "batches": job.batch_count,
                        "image_only_pages": list(prepared.plan.image_only_pages),
                        "pages": prepared.plan.total_pages,
                    },
                    actor=f"worker:{self.worker_id}",
                )
                job.plan = prepared.plan.describe()
                job.batch_count = job.batch_count or len(prepared.plan.batches)
                session.commit()
            else:
                # A recovered job (its worker died) re-plans from persisted state:
                # the plan is stored, and every successful batch row is reused.
                prepared, service = self._prepare(session, job, principal)
                if job.state != ExtractionJobState.RUNNING.value:
                    jobs.transition(
                        job,
                        ExtractionJobState.RUNNING,
                        detail={"resumed_from": job.state},
                        actor=f"worker:{self.worker_id}",
                    )
                    session.commit()

            plan = prepared.plan
            rows = batches.for_job(tenant_id, job_id)
            reusable = {
                row.batch_number
                for row in rows
                if row.state == "SUCCEEDED"
                and row.result
                and row.fingerprint == job.fingerprint
            }
            pending = [batch for batch in plan.batches if batch.number not in reusable]
            log.info(
                "extraction running",
                extra={
                    "extra_fields": {
                        "batches": len(plan.batches),
                        "reused": len(reusable),
                        "pending": len(pending),
                        "pages": plan.total_pages,
                    }
                },
            )
            if pending:
                self._dispatch(
                    session,
                    job,
                    prepared,
                    service,
                    pending,
                    prompt_version=job.prompt_version,
                )
            session.expire_all()
            job = jobs.get(tenant_id, job_id)
            if job is None:
                return
            if job.cancel_requested:
                self._cancel(session, job, jobs)
                return

            rows = batches.for_job(tenant_id, job_id)
            job.completed_batches = sum(
                1 for row in rows if row.state == "SUCCEEDED" and row.result
            )
            session.commit()
            failed = [row for row in rows if row.state != "SUCCEEDED" or not row.result]
            if failed:
                self._park_batch_failures(session, job, jobs, failed)
                raise _Parked(ExtractionJobState.RETRY_WAIT)

            jobs.transition(
                job,
                ExtractionJobState.MERGING,
                detail={
                    "batches": len(rows),
                    "reused": len(reusable),
                    "read_now": len(pending),
                },
                actor=f"worker:{self.worker_id}",
            )
            session.commit()

            outcomes = self._outcomes(plan, rows)
            try:
                result = service.finalize(prepared, outcomes)
            except AppError as error:
                self._park_app_error(session, job, jobs, error)
                raise _Parked(ExtractionJobState.FAILED) from error

            job = jobs.get(tenant_id, job_id)
            if job is None:
                return
            summary, blueprint_id = self._summary(result)
            job.result_summary = summary
            job.result_blueprint_version_id = blueprint_id
            jobs.transition(
                job,
                ExtractionJobState.VALIDATING_RESULT,
                detail={"summary": summary},
                actor=f"worker:{self.worker_id}",
            )
            session.commit()
            jobs.transition(
                job,
                ExtractionJobState.SUCCEEDED,
                detail={"summary": summary, "worker": self.worker_id},
                actor=f"worker:{self.worker_id}",
            )
            job.lease_owner = None
            job.lease_expires_at = None
            job.finished_at = utcnow()
            session.commit()
            log.info("extraction succeeded", extra={"extra_fields": summary})
        finally:
            session.close()

    # -- steps -----------------------------------------------------------
    def _prepare(
        self, session: Session, job: ExtractionJob, principal: Principal
    ) -> tuple[Any, Any]:
        if job.extraction_type == BLUEPRINT:
            service = BlueprintExtractionService(
                session,
                self._settings,
                self._storage,
                self._registry,
                ProviderCallService(session, self._settings, self._provider, self._registry),
                session_factory=self._session_factory,
            )
            prepared = service.prepare(
                principal,
                job.exam_id,
                job.scheme_version_id,
                prompt_version=job.prompt_version,
            )
            return prepared, service
        service = SchemeCriteriaService(
            session,
            self._settings,
            self._storage,
            self._registry,
            ProviderCallService(session, self._settings, self._provider, self._registry),
            session_factory=self._session_factory,
        )
        if job.blueprint_version_id is None:
            raise AppError(
                ErrorCode.BLUEPRINT_NOT_APPROVED,
                "This criteria job has no blueprint version to be checked against.",
            )
        prepared = service.prepare(
            principal,
            job.scheme_version_id,
            blueprint_version_id=job.blueprint_version_id,
            prompt_version=job.prompt_version,
        )
        return prepared, service

    def _dispatch(
        self,
        session: Session,
        job: ExtractionJob,
        prepared: Any,
        service: Any,
        pending: list[Any],
        *,
        prompt_version: int | None,
    ) -> None:
        tenant_id = job.tenant_id
        job_id = job.id
        plan = prepared.plan
        settings = self._settings
        worker_id = self.worker_id
        lease = settings.worker.lease_seconds
        factory = self._session_factory

        def execute(batch: Any) -> Any:
            with factory() as batch_session:
                repository = ExtractionBatchRepository(batch_session)
                row = repository.get(tenant_id, job_id, batch.number)
                if row is None:
                    raise RuntimeError(f"batch {batch.number} has no stored row")
                repository.mark_running(row, worker_id=worker_id, lease_seconds=lease)
                if job.extraction_type == BLUEPRINT:
                    call = service.execute_batch(
                        plan,
                        batch,
                        tenant_id=tenant_id,
                        prompt_version=prompt_version,
                        session=batch_session,
                    )
                else:
                    call = service.execute_batch(
                        plan,
                        batch,
                        blueprint=prepared.blueprint,
                        tenant_id=tenant_id,
                        prompt_version=prompt_version,
                        session=batch_session,
                    )
                # Persist the reply and the success in one commit, before the
                # thread returns: a crash after this point reuses this batch.
                repository.store_success(row, result=call.payload, provider=call.provider)
                return call

        try:
            run_batches(
                pending,
                execute=execute,
                concurrency=settings.extraction.max_parallel_batches,
                max_attempts=settings.extraction.batch_max_attempts,
                limiter=extraction_limiter(settings.extraction.max_parallel_extractions),
            )
        except Exception:
            log.exception("unexpected extraction dispatch failure")
        _ = session

    def _outcomes(self, plan: Any, rows: list[ExtractionBatch]) -> list[BatchOutcome]:
        by_number = {batch.number: batch for batch in plan.batches}
        outcomes: list[BatchOutcome] = []
        for row in rows:
            batch = by_number.get(row.batch_number)
            if batch is None:
                continue
            outcomes.append(
                BatchOutcome(
                    batch=batch,
                    state=SUCCEEDED if row.state == "SUCCEEDED" and row.result else "FAILED",
                    attempts=row.attempts,
                    started_at=row.started_at or utcnow(),
                    finished_at=row.finished_at or utcnow(),
                    duration_ms=row.duration_ms or 0,
                    payload=row.result if row.state == "SUCCEEDED" else None,
                    provider=stored_provider(row) if row.state == "SUCCEEDED" else None,
                    error_code=row.error_code,
                    error_message=row.error_message,
                )
            )
        outcomes.sort(key=lambda item: item.batch.number)
        return outcomes

    @staticmethod
    def _summary(result: Any) -> tuple[dict[str, Any], uuid.UUID | None]:
        if hasattr(result, "coverage"):
            coverage = result.coverage
            return (
                {
                    "kind": "CRITERIA",
                    "questions": len(coverage.lines),
                    "criteria": len(result.criteria),
                    "total_marks": coverage.total_criteria,
                    "declared_total": coverage.declared_total,
                    "complete": bool(coverage.complete),
                    "scheme_version_id": str(result.version.id),
                },
                None,
            )
        structure = result.blueprint.structure
        return (
            {
                "kind": "BLUEPRINT",
                "questions": len(structure.get("questions") or []),
                "total_marks": result.blueprint.total_marks,
                "blueprint_version_id": str(result.blueprint.id),
            },
            result.blueprint.id,
        )

    # -- failure recording ------------------------------------------------
    def _park_app_error(
        self,
        session: Session,
        job: ExtractionJob,
        jobs: ExtractionJobRepository,
        error: AppError,
    ) -> None:
        retryable = error.code in _RETRYABLE_CODES
        failure_class = "PROVIDER" if retryable else "VALIDATION"
        self._record_failure(
            job.tenant_id,
            job.id,
            code=error.code.value,
            message=error.message,
            retryable=retryable,
            failure_class=failure_class,
            details=error.details,
        )
        session.rollback()

    def _park_batch_failures(
        self,
        session: Session,
        job: ExtractionJob,
        jobs: ExtractionJobRepository,
        failed: list[ExtractionBatch],
    ) -> None:
        provider_only = all(
            (row.error_code or "") in {code.value for code in _RETRYABLE_CODES}
            for row in failed
        )
        named = "; ".join(
            f"batch {row.batch_number} (pages {row.first_page}-{row.last_page}): "
            f"{row.error_message or row.error_code or 'failed'}"
            for row in failed[:4]
        )
        self._record_failure(
            job.tenant_id,
            job.id,
            code=(
                ErrorCode.PROVIDER_UNAVAILABLE.value
                if provider_only
                else ErrorCode.EXTRACTION_INVALID.value
            ),
            message=(
                f"{len(failed)} extraction batch(es) did not complete, so nothing "
                f"was stored. {named}."
            ),
            retryable=provider_only,
            failure_class="PROVIDER" if provider_only else "VALIDATION",
            details={"failed_batches": [row.batch_number for row in failed]},
        )
        session.rollback()

    def _record_failure(
        self,
        tenant_id: uuid.UUID,
        job_id: uuid.UUID,
        *,
        code: str,
        message: str,
        retryable: bool,
        failure_class: str,
        details: Any | None = None,
    ) -> None:
        """Park or fail the job, never losing the batches already stored."""

        with self._session_factory() as session:
            jobs = ExtractionJobRepository(session)
            job = jobs.get(tenant_id, job_id, for_update=True)
            if job is None:
                return
            state = ExtractionJobState(job.state)
            if state in {
                ExtractionJobState.SUCCEEDED,
                ExtractionJobState.CANCELLED,
            }:
                return
            job.error_code = code
            job.error_message = message[:2000]
            job.failure_class = failure_class
            job.retryable = retryable
            job.lease_owner = None
            job.lease_expires_at = None
            target = (
                ExtractionJobState.RETRY_WAIT
                if retryable and job.attempts < job.max_attempts
                else ExtractionJobState.FAILED
            )
            if target is ExtractionJobState.RETRY_WAIT:
                # Bounded, visible backoff: the wait is stored, so a poll can say
                # when the job will be tried again and a person can retry now.
                job.retry_after = utcnow() + timedelta(
                    seconds=min(30 * (2 ** max(job.attempts - 1, 0)), 300)
                )
                job.finished_at = None
            if state is not target:
                jobs.transition(
                    job,
                    target,
                    detail={
                        "code": code,
                        "retryable": retryable,
                        "failure_class": failure_class,
                        "details": details if isinstance(details, dict) else {},
                    },
                    actor=f"worker:{self.worker_id}",
                )
            session.commit()
            log.warning(
                "extraction parked",
                extra={
                    "extra_fields": {
                        "job_id": str(job_id),
                        "state": target.value,
                        "code": code,
                        "retryable": retryable,
                    }
                },
            )

    def _cancel(
        self, session: Session, job: ExtractionJob, jobs: ExtractionJobRepository
    ) -> None:
        if ExtractionJobState(job.state) not in {
            ExtractionJobState.CANCELLED,
            ExtractionJobState.SUCCEEDED,
        }:
            job.lease_owner = None
            job.lease_expires_at = None
            jobs.transition(
                job,
                ExtractionJobState.CANCELLED,
                detail={"reason": "cancelled during execution"},
                actor=f"worker:{self.worker_id}",
            )
        session.commit()

    def _principal(self, session: Session, job: ExtractionJob) -> Principal:
        user = (
            session.scalar(select(User).where(User.id == job.created_by))
            if job.created_by is not None
            else None
        )
        if user is None:
            raise AppError(
                ErrorCode.FORBIDDEN,
                "The account that requested this extraction no longer exists, so "
                "it cannot be run under its permissions.",
            )
        return Principal(
            user_id=user.id,
            tenant_id=job.tenant_id,
            subject=user.subject,
            role=user.role,
        )

    # -- heartbeat -------------------------------------------------------
    def _start_heartbeat(self, job_id: uuid.UUID) -> threading.Thread:
        stop = threading.Event()
        interval = self._settings.worker.heartbeat_seconds
        lease = self._settings.worker.lease_seconds
        factory = self._session_factory
        worker_id = self.worker_id

        def beat() -> None:
            while not stop.wait(interval):
                try:
                    with factory() as session:
                        alive = ExtractionJobRepository(session).heartbeat(
                            job_id, worker_id, lease
                        )
                    if not alive:
                        return
                except Exception:
                    log.exception("extraction heartbeat failed")

        thread = threading.Thread(
            target=beat, name=f"extraction-heartbeat-{job_id}", daemon=True
        )
        thread.start()
        thread.stop_event = stop  # type: ignore[attr-defined]
        return thread

    def _stop_heartbeat(self, thread: threading.Thread) -> None:
        event = getattr(thread, "stop_event", None)
        if isinstance(event, threading.Event):
            event.set()
        thread.join(timeout=2.0)


__all__ = ["ExtractionJobRunner"]


def _service_for(job: ExtractionJob, session: Session, settings: Settings) -> Any:
    """Kept private: the runner builds services through ``_prepare``."""

    return ExtractionJobService(session, settings)
