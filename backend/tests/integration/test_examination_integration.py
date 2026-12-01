"""The examination stage inside the real correction run.

Three questions, one stub provider, one real database.  The test proves what the
stage is for and what it must never do:

* the independent solution is produced from the question and stored before the
  scheme's answer is audited;
* a mathematically wrong scheme answer withholds *that* question and no other;
* a stated accuracy rule that the awarded answer breaks withholds *that*
  question and no other;
* the stage costs no provider request;
* a reconciliation warning is persisted against the document pair, and
  re-observing it does not duplicate the row.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from app.core.ids import content_hash, utcnow
from app.correction import examination, reconciliation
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
    ReconciliationFindingRecord,
    Submission,
    VerificationResult,
)
from app.db.repositories import ResultRepository
from app.providers.base import LLMResponse, TokenUsage
from sqlalchemy import select
from sqlalchemy.orm import Session

from tests.integration.test_correction_pipeline import (
    _answer,
    _component,
    _job,
    _page,
    _run,
    _settings,
)

QUESTIONS = ("1", "2", "3")
TOTAL_MARKS = 6

#: The printed question, the scheme's answer and the accuracy rule, per question.
#: Question 2's scheme answer is wrong on purpose: ``x^2 - 5x + 6`` has roots 2
#: and 3, and the scheme prints 2 and 4.
SCHEME = {
    "1": {
        "question_text": "Solve 3x + 5 = 20",
        "expected_answer": "x = 5",
        "award_conditions": None,
    },
    "2": {
        "question_text": "Solve x^2 - 5x + 6 = 0",
        "expected_answer": "x = 2, x = 4",
        "award_conditions": None,
    },
    "3": {
        "question_text": "Solve 2x = 10",
        "expected_answer": "x = 5",
        "award_conditions": "Answer to 3 s.f.",
    },
}


def _structure() -> dict:
    return {
        "paper_code": "EXAM-3",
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


def _answers() -> dict[str, dict]:
    return {
        "1": _answer(
            "1",
            2,
            [_component("M1", True, "3x = 15"), _component("A1", True, "x = 5")],
            "x = 5",
        ),
        "2": _answer(
            "2",
            2,
            [
                _component("M1", True, "factorise"),
                _component("A1", True, "x = 2, x = 4"),
            ],
            "x = 2, x = 4",
        ),
        # The single accuracy point carries both of the question's marks, so
        # the component states two marks: the engine links an award to its
        # approved criterion only when the marks agree.
        "3": _answer(
            "3",
            2,
            [
                {
                    "code": "A1",
                    "marks": 2,
                    "awarded": True,
                    "reason": "the value is correct",
                    "evidence": "x = 5",
                    "page": 1,
                }
            ],
            "5",
        ),
    }


class ExaminationProvider:
    """One fixed reply per question; counts every request it answers."""

    name = "stub"

    def __init__(self, answers: dict[str, dict]) -> None:
        self.answers = answers
        self.calls = 0

    def generate(self, request, api_key):
        del api_key
        context = next((part.text for part in request.inputs if part.text), "")
        question_id = context.splitlines()[0].split(":", 1)[1].strip()
        payload = self.answers[question_id]
        self.calls += 1
        return LLMResponse(
            text=json.dumps(payload),
            model=request.model,
            usage=TokenUsage(input_tokens=100, output_tokens=100),
            finish_reason="STOP",
            provider_request_id=f"stub-{self.calls}",
            latency_ms=1,
        )


def _rows(db_session: Session, identity, job: CorrectionJob) -> dict[str, QuestionResult]:
    return {
        row.question_id: row
        for row in ResultRepository(db_session).list_for_job(identity.tenant_a.id, job.id)
    }


def _verdicts(db_session: Session, job: CorrectionJob) -> dict[tuple[str, str], VerificationResult]:
    return {
        (row.question_id, row.kind): row
        for row in db_session.scalars(
            select(VerificationResult).where(VerificationResult.job_id == job.id)
        )
    }


def test_the_pipeline_solves_audits_and_withholds_only_the_bad_questions(
    monkeypatch, session_factory, db_session, identity, provider_credential, tmp_path
) -> None:
    paper = _paper(db_session, identity)
    settings = _settings(tmp_path)
    _page(db_session, paper, identity, settings, mapped=True)
    job = _job(db_session, paper, identity, key="examination")
    provider = ExaminationProvider(_answers())

    outcome = _run(monkeypatch, session_factory, job.id, settings, provider)

    # The examination stage is deterministic: the three marking requests are the
    # only provider calls this run makes.
    assert provider.calls == 3, outcome.detail
    assert outcome.state.value == "REVIEW_REQUIRED"

    rows = _rows(db_session, identity, job)
    assert set(rows) == set(QUESTIONS)
    assert rows["1"].review_required is False
    assert rows["1"].scheme_concerns == []

    assert rows["2"].review_required is True
    concerns = {item["code"] for item in rows["2"].scheme_concerns}
    assert examination.CODE_SCHEME_DISCREPANCY in concerns

    assert rows["3"].review_required is True
    concerns = {item["code"] for item in rows["3"].scheme_concerns}
    assert examination.CODE_POLICY_VIOLATION in concerns

    verdicts = _verdicts(db_session, job)
    assert verdicts[("1", examination.KIND_SOLUTION)].status == "PASS"
    assert verdicts[("1", examination.KIND_AUDIT)].status == "AGREES"
    assert verdicts[("2", examination.KIND_AUDIT)].status == "DIFFERS"
    assert verdicts[("3", examination.KIND_POLICY)].status == "FAIL"
    # The solution is stored separately from the comparison it is audited by.
    solution_detail = verdicts[("2", examination.KIND_SOLUTION)].detail
    assert solution_detail["solution"]["solver"] == "aetrix.independent_math"
    assert solution_detail["spec"]["operation"] == "solve"
    assert solution_detail["solution"]["values"] == ["2", "3"]
    assert solution_detail["attempts"][0]["identity"] == solution_detail["identity"]

    # A re-execution can rebuild the cache from the rows this run persisted:
    # each operation keeps its own identity, so the seam can reuse exactly the
    # parts whose inputs are unchanged.
    from app.correction.aetrix.pipeline import AetrixPipeline

    cached = AetrixPipeline()._stored_examination(db_session, rows["2"])
    assert cached.solution_identity == solution_detail["identity"]
    assert cached.solution is not None
    assert cached.solution["values"] == ["2", "3"]
    assert cached.audit_identity == verdicts[("2", examination.KIND_AUDIT)].detail[
        "identity"
    ]
    assert cached.policy_identity == verdicts[("2", examination.KIND_POLICY)].detail[
        "identity"
    ]

    # A local scheme problem is persisted against the document pair, and it did
    # not hold the paper.
    findings = list(
        db_session.scalars(
            select(ReconciliationFindingRecord).where(
                ReconciliationFindingRecord.scheme_version_id
                == paper.scheme_version.id
            )
        )
    )
    assert [item.code for item in findings] == [
        reconciliation.CODE_MISSING_METHOD_MARK
    ]
    assert findings[0].subject == "3"
    assert findings[0].blocking is False
    assert findings[0].observed_count == 1
    assert findings[0].resolution_status == "OPEN"
    assert job.paper_hold is None


def test_a_reobserved_finding_is_updated_not_duplicated(
    monkeypatch, session_factory, db_session, identity, provider_credential, tmp_path
) -> None:
    paper = _paper(db_session, identity)
    settings = _settings(tmp_path)
    _page(db_session, paper, identity, settings, mapped=True)
    job = _job(db_session, paper, identity, key="examination-repeat")
    provider = ExaminationProvider(_answers())
    _run(monkeypatch, session_factory, job.id, settings, provider)

    from app.correction.aetrix.pipeline import AetrixPipeline

    stored = list(
        db_session.scalars(
            select(MarkingCriterion).where(
                MarkingCriterion.scheme_version_id == paper.scheme_version.id
            )
        )
    )
    report = examination.reconcile_scheme(
        leaves=[(question_id, 2, None, question_id) for question_id in QUESTIONS],
        criteria=stored,
    )
    pipeline = AetrixPipeline()
    first = pipeline._persist_reconciliation(db_session, job, report)
    db_session.commit()
    second = pipeline._persist_reconciliation(db_session, job, report)
    db_session.commit()

    assert first == {"created": 0, "updated": 1}
    assert second == {"created": 0, "updated": 1}
    findings = list(
        db_session.scalars(
            select(ReconciliationFindingRecord).where(
                ReconciliationFindingRecord.scheme_version_id
                == paper.scheme_version.id
            )
        )
    )
    assert len(findings) == 1
    assert findings[0].observed_count == 3


def _paper(db_session: Session, identity):
    """Build the fixture without pytest's fixture injection."""

    structure = _structure()
    exam = Exam(tenant_id=identity.tenant_a.id, title="Examination fixture")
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

    scheme = MarkScheme(
        tenant_id=identity.tenant_a.id, exam_id=exam.id, title="Fixture scheme"
    )
    db_session.add(scheme)
    db_session.flush()
    scheme_version = MarkSchemeVersion(
        tenant_id=identity.tenant_a.id,
        mark_scheme_id=scheme.id,
        version=1,
        status="APPROVED",
        source="FIXTURE",
        content_hash="c" * 64,
        approved_at=utcnow(),
        criteria_blueprint_version_id=blueprint.id,
        criteria_approved_at=utcnow(),
        criteria_approved_by=identity.user_a.id,
        criteria_approval_reason="fixture",
    )
    db_session.add(scheme_version)
    db_session.flush()

    criteria: list[MarkingCriterion] = []
    for question_id in QUESTIONS:
        cell = SCHEME[question_id]
        if question_id == "3":
            criteria.append(
                MarkingCriterion(
                    tenant_id=identity.tenant_a.id,
                    scheme_version_id=scheme_version.id,
                    blueprint_version_id=blueprint.id,
                    question_id=question_id,
                    code="A1",
                    ordinal=0,
                    marks=2,
                    description="A1 for the correct value",
                    dependencies=[],
                    alternatives=[],
                    source_ref={},
                    question_text=cell["question_text"],
                    expected_answer=cell["expected_answer"],
                    award_conditions=cell["award_conditions"],
                )
            )
            continue
        criteria.extend(
            [
                MarkingCriterion(
                    tenant_id=identity.tenant_a.id,
                    scheme_version_id=scheme_version.id,
                    blueprint_version_id=blueprint.id,
                    question_id=question_id,
                    code="M1",
                    ordinal=0,
                    marks=1,
                    description="M1 for a correct method",
                    dependencies=[],
                    alternatives=[],
                    source_ref={},
                ),
                MarkingCriterion(
                    tenant_id=identity.tenant_a.id,
                    scheme_version_id=scheme_version.id,
                    blueprint_version_id=blueprint.id,
                    question_id=question_id,
                    code="A1",
                    ordinal=1,
                    marks=1,
                    description="A1 for the correct value",
                    dependencies=[],
                    alternatives=[],
                    source_ref={},
                    question_text=cell["question_text"],
                    expected_answer=cell["expected_answer"],
                ),
            ]
        )
    db_session.add_all(criteria)
    db_session.flush()
    scheme_version.criteria_rules_hash = criteria_rules_hash(criteria, structure)
    db_session.flush()

    assignment = Assignment(
        tenant_id=identity.tenant_a.id,
        exam_id=exam.id,
        blueprint_version_id=blueprint.id,
        scheme_version_id=scheme_version.id,
        name="Examination assignment",
        completion_threshold=0.8,
        review_mode="BALANCED",
        created_by=identity.user_a.id,
    )
    db_session.add(assignment)
    db_session.flush()
    submission = Submission(
        tenant_id=identity.tenant_a.id,
        assignment_id=assignment.id,
        student_ref="student-examination",
        status="REGISTERED",
        content_hash="d" * 64,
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
