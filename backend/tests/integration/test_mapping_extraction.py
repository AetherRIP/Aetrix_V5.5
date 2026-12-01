from __future__ import annotations

import json
import uuid

from app.core.config import get_settings
from app.db.models import ExamBlueprintVersion, ProviderUsage
from app.prompts.registry import PromptRegistry
from app.providers.base import TokenUsage
from sqlalchemy import func, select

from tests.support import FakeProvider, make_image_pdf, make_pdf, run_extraction_job


def _upload_pdf(client, headers, path: str, data: bytes, mime: str = "application/pdf"):
    return client.post(
        path,
        headers=headers,
        files={"file": ("upload.pdf", data, mime)},
    )


def test_page_mapping_uses_approved_blueprint_and_visible_fallback(
    client, paper, identity, auth_headers, provider_credential
) -> None:
    headers = auth_headers(identity.user_a)
    upload = _upload_pdf(
        client,
        headers,
        f"/api/v1/submissions/{paper.submission.id}/documents",
        make_pdf(["Question 1 Page 1 of 1"]),
    )
    assert upload.status_code == 201, upload.text
    document = upload.json()

    mapped = client.post(
        f"/api/v1/documents/{document['id']}/mapping",
        headers=headers,
        json={"blueprint_version_id": str(paper.blueprint.id)},
    )
    assert mapped.status_code == 200, mapped.text
    body = mapped.json()
    assert body["status"] == "MAPPED"
    assert any(item["question_id"] == "1" for item in body["mappings"])

    draft = client.put(
        f"/api/v1/exams/{paper.exam.id}/blueprint",
        headers=headers,
        json={
            "structure": {
                "questions": [{"question_id": "1", "max_marks": 5}],
                "total_marks": 5,
            }
        },
    )
    assert draft.status_code == 200, draft.text
    rejected = client.post(
        f"/api/v1/documents/{document['id']}/mapping",
        headers=headers,
        json={"blueprint_version_id": draft.json()["id"]},
    )
    assert rejected.status_code == 409
    assert rejected.json()["error"]["code"] == "MAPPING_REQUIRES_APPROVED_BLUEPRINT"

    image_upload = _upload_pdf(
        client,
        headers,
        f"/api/v1/submissions/{paper.submission.id}/documents",
        make_image_pdf(),
    )
    assert image_upload.status_code == 201, image_upload.text
    fake = FakeProvider(
        json.dumps({"question_ids": ["1"], "confidence": 0.8}),
        usage=TokenUsage(input_tokens=50, output_tokens=10, cached_tokens=0),
    )
    client.app.state.provider = fake
    model_mapped = client.post(
        f"/api/v1/documents/{image_upload.json()['id']}/mapping",
        headers=headers,
        json={"blueprint_version_id": str(paper.blueprint.id)},
    )
    assert model_mapped.status_code == 200, model_mapped.text
    assert model_mapped.json()["status"] == "MAPPED"
    assert model_mapped.json()["mappings"][0]["method"] == "MODEL"
    assert fake.requests


def _start_extraction(client, headers, exam_id, version_id: str, *, idempotency_key=None):
    """Start a blueprint extraction and require the durable contract."""

    body: dict[str, str] = {"scheme_version_id": version_id}
    if idempotency_key is not None:
        body["idempotency_key"] = idempotency_key
    response = client.post(
        f"/api/v1/exams/{exam_id}/blueprint/extractions", headers=headers, json=body
    )
    assert response.status_code == 202, response.text
    accepted = response.json()
    assert accepted["status"] == "ACCEPTED"
    return accepted


def _job(client, headers, job_id: str) -> dict:
    response = client.get(f"/api/v1/extraction-jobs/{job_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _run_worker(client, session_factory, text: str) -> FakeProvider:
    provider = FakeProvider(text)
    run_extraction_job(session_factory, client.app.state.settings, provider)
    return provider


def test_scheme_extraction_creates_only_a_draft_and_records_prompt_version(
    client, session_factory, paper, identity, auth_headers, provider_credential, db_session
) -> None:
    headers = auth_headers(identity.user_a)
    structure = {
        "paper_code": "EXTRACTED-01",
        "questions": [{"question_id": "1", "max_marks": 2}],
        "total_marks": 2,
    }
    upload = client.post(
        f"/api/v1/exams/{paper.exam.id}/schemes",
        headers=headers,
        data={"title": "Extracted scheme"},
        files={
            "file": (
                "scheme.pdf",
                make_pdf(["Question 1 Page 1 of 1"]),
                "application/pdf",
            )
        },
    )
    assert upload.status_code == 201, upload.text
    version_id = upload.json()["version"]["id"]
    approved_scheme = client.post(
        f"/api/v1/schemes/{version_id}/approve",
        headers=headers,
        json={"reason": "checked"},
    )
    assert approved_scheme.status_code == 200, approved_scheme.text

    accepted = _start_extraction(client, headers, paper.exam.id, version_id)
    assert accepted["created"] is True
    queued = accepted["job"]
    assert queued["state"] == "QUEUED"
    assert queued["extraction_type"] == "BLUEPRINT"
    assert queued["prompt_id"] == "blueprint_extraction"
    assert queued["batch_count"] == 0
    assert queued["result_blueprint_version_id"] is None

    # A double click returns the job already queued instead of paying twice.
    repeated = _start_extraction(client, headers, paper.exam.id, version_id)
    assert repeated["created"] is False
    assert repeated["job"]["id"] == queued["id"]

    _run_worker(client, session_factory, json.dumps(structure))

    job = _job(client, headers, queued["id"])
    assert job["state"] == "SUCCEEDED", job
    assert job["batch_count"] == 1
    assert job["completed_batches"] == 1
    assert job["result_summary"]["kind"] == "BLUEPRINT"
    assert job["result_summary"]["total_marks"] == 2
    assert job["result_blueprint_version_id"] is not None

    prompt = PromptRegistry(get_settings().provider.prompt_root).load(
        "blueprint_extraction"
    )
    assert job["prompt_version"] == prompt.version
    assert job["prompt_hash"] == prompt.content_hash
    batch = job["batches"][0]
    assert batch["state"] == "SUCCEEDED"
    assert batch["prompt_version"] == prompt.version
    assert batch["input_tokens"] == 100
    assert batch["usage_id"] is not None

    usage = db_session.scalar(
        select(ProviderUsage).where(ProviderUsage.id == batch["usage_id"])
    )
    assert usage is not None
    assert usage.prompt_version_id is not None
    assert usage.success is True
    assert usage.input_tokens == 100

    db_session.expire_all()
    blueprint = db_session.get(
        ExamBlueprintVersion, uuid.UUID(job["result_blueprint_version_id"])
    )
    assert blueprint is not None
    assert blueprint.status == "DRAFT"
    assert blueprint.source == "EXTRACTED"
    assert blueprint.structure["total_marks"] == 2

    approved = client.put(
        f"/api/v1/exams/{paper.exam.id}/blueprint",
        headers=headers,
        json={"structure": structure, "approve": True, "reason": "teacher checked extraction"},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "APPROVED"

    count_before = db_session.scalar(select(func.count()).select_from(ExamBlueprintVersion))
    invalid = _start_extraction(
        client, headers, paper.exam.id, version_id, idempotency_key="invalid-blueprint"
    )
    _run_worker(
        client, session_factory, json.dumps({"questions": [], "total_marks": 999})
    )
    failed = _job(client, headers, invalid["job"]["id"])
    assert failed["state"] == "FAILED"
    assert failed["error_code"] == "EXTRACTION_INVALID"
    assert failed["result_summary"] == {}
    assert failed["result_blueprint_version_id"] is None
    db_session.expire_all()
    count_after = db_session.scalar(select(func.count()).select_from(ExamBlueprintVersion))
    assert count_after == count_before


def test_scheme_extraction_accepts_prose_and_fenced_json(
    client, session_factory, paper, identity, auth_headers, provider_credential, db_session
) -> None:
    headers = auth_headers(identity.user_a)
    structure = {
        "paper_code": "PROSE-01",
        "questions": [{"question_id": "1", "max_marks": 3}],
        "total_marks": 3,
    }
    upload = client.post(
        f"/api/v1/exams/{paper.exam.id}/schemes",
        headers=headers,
        data={"title": "Fenced scheme"},
        files={
            "file": (
                "scheme.pdf",
                make_pdf(["Question 1 Page 1 of 1"]),
                "application/pdf",
            )
        },
    )
    assert upload.status_code == 201, upload.text
    version_id = upload.json()["version"]["id"]
    approved = client.post(
        f"/api/v1/schemes/{version_id}/approve",
        headers=headers,
        json={"reason": "checked"},
    )
    assert approved.status_code == 200, approved.text

    fenced = (
        "Here is the extracted blueprint:\n```json\n"
        + json.dumps(structure)
        + "\n```\nEnd of result."
    )
    accepted = _start_extraction(client, headers, paper.exam.id, version_id)
    _run_worker(client, session_factory, fenced)

    job = _job(client, headers, accepted["job"]["id"])
    assert job["state"] == "SUCCEEDED", job
    db_session.expire_all()
    blueprint = db_session.get(
        ExamBlueprintVersion, uuid.UUID(job["result_blueprint_version_id"])
    )
    assert blueprint is not None
    assert blueprint.status == "DRAFT"
    assert blueprint.structure["total_marks"] == 3
    assert blueprint.structure["questions"][0]["max_marks"] == 3

    # The same document and prompt would dedupe onto the finished job, so the
    # refusal is asked for under its own key.
    malformed = _start_extraction(
        client, headers, paper.exam.id, version_id, idempotency_key="malformed-prose"
    )
    _run_worker(client, session_factory, "Here is the JSON requested")

    failed = _job(client, headers, malformed["job"]["id"])
    assert failed["state"] == "FAILED"
    assert failed["error_code"] == "EXTRACTION_INVALID"
    assert failed["result_blueprint_version_id"] is None
