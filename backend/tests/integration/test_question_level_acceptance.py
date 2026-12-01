"""Question-level acceptance: a failing decision withholds only itself.

The production report behind this suite listed forty questions, labelled every
one of them ``Unmarked - review`` and printed ``0 / 0`` while the same rows
carried provisional awards.  The cause was in the pipeline: a paper-scoped
finding was stamped onto every stored row, so no row could be accepted.

These tests drive the real engine over a deterministic forty-question paper
with a stub provider (no network, no provider spend) and then assert that every
reader of the stored result agrees about which decisions were accepted, which
are genuinely unresolved and which could not be completed at all.

The paper: 34 questions at 2/2, 5 at 1/2 and 1 at 0/2 — 73 of 80 marks, the
shape of the production paper.  Every reply is written here, so the counts do
not depend on a model.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pymupdf
import pytest
from app.core.ids import content_hash, utcnow
from app.core.security import Principal
from app.correction import acceptance
from app.correction.scheme_criteria import criteria_rules_hash
from app.db.models import (
    Assignment,
    CorrectionJob,
    Exam,
    ExamBlueprintVersion,
    MarkingCriterion,
    MarkScheme,
    MarkSchemeVersion,
    QuestionResult,
    Submission,
)
from app.db.repositories import ResultRepository
from app.jobs.states import JobState
from app.providers.base import LLMResponse, TokenUsage
from app.reporting.student_report import render_result_pdf
from app.services.assignment_control import AssignmentControlService
from app.services.results import ResultsService
from app.services.student_report import BRAND_DOC_PREFIX, BRAND_EYEBROW, assemble_result
from sqlalchemy.orm import Session

from tests.integration.test_correction_pipeline import (
    _answer,
    _component,
    _job,
    _page,
    _run,
    _settings,
)

QUESTIONS = tuple(str(number) for number in range(1, 41))
#: 34 full answers, 5 partial answers and one deliberate zero.
FULL_MARKS = {str(number) for number in range(1, 35)}
PARTIAL_MARKS = {str(number) for number in range(35, 40)}
ZERO_MARKS = "40"
TOTAL_MARKS = 80
ACCEPTED_MARKS = 34 * 2 + 5 * 1


def _structure() -> dict:
    return {
        "paper_code": "ACCEPTANCE-40",
        "questions": [
            {
                "question_id": question_id,
                "label": f"Question {question_id}",
                "max_marks": 2,
                "answer_type": "working",
                "subquestions": [],
            }
            for question_id in QUESTIONS
        ],
        "total_marks": TOTAL_MARKS,
        "notes": [],
    }


@pytest.fixture
def paper_40(db_session: Session, identity):
    """A forty-question paper with two one-mark criteria per question."""

    return _make_paper(db_session, identity)


def _make_paper(db_session: Session, identity):
    structure = _structure()
    exam = Exam(tenant_id=identity.tenant_a.id, title="Acceptance fixture")
    db_session.add(exam)
    db_session.flush()

    blueprint = ExamBlueprintVersion(
        tenant_id=identity.tenant_a.id,
        exam_id=exam.id,
        version=1,
        status="APPROVED",
        structure=structure,
        total_marks=TOTAL_MARKS,
        content_hash=content_hash(structure),
        created_by=identity.user_a.id,
        approved_by=identity.user_a.id,
        approved_at=utcnow(),
        approval_reason="fixture",
    )
    db_session.add(blueprint)
    db_session.flush()

    scheme = MarkScheme(tenant_id=identity.tenant_a.id, exam_id=exam.id, title="Fixture scheme")
    db_session.add(scheme)
    db_session.flush()
    scheme_version = MarkSchemeVersion(
        tenant_id=identity.tenant_a.id,
        mark_scheme_id=scheme.id,
        version=1,
        status="APPROVED",
        source="FIXTURE",
        content_hash="a" * 64,
        approved_at=utcnow(),
        criteria_blueprint_version_id=blueprint.id,
        criteria_approved_at=utcnow(),
        criteria_approved_by=identity.user_a.id,
        criteria_approval_reason="fixture",
    )
    db_session.add(scheme_version)
    db_session.flush()

    criteria = [
        MarkingCriterion(
            tenant_id=identity.tenant_a.id,
            scheme_version_id=scheme_version.id,
            blueprint_version_id=blueprint.id,
            question_id=question_id,
            code=code,
            ordinal=ordinal,
            marks=1,
            description=description,
            dependencies=[],
            alternatives=[],
            source_ref={},
        )
        for question_id in QUESTIONS
        for code, ordinal, description in (
            ("M1", 0, "M1 for the correct method"),
            ("A1", 1, "A1 for the correct value"),
        )
    ]
    db_session.add_all(criteria)
    db_session.flush()
    scheme_version.criteria_rules_hash = criteria_rules_hash(criteria, structure)
    db_session.flush()

    assignment = Assignment(
        tenant_id=identity.tenant_a.id,
        exam_id=exam.id,
        blueprint_version_id=blueprint.id,
        scheme_version_id=scheme_version.id,
        name="Acceptance assignment",
        completion_threshold=0.8,
        review_mode="BALANCED",
        created_by=identity.user_a.id,
    )
    db_session.add(assignment)
    db_session.flush()
    submission = Submission(
        tenant_id=identity.tenant_a.id,
        assignment_id=assignment.id,
        student_ref="student-acceptance",
        status="REGISTERED",
        content_hash="b" * 64,
    )
    db_session.add(submission)
    db_session.commit()
    return SimpleNamespace(
        exam=exam,
        blueprint=blueprint,
        scheme=scheme,
        scheme_version=scheme_version,
        assignment=assignment,
        submission=submission,
    )


def _principal(identity) -> Principal:
    return Principal(
        user_id=identity.user_a.id,
        tenant_id=identity.tenant_a.id,
        subject=identity.user_a.subject,
        role=identity.user_a.role,
    )


def _answers(confidences: dict[str, float] | None = None) -> dict[str, dict]:
    """One reply per question, with the confidence the test chose for it."""

    confidences = confidences or {}
    answers: dict[str, dict] = {}
    for question_id in QUESTIONS:
        if question_id in FULL_MARKS:
            components = [
                _component("M1", True, "2x + 6 = 12"),
                _component("A1", True, "x = 3"),
            ]
            awarded, answer = 2, "x = 3"
        elif question_id in PARTIAL_MARKS:
            components = [
                _component("M1", True, "2x + 6 = 12"),
                _component("A1", False, None),
            ]
            awarded, answer = 1, "x = 5"
        else:
            # A correctly assessed zero: both printed points are present and
            # neither is earned.  It is a decision, not an absence.
            components = [
                _component("M1", False, None),
                _component("A1", False, None),
            ]
            awarded, answer = 0, None
        payload = _answer(question_id, awarded, components, answer)
        payload["confidence"] = confidences.get(question_id, 0.98)
        answers[question_id] = payload
    return answers


def _is_paper_request(request) -> bool:
    return any(
        (part.text or "").startswith("This request carries one complete student paper")
        for part in request.inputs
    )


def _requested_questions(request) -> list[str]:
    """The question ids one marking request asks about, in order."""

    return [
        line.split(": ", 1)[1].strip()
        for part in request.inputs
        for line in (part.text or "").splitlines()
        if line.startswith("Question: ")
    ]


class PaperProvider:
    """A provider that answers forty questions from a fixed script."""

    name = "stub"

    def __init__(
        self,
        answers: dict[str, dict],
        *,
        contradict: set[str] | None = None,
        criteria_swap: set[str] | None = None,
    ) -> None:
        self.answers = answers
        self.contradict = set(contradict or ())
        #: Questions where the second examiner reaches the same total on a
        #: different printed mark point.
        self.criteria_swap = set(criteria_swap or ())
        self.calls = 0
        self.checker_calls = 0
        #: The questions each marking request asked about, so a test can show
        #: that a re-execution did not re-mark the accepted decisions.
        self.marked_questions: list[list[str]] = []

    def generate(self, request, api_key):
        del api_key
        if _is_paper_request(request):
            self.calls += 1
            asked = _requested_questions(request)
            self.marked_questions.append(asked)
            text = json.dumps({"questions": [self.answers[question_id] for question_id in asked]})
            return LLMResponse(
                text=text,
                model=request.model,
                usage=TokenUsage(input_tokens=100, output_tokens=100),
                finish_reason="STOP",
                provider_request_id=f"stub-mark-{self.calls}",
                latency_ms=1,
            )
        context = next((part.text for part in request.inputs if part.text), "")
        question_id = context.splitlines()[0].split(":", 1)[1].strip()
        payload = dict(self.answers[question_id])
        self.checker_calls += 1
        if question_id in self.contradict:
            # A second examiner that awards one mark fewer, and records no
            # component for the difference.
            payload["awarded_marks"] = max(0, payload["awarded_marks"] - 1)
            payload["components"] = []
        if question_id in self.criteria_swap:
            # Same total as the first marking, earned on the other mark point.
            payload["awarded_marks"] = 1
            payload["components"] = [
                _component("M1", False, None),
                _component("A1", True, "x = 3"),
            ]
        return LLMResponse(
            text=json.dumps(payload),
            model=request.model,
            usage=TokenUsage(input_tokens=100, output_tokens=100),
            finish_reason="STOP",
            provider_request_id=f"stub-check-{self.checker_calls}",
            latency_ms=1,
        )


def _paper_settings(tmp_path, **marking_overrides):
    """Whole-paper marking, the product default, against the stub provider.

    One request carries the whole script, so a forty-question paper costs one
    request and stays inside the operation ceiling the engine enforces.
    """

    settings = _settings(tmp_path)
    marking = settings.marking.model_copy(
        update={"marking_mode": "WHOLE_PAPER", **marking_overrides}
    )
    return settings.model_copy(update={"marking": marking})


def _read(db_session: Session, identity, job: CorrectionJob):
    return ResultsService(db_session).job_results(_principal(identity), job.id)


def _rows(db_session: Session, identity, job: CorrectionJob) -> dict[str, QuestionResult]:
    return {
        row.question_id: row
        for row in ResultRepository(db_session).list_for_job(identity.tenant_a.id, job.id)
    }


def _queue(db_session: Session, identity, assignment_id):
    return AssignmentControlService(db_session).review_page(_principal(identity), assignment_id)


def _report(db_session: Session, identity, job: CorrectionJob):
    read = _read(db_session, identity, job)
    result = assemble_result(
        read,
        student_name="Acceptance Fixture",
        class_label="Fixture class",
        assignment_title="Acceptance assignment",
        scheme_criteria={},
        finished_at=None,
        blueprint_total_marks=TOTAL_MARKS,
    )
    pdf = render_result_pdf(
        result,
        detail="standard",
        generated_at=result.get("created_at"),
        eyebrow=BRAND_EYEBROW,
        doc_prefix=BRAND_DOC_PREFIX,
    ).getvalue()
    text = "\n".join(page.get_text() for page in pymupdf.open(stream=pdf, filetype="pdf"))
    return read, result, text.upper()


def test_forty_confident_decisions_are_each_accepted(
    monkeypatch, session_factory, db_session, identity, provider_credential, tmp_path
) -> None:
    paper = _make_paper(db_session, identity)
    _page(db_session, paper, identity, settings := _paper_settings(tmp_path))
    job = _job(db_session, paper, identity, key="acceptance-all")
    provider = PaperProvider(_answers())

    outcome = _run(monkeypatch, session_factory, job.id, settings, provider)

    assert outcome.state is JobState.FINALIZING, outcome.detail
    assert provider.calls == 1, "one whole-paper request marks all forty questions"
    assert provider.marked_questions == [list(QUESTIONS)]

    read, result, text = _report(db_session, identity, job)
    assert read.totals.accepted == 40
    assert read.totals.human_review == 0
    assert read.totals.technical_failure == 0
    # Accepted marks are the total: 73 of 80, with the zero accepted as a zero.
    assert (read.totals.awarded, read.totals.total) == (ACCEPTED_MARKS, TOTAL_MARKS)
    assert read.totals.complete is True
    assert {question.acceptance["classification"] for question in read.questions} == {
        acceptance.ACCEPTED
    }
    zero = next(question for question in read.questions if question.question_id == ZERO_MARKS)
    assert zero.awarded_marks == 0
    assert zero.acceptance["classification"] == acceptance.ACCEPTED, "an accepted zero is assessed"

    assert result["earned"] == ACCEPTED_MARKS
    assert result["available"] == TOTAL_MARKS
    assert f"{ACCEPTED_MARKS} / {TOTAL_MARKS}" in text
    assert "0 / 0" not in text


def test_one_low_confidence_decision_withholds_only_itself(
    monkeypatch, session_factory, db_session, identity, provider_credential, tmp_path
) -> None:
    paper = _make_paper(db_session, identity)
    _page(db_session, paper, identity, settings := _paper_settings(tmp_path))
    job = _job(db_session, paper, identity, key="acceptance-one-review")
    provider = PaperProvider(_answers({"7": 0.85}))

    outcome = _run(monkeypatch, session_factory, job.id, settings, provider)

    assert outcome.state is JobState.REVIEW_REQUIRED, outcome.detail
    assert outcome.detail["acceptance"]["accepted"] == 39
    assert outcome.detail["acceptance"]["human_review"] == 1

    read, result, text = _report(db_session, identity, job)
    assert read.totals.accepted == 39
    assert read.totals.human_review == 1
    assert read.totals.accepted == 39 and read.totals.undecided == 1
    assert (read.totals.awarded, read.totals.total) == (71, 78)
    assert read.totals.withheld_marks == 2
    assert read.totals.complete is False

    by_question = {question.question_id: question for question in read.questions}
    withheld = by_question["7"]
    assert withheld.acceptance["classification"] == acceptance.HUMAN_REVIEW
    assert withheld.acceptance["reasons"]
    assert withheld.awarded_marks == 2, "the provisional award is kept for the reviewer"
    assert by_question["8"].acceptance["classification"] == acceptance.ACCEPTED

    # The report prints the accepted subtotal, and the withheld mark only as a
    # provisional one.
    assert result["earned"] == 71
    assert result["available"] == 78
    assert "71 / 78" in text
    assert "0 / 0" not in text
    assert "NOT ACCEPTED" in text
    assert "WITHHELD" in text

    # Only the unresolved decision stays in the queue.
    page = _queue(db_session, identity, paper.assignment.id)
    assert [(item.question_id, item.classification) for item in page.items] == [
        ("7", acceptance.HUMAN_REVIEW)
    ]
    assert page.items[0].provisional_awarded_marks == 2
    assert page.items[0].reasons


def test_rerunning_the_job_leaves_the_accepted_decisions_and_buys_nothing(
    monkeypatch, session_factory, db_session, identity, provider_credential, tmp_path
) -> None:
    paper = _make_paper(db_session, identity)
    _page(db_session, paper, identity, settings := _paper_settings(tmp_path))
    job = _job(db_session, paper, identity, key="acceptance-retry")
    provider = PaperProvider(_answers({"7": 0.85}))

    _run(monkeypatch, session_factory, job.id, settings, provider)
    first = _rows(db_session, identity, job)
    first_ids = {question_id: row.id for question_id, row in first.items()}
    before = provider.calls

    outcome = _run(monkeypatch, session_factory, job.id, settings, provider)

    assert outcome.state is JobState.REVIEW_REQUIRED
    # Nothing is re-bought: the only open decision is a confidence review, which
    # a person decides, and an accepted question is never asked about again.
    assert provider.calls == before, "a resumed execution bought a new request"
    assert provider.marked_questions == [list(QUESTIONS)]
    second = _rows(db_session, identity, job)
    assert {question_id: row.id for question_id, row in second.items()} == first_ids, (
        "a retry must not duplicate or replace a stored decision"
    )
    assert {question_id: row.awarded_marks for question_id, row in second.items()} == {
        question_id: row.awarded_marks for question_id, row in first.items()
    }
    read = _read(db_session, identity, job)
    assert read.totals.accepted == 39
    assert read.totals.awarded == 71


def test_a_contradicted_independent_check_withholds_only_that_question(
    monkeypatch, session_factory, db_session, identity, provider_credential, tmp_path
) -> None:
    paper = _make_paper(db_session, identity)
    # One question is confident enough to accept (0.95 > 0.90) but less certain
    # than the second-opinion threshold, so exactly it is re-marked and the
    # second examiner disagrees with the first.
    settings = _paper_settings(
        tmp_path,
        double_check_enabled=True,
        double_check_max_questions=1,
        double_check_min_confidence=0.96,
    )
    _page(db_session, paper, identity, settings)
    job = _job(db_session, paper, identity, key="acceptance-checker")
    provider = PaperProvider(_answers({"3": 0.95}), contradict={"3"})

    outcome = _run(monkeypatch, session_factory, job.id, settings, provider)

    assert outcome.state is JobState.REVIEW_REQUIRED, outcome.detail
    assert outcome.detail["double_check"]["checked"] == 1
    assert outcome.detail["double_check"]["disagreements"] == 1

    read, result, _text = _report(db_session, identity, job)
    by_question = {question.question_id: question for question in read.questions}
    assert by_question["3"].acceptance["classification"] == acceptance.HUMAN_REVIEW
    assert any(
        concern["code"] == "DOUBLE_CHECK_DISAGREEMENT"
        for concern in by_question["3"].scheme_concerns
    )
    assert by_question["3"].awarded_marks == 2, "the first award is kept, not replaced"
    assert {
        by_question[question_id].acceptance["classification"]
        for question_id in QUESTIONS
        if question_id != "3"
    } == {acceptance.ACCEPTED}
    assert read.totals.accepted == 39
    assert read.totals.human_review == 1
    assert (read.totals.awarded, read.totals.total) == (71, 78)
    assert result["earned"] == 71 and result["available"] == 78

    page = _queue(db_session, identity, paper.assignment.id)
    assert [item.question_id for item in page.items] == ["3"]


def test_every_decision_in_review_reports_nothing_accepted(
    monkeypatch, session_factory, db_session, identity, provider_credential, tmp_path
) -> None:
    paper = _make_paper(db_session, identity)
    _page(db_session, paper, identity, settings := _paper_settings(tmp_path))
    job = _job(db_session, paper, identity, key="acceptance-all-review")
    provider = PaperProvider(_answers({question_id: 0.85 for question_id in QUESTIONS}))

    outcome = _run(monkeypatch, session_factory, job.id, settings, provider)

    assert outcome.state is JobState.REVIEW_REQUIRED
    read, result, text = _report(db_session, identity, job)
    assert read.totals.accepted == 0
    assert read.totals.human_review == 40
    assert (read.totals.awarded, read.totals.total) == (0, 0)
    assert read.totals.withheld_marks == TOTAL_MARKS
    assert read.totals.complete is False
    assert result["earned"] == 0 and result["available"] == 0
    assert "WITHHELD" in text
    assert "80" in text

    page = _queue(db_session, identity, paper.assignment.id)
    assert page.total == 40


def test_a_technical_failure_is_not_a_zero_and_not_a_review_decision(
    monkeypatch, session_factory, db_session, identity, provider_credential, tmp_path
) -> None:
    paper = _make_paper(db_session, identity)
    _page(db_session, paper, identity, settings := _paper_settings(tmp_path))
    job = _job(db_session, paper, identity, key="acceptance-technical")
    provider = PaperProvider(_answers())

    _run(monkeypatch, session_factory, job.id, settings, provider)
    # The engine's own failure path for an unusable reply: no decision was
    # reached, so the row is flagged with the technical code and no confidence.
    failed = _rows(db_session, identity, job)["9"]
    failed.status = "REVIEW_REQUIRED"
    failed.processing_state = "NEEDS_REVIEW"
    failed.review_required = True
    failed.confidence = None
    failed.scheme_concerns = [
        {"code": "MODEL_RESPONSE_INVALID", "message": "The reply could not be read."}
    ]
    db_session.commit()

    read, _result, _text = _report(db_session, identity, job)
    assert read.totals.accepted == 39
    assert read.totals.technical_failure == 1
    assert read.totals.human_review == 0
    assert read.totals.technical_marks == 2
    assert (read.totals.awarded, read.totals.total) == (71, 78)
    by_question = {question.question_id: question for question in read.questions}
    assert by_question["9"].acceptance["classification"] == acceptance.TECHNICAL_FAILURE

    page = _queue(db_session, identity, paper.assignment.id)
    assert [(item.question_id, item.classification) for item in page.items] == [
        ("9", acceptance.TECHNICAL_FAILURE)
    ]


def test_a_paper_hold_withholds_release_but_not_the_rows(
    monkeypatch, session_factory, db_session, identity, provider_credential, tmp_path
) -> None:
    paper = _make_paper(db_session, identity)
    _page(db_session, paper, identity, settings := _paper_settings(tmp_path))
    job = _job(db_session, paper, identity, key="acceptance-hold")
    provider = PaperProvider(_answers())

    _run(monkeypatch, session_factory, job.id, settings, provider)
    # A paper-level hold: the document's own pages could not be established, so
    # nothing read from it is releasable even though each decision is sound.
    job.paper_hold = "PAGE_COVERAGE"
    job.paper_hold_reason = "The document's pages could not be established."
    db_session.commit()

    read, result, text = _report(db_session, identity, job)
    assert read.totals.paper_hold == "PAGE_COVERAGE"
    assert read.totals.accepted == 40, "a hold withholds release, not the decisions themselves"
    assert read.paper_hold_reason
    assert result["verification_json"]["paper_hold"] == "PAGE_COVERAGE"
    assert "WHOLE PAPER HELD" in text

    from app.core.errors import AppError
    from app.schemas.results import JobApprovalRequest

    with pytest.raises(AppError) as refused:
        ResultsService(db_session).approve(
            _principal(identity), job.id, JobApprovalRequest(note="fixture")
        )
    assert "held as a whole paper" in str(refused.value).lower()


def test_the_same_total_on_different_mark_points_is_still_a_disagreement(
    monkeypatch, session_factory, db_session, identity, provider_credential, tmp_path
) -> None:
    """Agreement is about the mark points, not only the number.

    The second examiner reaches the same total as the first on a different
    printed criterion.  A total-only comparison would call that agreement; the
    engine must not, because the mark was paid for a reason the other examiner
    rejects.
    """

    paper = _make_paper(db_session, identity)
    settings = _paper_settings(
        tmp_path,
        double_check_enabled=True,
        double_check_max_questions=1,
        double_check_min_confidence=0.96,
    )
    _page(db_session, paper, identity, settings)
    job = _job(db_session, paper, identity, key="acceptance-criteria")
    # Question 35 is a one-mark partial decision; the second examiner awards that
    # one mark on A1 instead of M1.
    provider = PaperProvider(
        _answers({"35": 0.95}), criteria_swap={"35"}
    )

    outcome = _run(monkeypatch, session_factory, job.id, settings, provider)

    assert outcome.state is JobState.REVIEW_REQUIRED, outcome.detail
    assert outcome.detail["double_check"]["checked"] == 1
    assert outcome.detail["double_check"]["disagreements"] == 1

    read = _read(db_session, identity, job)
    assert read.double_check_status == "COMPLETED"
    assert read.totals.accepted == 39
    assert read.totals.human_review == 1
    row = next(item for item in read.questions if item.question_id == "35")
    assert row.acceptance is not None
    assert row.acceptance["classification"] == acceptance.HUMAN_REVIEW
    assert any("different mark points" in reason for reason in row.acceptance["reasons"])
