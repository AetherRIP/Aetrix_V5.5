"""The pipeline reads the real question paper, and its findings persist.

The question paper here is a stored document with the text layer ingestion would
have produced.  The test proves the pipeline finds it, extracts its questions,
compares them with the scheme, and stores the consequence against the question
it concerns — not against the paper.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from app.core.config import get_settings
from app.core.security import Principal
from app.correction import (
    paper_extraction,
    paper_reconciliation,
    reconciliation,
    scheme_extraction,
)
from app.correction.aetrix.pipeline import AetrixPipeline
from app.db.models import (
    Document,
    DocumentPage,
    ReconciliationFindingRecord,
    VerificationResult,
)
from app.jobs.service import JobService
from app.schemas.api import CorrectionCreate
from sqlalchemy import select


def _principal(user) -> Principal:
    return Principal(
        user_id=user.id, tenant_id=user.tenant_id, subject=user.subject, role=user.role
    )


def _question_paper(db_session, paper, identity, *, text_by_page: dict[int, str]):
    document = Document(
        tenant_id=identity.tenant_a.id,
        exam_id=paper.exam.id,
        kind="QUESTION_PAPER",
        storage_key="question-paper.pdf",
        original_filename="question-paper.pdf",
        sha256="d" * 64,
        mime_type="application/pdf",
        size_bytes=1024,
        page_count=len(text_by_page),
        status="PROCESSED",
    )
    db_session.add(document)
    db_session.flush()
    for page_index, text in text_by_page.items():
        db_session.add(
            DocumentPage(
                tenant_id=identity.tenant_a.id,
                document_id=document.id,
                page_index=page_index,
                storage_key=f"question-paper-{page_index}.png",
                checksum="e" * 64,
                text_excerpt=text,
            )
        )
    db_session.commit()
    return document


def _job(db_session, paper, identity):
    return JobService(db_session, get_settings()).create(
        _principal(identity.user_a),
        CorrectionCreate(
            assignment_id=paper.assignment.id,
            submission_id=paper.submission.id,
            idempotency_key=f"source-reconciliation-{uuid.uuid4().hex[:12]}",
        ),
    ).job


def _criteria():
    return [
        SimpleNamespace(
            question_id="1",
            code="M1",
            marks=1,
            description="M1 for a correct method",
            expected_answer=None,
            source_quote=None,
        ),
        SimpleNamespace(
            question_id="1",
            code="A1",
            marks=1,
            description="A1 for the correct answer",
            expected_answer="x = 5",
            source_quote="x = 5",
        ),
        SimpleNamespace(
            question_id="2",
            code="M1",
            marks=2,
            description="M1 for a correct method",
            expected_answer=None,
            source_quote=None,
        ),
        SimpleNamespace(
            question_id="2",
            code="A1",
            marks=1,
            description="A1 for both values",
            expected_answer="x = 2, y = 3",
            source_quote="x = 2, y = 3",
        ),
    ]


def test_the_pipeline_reads_the_question_paper_document(
    db_session, identity, paper
) -> None:
    document = _question_paper(
        db_session,
        paper,
        identity,
        text_by_page={
            1: "1. Solve 3x + 5 = 20.  (2 marks)\n2. Solve 2x + y = 7 and x - y = 2.  (3 marks)"
        },
    )
    job = _job(db_session, paper, identity)

    extraction, grounding, scheme = AetrixPipeline()._source_documents(
        db_session, job, _criteria()
    )
    assert scheme is not None

    assert extraction is not None
    assert extraction.document_id == str(document.id)
    assert extraction.content_hash == "d" * 64
    assert [question.number for question in extraction.questions] == ["1", "2"]
    assert extraction.questions[0].marks == 2
    assert grounding is not None
    # No scheme document was attached, so grounding is explicitly unavailable.
    assert grounding.available is False


def test_without_a_question_paper_the_structural_comparison_is_used(
    db_session, identity, paper
) -> None:
    job = _job(db_session, paper, identity)

    extraction, grounding, scheme = AetrixPipeline()._source_documents(
        db_session, job, _criteria()
    )

    assert extraction is None
    assert grounding is None
    # With no question paper there is no source pair to compare, so the scheme
    # parser is not run over a document that was never attached.
    assert scheme is None


def test_a_missing_question_is_persisted_against_the_question(
    db_session, identity, paper
) -> None:
    _question_paper(
        db_session,
        paper,
        identity,
        text_by_page={
            1: "2. Solve 2x + y = 7 and x - y = 2.  (3 marks)",
            2: "Candidate instructions continued overleaf.",
        },
    )
    job = _job(db_session, paper, identity)
    pipeline = AetrixPipeline()
    criteria = _criteria()
    extraction, grounding, scheme = pipeline._source_documents(db_session, job, criteria)
    assert extraction is not None and grounding is not None and scheme is not None

    report = paper_reconciliation.reconcile_with_sources(
        leaves=[("1", 2, None, "1"), ("2", 3, None, "2")],
        criteria=criteria,
        extraction=extraction,
        grounding=grounding,
    )
    persisted = pipeline._persist_reconciliation(db_session, job, report)
    db_session.commit()

    rows = list(
        db_session.scalars(
            select(ReconciliationFindingRecord).where(
                ReconciliationFindingRecord.scheme_version_id
                == job.scheme_version_id
            )
        )
    )
    absent = [
        row for row in rows if row.code == reconciliation.CODE_PAPER_QUESTION_ABSENT
    ]
    assert len(absent) == 1
    assert absent[0].subject == "1"
    assert absent[0].question_id == "1"
    assert absent[0].scope == reconciliation.SCOPE_QUESTION
    assert absent[0].blocking is True
    assert absent[0].detail["outcome"] == paper_reconciliation.OUTCOME_CONFIRMED_DISCREPANCY
    assert absent[0].pages == [1, 2]
    assert job.paper_hold is None
    # Question 2 is accepted by the comparison: one question's gap did not
    # become a finding against every question.
    assert all(row.subject != "2" for row in rows)
    assert persisted["created"] >= 1


def test_a_scanned_paper_produces_an_unverifiable_finding_not_a_hold(
    db_session, identity, paper
) -> None:
    _question_paper(db_session, paper, identity, text_by_page={1: "   "})
    job = _job(db_session, paper, identity)
    pipeline = AetrixPipeline()
    criteria = _criteria()
    extraction, grounding, scheme = pipeline._source_documents(db_session, job, criteria)
    assert extraction is not None and grounding is not None and scheme is not None
    assert extraction.status == paper_extraction.STATUS_NO_TEXT_LAYER
    # A scanned scheme is no more readable than a scanned paper: the parser says
    # so rather than reporting that the scheme has no mark points.
    assert scheme.status == scheme_extraction.STATUS_NO_TEXT_LAYER
    assert scheme.trusted is False

    report = paper_reconciliation.reconcile_with_sources(
        leaves=[("1", 2, None, "1"), ("2", 3, None, "2")],
        criteria=criteria,
        extraction=extraction,
        grounding=grounding,
    )
    pipeline._persist_reconciliation(db_session, job, report)
    db_session.commit()

    rows = list(
        db_session.scalars(
            select(ReconciliationFindingRecord).where(
                ReconciliationFindingRecord.scheme_version_id
                == job.scheme_version_id
            )
        )
    )
    unavailable = [
        row
        for row in rows
        if row.code == reconciliation.CODE_PAPER_TEXT_LAYER_UNAVAILABLE
    ]
    assert len(unavailable) == 1
    assert unavailable[0].severity == reconciliation.SEVERITY_INFO
    assert unavailable[0].detail["outcome"] == paper_reconciliation.OUTCOME_UNVERIFIABLE
    assert unavailable[0].blocking is False
    assert job.paper_hold is None
    # Nothing was marked against the paper's text, so no verdict was written.
    assert db_session.scalar(
        select(VerificationResult).where(VerificationResult.job_id == job.id)
    ) is None
