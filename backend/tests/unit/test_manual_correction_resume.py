"""Resuming an interrupted manual-correction intake.

The intake commits each stage before the next one starts, so a provider refusal
in a later stage leaves the earlier work stored.  These tests pin the two things
that make a second submission a resume rather than a fresh run: the lookup that
recognises the earlier attempt, and the message that tells the caller it can be
resumed.  The guard that stops two simultaneous submissions of the same files is
tested here too, because it is the only thing standing between a double click
and two paid scheme transcriptions.
"""

from __future__ import annotations

import threading
import time
import uuid
from types import SimpleNamespace

from app.api.v1.manual_corrections import _IntakeGuard
from app.core.errors import AppError, ErrorCode
from app.core.security import Principal
from app.services.manual_corrections import (
    ManualCorrectionInput,
    ManualCorrectionService,
    manual_correction_key,
)


def _input() -> ManualCorrectionInput:
    return ManualCorrectionInput(
        student_ref="Script A",
        board="Edexcel",
        subject="Mathematics",
        qualification="A Level",
        paper_code="9MA0/01",
        marking_mode="PER_QUESTION",
        student_filename="script.pdf",
        student_mime="application/pdf",
        student_bytes=b"student",
        scheme_filename="scheme.pdf",
        scheme_mime="application/pdf",
        scheme_bytes=b"scheme",
    )


def _principal() -> Principal:
    return Principal(
        user_id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        subject="subject",
        role="REVIEWER",
    )


class _Scalars:
    def __init__(self, items) -> None:
        self._items = items

    def all(self):
        return list(self._items)


class _FakeSession:
    """Exactly the reads ``_prior_attempt`` performs, in the order it performs them."""

    def __init__(self, *, versions=(), exam=None, scalar_values=()) -> None:
        self._versions = list(versions)
        self._exam = exam
        self._scalars = list(scalar_values)
        self.scalar_calls = 0

    def scalars(self, _statement):
        return _Scalars(self._versions)

    def scalar(self, _statement):
        self.scalar_calls += 1
        return self._scalars.pop(0)

    def get(self, _model, _key):
        return self._exam


def _service(session, *, schemes=None, blueprint=None) -> ManualCorrectionService:
    service = ManualCorrectionService.__new__(ManualCorrectionService)
    service.session = session
    by_id = schemes or {}
    service.schemes = SimpleNamespace(get_scheme=lambda tenant, sid: by_id.get(sid))
    service.blueprints = SimpleNamespace(
        latest_approved=lambda tenant, exam_id: blueprint
    )
    return service


def test_prior_attempt_recognises_its_own_earlier_work() -> None:
    tenant = uuid.uuid4()
    exam = SimpleNamespace(
        id=uuid.uuid4(), tenant_id=tenant, title="Manual correction · Script A · Mathematics"
    )
    version = SimpleNamespace(id=uuid.uuid4(), mark_scheme_id=uuid.uuid4())
    scheme = SimpleNamespace(id=version.mark_scheme_id, exam_id=exam.id)
    blueprint = SimpleNamespace(id=uuid.uuid4())
    assignment = SimpleNamespace(id=uuid.uuid4())
    submission = SimpleNamespace(id=uuid.uuid4())
    # The blueprint comes from the repository stub; only the assignment and the
    # submission are read through the session, in that order.
    session = _FakeSession(
        versions=[version],
        exam=exam,
        scalar_values=[assignment, submission],
    )
    principal = Principal(
        user_id=uuid.uuid4(), tenant_id=tenant, subject="subject", role="REVIEWER"
    )

    prior = _service(session, schemes={scheme.id: scheme}, blueprint=blueprint)._prior_attempt(
        principal, _input(), "Script A"
    )

    assert prior is not None
    assert prior.exam is exam
    assert prior.scheme_version is version
    assert prior.blueprint is blueprint
    assert prior.assignment is assignment
    assert prior.submission is submission


def test_prior_attempt_ignores_an_exam_this_service_did_not_create() -> None:
    tenant = uuid.uuid4()
    exam = SimpleNamespace(id=uuid.uuid4(), tenant_id=tenant, title="Year 10 mock")
    version = SimpleNamespace(id=uuid.uuid4(), mark_scheme_id=uuid.uuid4())
    scheme = SimpleNamespace(id=version.mark_scheme_id, exam_id=exam.id)
    session = _FakeSession(versions=[version], exam=exam)
    principal = Principal(
        user_id=uuid.uuid4(), tenant_id=tenant, subject="subject", role="REVIEWER"
    )

    prior = _service(session, schemes={scheme.id: scheme})._prior_attempt(
        principal, _input(), "Script A"
    )

    assert prior is None
    # It stopped before reading any stage: no blueprint, assignment or submission.
    assert session.scalar_calls == 0


def test_prior_attempt_does_not_fold_a_different_script_into_one_exam() -> None:
    tenant = uuid.uuid4()
    exam = SimpleNamespace(
        id=uuid.uuid4(), tenant_id=tenant, title="Manual correction · Script B · Mathematics"
    )
    version = SimpleNamespace(id=uuid.uuid4(), mark_scheme_id=uuid.uuid4())
    scheme = SimpleNamespace(id=version.mark_scheme_id, exam_id=exam.id)
    session = _FakeSession(versions=[version], exam=exam)
    principal = Principal(
        user_id=uuid.uuid4(), tenant_id=tenant, subject="subject", role="REVIEWER"
    )

    prior = _service(session, schemes={scheme.id: scheme})._prior_attempt(
        principal, _input(), "Script A"
    )

    assert prior is None
    assert session.scalar_calls == 0


def test_prior_attempt_rejects_an_exam_from_another_workspace() -> None:
    version = SimpleNamespace(id=uuid.uuid4(), mark_scheme_id=uuid.uuid4())
    scheme = SimpleNamespace(id=version.mark_scheme_id, exam_id=uuid.uuid4())
    exam = SimpleNamespace(
        id=scheme.exam_id,
        tenant_id=uuid.uuid4(),
        title="Manual correction · Script A · Mathematics",
    )
    session = _FakeSession(versions=[version], exam=exam)
    principal = Principal(
        user_id=uuid.uuid4(), tenant_id=uuid.uuid4(), subject="subject", role="REVIEWER"
    )

    prior = _service(session, schemes={scheme.id: scheme})._prior_attempt(
        principal, _input(), "Script A"
    )

    assert prior is None


def test_prior_attempt_finds_nothing_without_a_stored_scheme() -> None:
    session = _FakeSession(versions=[])

    prior = _service(session)._prior_attempt(_principal(), _input(), "Script A")

    assert prior is None


def test_provider_refusal_says_the_stored_stages_can_be_resumed() -> None:
    original = AppError(
        ErrorCode.PROVIDER_UNAVAILABLE,
        "The provider call could not be completed.",
        details={"model": "gemini-3.6-flash"},
    )

    hinted = ManualCorrectionService._resume_hint(original)

    assert hinted is not original
    assert hinted.code is ErrorCode.PROVIDER_UNAVAILABLE
    assert hinted.message.startswith(original.message)
    assert "continues from the stage that failed" in hinted.message
    assert hinted.details["resumable"] is True
    assert hinted.details["model"] == "gemini-3.6-flash"


def test_other_refusals_are_returned_unchanged() -> None:
    original = AppError(
        ErrorCode.EXTRACTION_INVALID,
        "The transcribed criteria do not cover this paper exactly.",
    )

    assert ManualCorrectionService._resume_hint(original) is original


def test_simultaneous_submissions_of_the_same_files_are_serialised() -> None:
    guard = _IntakeGuard()
    state = {"active": 0, "peak": 0}

    def work() -> None:
        with guard.hold("manual:same-files"):
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            time.sleep(0.02)
            state["active"] -= 1

    threads = [threading.Thread(target=work) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert state["peak"] == 1
    # The registry does not keep an entry for work that has finished.
    assert guard._entries == {}


def test_the_guard_key_is_the_intake_idempotency_key() -> None:
    principal = _principal()
    key = manual_correction_key(principal, _input())

    assert key.startswith("manual:")
    assert key == manual_correction_key(principal, _input())
    # A different workspace uploading identical bytes is a different request.
    assert key != manual_correction_key(_principal(), _input())
