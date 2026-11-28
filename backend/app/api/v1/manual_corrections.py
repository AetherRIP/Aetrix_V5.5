"""Manual-correction intake and history."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import APIRouter, Depends, File, Form, UploadFile, status
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ...core.config import Settings, get_settings
from ...core.errors import AppError, ErrorCode
from ...core.security import Principal, ensure_uploader
from ...db.models import CorrectionJob
from ...db.session import get_db_session, session_scope
from ...prompts.registry import PromptRegistry
from ...providers.base import LLMProvider
from ...schemas.api import JobRead
from ...services.manual_corrections import (
    ManualCorrectionInput,
    ManualCorrectionService,
    manual_correction_key,
)
from ...services.provider_calls import ProviderCallService
from ...storage.base import Storage
from ..deps import (
    get_principal,
    get_prompt_registry,
    get_provider,
    get_storage,
)

router = APIRouter(prefix="/manual-corrections", tags=["manual-corrections"])


class _IntakeGuard:
    """Serialise intakes for the same two files inside this process.

    The intake holds a request open for minutes and spends provider quota before
    it can answer.  A second click, or a retry after a proxy timeout, has to wait
    for the first intake instead of sending the same transcription again; the job
    the first one committed is what the second one then returns.

    The lock is acquired in the worker thread, never on the event loop: waiting
    here must not stop the API from answering everything else.
    """

    def __init__(self) -> None:
        self._mutex = threading.Lock()
        self._entries: dict[str, tuple[threading.Lock, int]] = {}

    @contextmanager
    def hold(self, key: str) -> Iterator[None]:
        with self._mutex:
            lock, waiters = self._entries.get(key, (threading.Lock(), 0))
            self._entries[key] = (lock, waiters + 1)
        lock.acquire()
        try:
            yield
        finally:
            lock.release()
            with self._mutex:
                held, waiters = self._entries[key]
                if waiters <= 1:
                    self._entries.pop(key, None)
                else:
                    self._entries[key] = (held, waiters - 1)


_INTAKE = _IntakeGuard()


def _create_intake(
    principal: Principal,
    payload: ManualCorrectionInput,
    settings: Settings,
    storage: Storage,
    registry: PromptRegistry,
    provider: LLMProvider,
) -> JobRead:
    """Run one intake on its own session, in the thread pool.

    The intake is synchronous work: SQLAlchemy sessions, PDF rendering and two
    provider transcription calls that can each run for minutes.  Running it on
    the event loop of this single-process server froze every other request for
    the duration, so the whole deployment looked dead while one scheme was being
    transcribed.  The session is opened here, in the thread that uses it, because
    a request-scoped session belongs to the event-loop thread that opened it and
    is not shared between threads.
    """

    key = manual_correction_key(principal, payload)
    with _INTAKE.hold(key), session_scope(settings) as session:
        service = ManualCorrectionService(
            session,
            settings,
            storage,
            registry,
            ProviderCallService(session, settings, provider, registry),
        )
        # The response is built while the session is open.  Returning the ORM
        # row would hand a detached instance to the event loop, and reading an
        # unloaded column there raises DetachedInstanceError instead of a job.
        return JobRead.model_validate(service.create(principal, payload))


@router.post("", response_model=JobRead, status_code=status.HTTP_201_CREATED)
async def create_manual_correction(
    student_file: UploadFile = File(...),
    scheme_file: UploadFile = File(...),
    question_paper: UploadFile | None = File(default=None),
    student_ref: str = Form(default=""),
    board: str = Form(default=""),
    subject: str = Form(default=""),
    qualification: str = Form(default=""),
    paper_code: str = Form(default=""),
    marking_mode: str = Form(default=""),
    principal: Principal = Depends(get_principal),
    settings: Settings = Depends(get_settings),
    storage: Storage = Depends(get_storage),
    registry: PromptRegistry = Depends(get_prompt_registry),
    provider: LLMProvider = Depends(get_provider),
) -> JobRead:
    ensure_uploader(principal)
    mode = (marking_mode or "").strip().upper() or None
    if mode is not None and mode not in {"PER_QUESTION", "WHOLE_PAPER", "PARALLEL"}:
        raise AppError(
            ErrorCode.VALIDATION_ERROR,
            "marking_mode must be PER_QUESTION, WHOLE_PAPER or PARALLEL.",
        )
    student_bytes = await student_file.read()
    scheme_bytes = await scheme_file.read()
    paper_bytes = await question_paper.read() if question_paper is not None else None
    payload = ManualCorrectionInput(
        student_ref=(student_ref or "").strip()[:120],
        board=(board or "").strip()[:80] or None,
        subject=(subject or "").strip()[:80] or None,
        qualification=(qualification or "").strip()[:80] or None,
        paper_code=(paper_code or "").strip()[:80] or None,
        marking_mode=mode,
        student_filename=student_file.filename or "student-work",
        student_mime=student_file.content_type or "",
        student_bytes=student_bytes,
        scheme_filename=scheme_file.filename or "mark-scheme",
        scheme_mime=scheme_file.content_type or "",
        scheme_bytes=scheme_bytes,
        question_paper_filename=(
            question_paper.filename or "question-paper" if question_paper is not None else None
        ),
        question_paper_mime=(
            question_paper.content_type or "" if question_paper is not None else None
        ),
        question_paper_bytes=paper_bytes,
    )
    return await run_in_threadpool(
        _create_intake,
        principal,
        payload,
        settings,
        storage,
        registry,
        provider,
    )


@router.get("", response_model=list[JobRead])
def list_manual_corrections(
    principal: Principal = Depends(get_principal),
    session: Session = Depends(get_db_session),
) -> list[JobRead]:
    jobs = session.scalars(
        select(CorrectionJob)
        .where(
            CorrectionJob.tenant_id == principal.tenant_id,
            CorrectionJob.idempotency_key.like("manual:%"),
        )
        .order_by(CorrectionJob.created_at.desc())
        .limit(50)
    )
    return [JobRead.model_validate(job) for job in jobs]
