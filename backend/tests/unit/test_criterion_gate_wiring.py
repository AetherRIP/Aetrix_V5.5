"""The gate is called by the paths that decide, not only tested in isolation.

Two production entry points are driven here without a database:

* ``AetrixPipeline._criterion_gate`` — the aggregation-time check that reads the
  stored verdicts before a paper is presented;
* ``ResultsService.approve`` — the teacher act, which must refuse while any
  award lacks a criterion ``PASS``.

Both are exercised through their real methods with the minimum collaborators
faked, because the claim being tested is that the *production path* invokes the
check.  The database-backed integration tests for the same behaviour live in
``tests/integration`` and need a loopback PostgreSQL instance.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from app.core.config import get_settings
from app.core.errors import AppError, ErrorCode
from app.correction import criterion_adjudication as ca
from app.correction.aetrix.pipeline import AetrixPipeline
from app.correction.findings import SEVERITY_DEFINITE
from app.schemas.results import JobApprovalRequest
from app.services.results import ResultsService

STRUCTURE = {
    "paper_code": "GATE-01",
    "questions": [
        {
            "question_id": "1",
            "label": "Question 1",
            "max_marks": 5,
            "subquestions": [
                {"question_id": "1a", "max_marks": 2},
                {"question_id": "1b", "max_marks": 3},
            ],
        }
    ],
    "total_marks": 5,
    "notes": [],
}


class _Session:
    def __init__(self, blueprint=None) -> None:
        self.blueprint = blueprint
        self.commits = 0

    def commit(self) -> None:
        self.commits += 1

    def get(self, _model, _identifier):
        return self.blueprint

    def scalar(self, *_args, **_kwargs):
        # No stored approval exists yet in the approval-path tests.  Anything
        # still asking the database after this is a path this test did not
        # intend to reach, and it fails loudly rather than pretending success.
        return None


class _Verifications:
    def __init__(self, records) -> None:
        self._records = records

    def __call__(self, _job_id):
        return self._records


class _Results:
    def __init__(self, rows, records) -> None:
        self._rows = rows
        self.verifications = _Verifications(records)

    def list_for_job(self, _tenant_id, _job_id):
        return self._rows


def _settings(*, required: bool):
    settings = get_settings().model_copy(deep=True)
    settings.marking.criterion_adjudication_enabled = required
    return settings


def _row(question_id: str, awarded: int):
    return SimpleNamespace(
        question_id=question_id,
        awarded_marks=awarded,
        max_marks=max(awarded, 3),
        status="AWARDED" if awarded else "ZERO",
        processing_state="MARKED" if awarded else "CONFIRMED_ZERO",
        review_required=False,
        scheme_concerns=[],
        confidence=0.9,
    )


def _record(question_id: str, status: str, detail=None):
    return SimpleNamespace(
        question_id=question_id,
        kind=ca.KIND,
        status=status,
        detail=detail or {},
    )


def _gate(*, rows, records, required: bool):
    session = _Session()
    working = SimpleNamespace(
        settings=_settings(required=required),
        session=session,
        job=SimpleNamespace(id=uuid.uuid4()),
    )
    pipeline = AetrixPipeline()
    detail = pipeline._criterion_gate(working, rows, _Results(rows, records))
    return detail, rows, session


class TestAggregationGate:
    def test_a_missing_record_keeps_the_question_in_review(self) -> None:
        rows = [_row("1a", 2)]

        detail, rows, _ = _gate(rows=rows, records=[], required=True)

        assert rows[0].review_required is True
        assert rows[0].processing_state == "NEEDS_REVIEW"
        assert detail["blocked"] == ["1a"]
        assert detail["decisions"][0]["code"] == ca.CODE_MISSING

    def test_a_not_run_record_is_not_a_pass(self) -> None:
        rows = [_row("1a", 2)]

        detail, rows, _ = _gate(
            rows=rows,
            records=[_record("1a", ca.VERDICT_NOT_RUN)],
            required=True,
        )

        assert rows[0].review_required is True
        assert detail["decisions"][0]["code"] == ca.CODE_NOT_RUN

    def test_a_contradicted_criterion_is_a_definite_finding(self) -> None:
        rows = [_row("1a", 2)]

        _, rows, _ = _gate(
            rows=rows,
            records=[_record("1a", ca.VERDICT_FAIL)],
            required=True,
        )

        codes = [concern["code"] for concern in rows[0].scheme_concerns]
        assert ca.CODE_CONTRADICTED in codes
        assert rows[0].scheme_concerns[0]["severity"] == SEVERITY_DEFINITE

    def test_a_passed_criterion_leaves_the_row_alone(self) -> None:
        rows = [_row("1a", 2)]

        detail, rows, _ = _gate(
            rows=rows,
            records=[_record("1a", ca.VERDICT_PASS)],
            required=True,
        )

        assert rows[0].review_required is False
        assert detail["blocked"] == []

    def test_one_question_does_not_flag_its_neighbour(self) -> None:
        rows = [_row("1a", 2), _row("1b", 3)]

        _, rows, _ = _gate(
            rows=rows,
            records=[
                _record("1a", ca.VERDICT_PASS),
                _record("1b", ca.VERDICT_UNVERIFIABLE),
            ],
            required=True,
        )

        assert rows[0].review_required is False
        assert rows[1].review_required is True

    def test_a_zero_is_not_held_for_a_criterion_verdict(self) -> None:
        rows = [_row("1a", 0)]

        detail, rows, _ = _gate(rows=rows, records=[], required=True)

        assert rows[0].review_required is False
        assert detail["blocked"] == []

    def test_the_gate_does_nothing_when_the_stage_is_not_required(self) -> None:
        rows = [_row("1a", 2)]

        detail, rows, session = _gate(rows=rows, records=[], required=False)

        assert rows[0].review_required is False
        assert detail["enabled"] is False
        assert session.commits == 0


class _Storage:
    def __init__(self, data: bytes = b"page-bytes") -> None:
        self.data = data

    def read(self, _key):
        return self.data


class TestRequestBuilder:
    """The request carries the original page and the claim, not the transcript."""

    def _run(self, *, enabled: bool = True):
        from app.correction import sampling
        from app.correction.aetrix.pipeline import _MarkingRun

        settings = _settings(required=enabled)
        return _MarkingRun(
            session=None,
            job=SimpleNamespace(
                id=uuid.uuid4(), tenant_id=uuid.uuid4(), primary_model=None
            ),
            settings=settings,
            structure=SimpleNamespace(questions=[]),
            criteria_by_question={},
            readable=[],
            calls=None,
            storage=_Storage(),
            quality=[],
            engine_version="5.5.0",
            policy=sampling.policy_for("BALANCED", settings=settings),
        )

    def _page(self, index: int = 1):
        return SimpleNamespace(page_index=index, storage_key=f"page-{index}")

    def test_the_page_image_and_the_claim_are_sent(self) -> None:
        claim = ca.CriterionClaim(
            reference="A1#2",
            code="A1",
            marks=1,
            description="A1 for the correct expression",
            awarded_marks=1,
            expected_answer="2x^2 + 29x",
            justification=("2x^2 - 29x",),
        )

        parts, meta = self._run()._adjudication_inputs(
            ("26", 3, "working", "26"), claims=[claim], pages=[self._page()]
        )

        texts = [part.text for part in parts if part.text]
        images = [part for part in parts if part.image]
        assert images, "the original page must be in the request"
        assert any("2x^2 - 29x" in text for text in texts)
        assert any("Page 1" in text for text in texts)
        assert meta["pages"] == 1

    def test_no_reading_is_attached_when_the_claim_has_none(self) -> None:
        claim = ca.CriterionClaim(
            reference="A1#2",
            code="A1",
            marks=1,
            description="A1",
            awarded_marks=1,
            expected_answer="2x^2 + 29x",
        )

        parts, _ = self._run()._adjudication_inputs(
            ("26", 3, "working", "26"), claims=[claim], pages=[self._page()]
        )
        joined = "\n".join(part.text for part in parts if part.text)

        # No script text and no transcript field: the only expression in the
        # request is the scheme answer the criterion states, which the verifier
        # needs in order to judge the criterion, not to copy it onto the page.
        assert "2x^2 + 29x" in joined
        assert "the marking pass states this script text" not in joined
        assert "no quotation" in joined.lower()

    def test_an_unreadable_crop_is_omitted_without_dropping_the_page(self) -> None:
        claim = ca.CriterionClaim(
            reference="A1#2", code="A1", marks=1, description="A1", awarded_marks=1
        )
        region = (self._page(), {"x0": 0.1, "y0": 0.1, "x1": 0.4, "y1": 0.3})

        parts, meta = self._run()._adjudication_inputs(
            ("26", 3, "working", "26"),
            claims=[claim],
            pages=[self._page()],
            region=region,
        )

        # "page-bytes" is not an image, so no zoom is produced; the full page is
        # still there and the request is valid.
        assert meta["zoom"] is None
        assert [part for part in parts if part.image]


class TestApprovalPath:
    """``ResultsService.approve`` refuses, not merely ``approval_block``."""

    def _service(self, *, rows, records, required: bool):
        job = SimpleNamespace(
            id=uuid.uuid4(),
            tenant_id=uuid.uuid4(),
            assignment_id=uuid.uuid4(),
            submission_id=uuid.uuid4(),
            blueprint_version_id=uuid.uuid4(),
            state="COMPLETED",
            record_version=0,
            result_source=None,
            paper_hold=None,
            paper_hold_reason=None,
            criterion_adjudication_status="REQUIRED" if required else "NOT_REQUIRED",
        )
        blueprint = SimpleNamespace(
            id=job.blueprint_version_id,
            tenant_id=job.tenant_id,
            status="APPROVED",
            structure=STRUCTURE,
        )
        service = object.__new__(ResultsService)
        service.session = _Session(blueprint)
        service.results = _Results(rows, records)
        service._job = lambda principal, job_id: job  # type: ignore[method-assign]
        principal = SimpleNamespace(
            tenant_id=job.tenant_id, user_id=uuid.uuid4(), role="OWNER"
        )
        return service, principal, job

    def _approve(self, *, rows, records, required: bool) -> None:
        service, principal, job = self._service(
            rows=rows, records=records, required=required
        )
        service.approve(principal, job.id, JobApprovalRequest(note="fine"))

    def test_an_award_without_a_criterion_verdict_cannot_be_approved(self) -> None:
        with pytest.raises(AppError) as caught:
            self._approve(
                rows=[_row("1a", 2), _row("1b", 3)],
                records=[_record("1a", ca.VERDICT_PASS)],
                required=True,
            )

        assert caught.value.code is ErrorCode.CONFLICT
        assert caught.value.details["questions"] == ["1b"]

    def test_a_not_run_criterion_cannot_be_approved(self) -> None:
        with pytest.raises(AppError) as caught:
            self._approve(
                rows=[_row("1a", 2), _row("1b", 3)],
                records=[
                    _record("1a", ca.VERDICT_PASS),
                    _record("1b", ca.VERDICT_NOT_RUN),
                ],
                required=True,
            )

        assert caught.value.details["questions"] == ["1b"]

    def test_a_cleared_review_flag_does_not_unblock_approval(self) -> None:
        # Every row here has review_required=False: the reviewer has resolved the
        # flag, but the stored verdict still contradicts the award.  Approval
        # reads the record, so clearing the flag cannot approve a failed check.
        rows = [_row("1a", 2), _row("1b", 3)]
        assert not any(row.review_required for row in rows)

        with pytest.raises(AppError) as caught:
            self._approve(
                rows=rows,
                records=[
                    _record("1a", ca.VERDICT_PASS),
                    _record("1b", ca.VERDICT_FAIL),
                ],
                required=True,
            )

        assert caught.value.code is ErrorCode.CONFLICT
        assert caught.value.details["questions"] == ["1b"]

    def test_a_paper_without_the_requirement_is_not_blocked_by_this_gate(self) -> None:
        # Approval still fails, but for the *other* reason: the paper has no row
        # for question 1b.  What this asserts is that the criterion gate did not
        # fire, so a paper that predates the stage is not retroactively refused.
        with pytest.raises(AppError) as caught:
            self._approve(
                rows=[_row("1a", 2)],
                records=[],
                required=False,
            )

        assert caught.value.code is ErrorCode.RESULT_NOT_READY
        assert "criterion" not in str(caught.value.message).lower()
