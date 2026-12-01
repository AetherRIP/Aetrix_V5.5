"""The manual-correction intake as a client actually meets it.

Two properties are tested through the real endpoint, the real database and the
real provider-routing layer:

* a provider refusal in the *second* stage does not destroy the first.  The
  scheme, the exam and the approved structure stay stored, and the next
  submission of the same files resumes at the criteria transcription instead of
  asking the model to read the scheme again;
* the intake does not hold the event loop.  While a slow provider call is open,
  an unrelated request is answered promptly.

The provider is scripted, so no quota is spent and nothing here depends on
Google being available.
"""

from __future__ import annotations

import json
import threading
import time

import httpx
import pytest
import uvicorn
from app.core.config import get_settings
from app.db.models import CorrectionJob, ExamBlueprintVersion
from app.providers.base import LLMResponse, TokenUsage
from app.providers.errors import ProviderServerError
from app.services import provider_calls
from sqlalchemy import select

from tests.support import make_pdf

BLUEPRINT = {
    "paper_code": "MANUAL-01",
    "questions": [{"question_id": "1", "max_marks": 2}],
    "total_marks": 2,
}

CRITERIA = {
    "questions": [
        {
            "question_id": "1",
            "criteria": [
                {"code": "M1", "marks": 1, "description": "M1 for the correct method"},
                {"code": "A1", "marks": 1, "description": "A1 for the correct answer"},
            ],
        }
    ],
    "total_marks": 2,
}


class ScriptedProvider:
    """Answers by prompt identity, so one stage can fail on its own."""

    name = "scripted"

    def __init__(self, *, fail_criteria: int = 0, delay_seconds: float = 0.0) -> None:
        self.fail_criteria = fail_criteria
        self.delay_seconds = delay_seconds
        self.prompts: list[str] = []
        self.started = threading.Event()

    def generate(self, request, api_key):
        stage = "blueprint" if "Blueprint extraction" in request.prompt else "criteria"
        self.prompts.append(stage)
        self.started.set()
        if self.delay_seconds:
            time.sleep(self.delay_seconds)
        if stage == "criteria" and self.fail_criteria > 0:
            self.fail_criteria -= 1
            raise ProviderServerError(
                "503 UNAVAILABLE: This model is currently experiencing high demand.",
                status_code=503,
                provider_message="This model is currently experiencing high demand.",
            )
        body = BLUEPRINT if stage == "blueprint" else CRITERIA
        return LLMResponse(
            text=json.dumps(body),
            model=request.model,
            usage=TokenUsage(input_tokens=10, output_tokens=5, cached_tokens=0),
            finish_reason="STOP",
            provider_request_id="scripted",
            latency_ms=1,
        )


@pytest.fixture(autouse=True)
def _closed_breaker():
    """Start and end with no open breaker.

    The breaker is deliberately process-wide, so a failure recorded by another
    test in the same run would otherwise follow this one into its resume.
    """

    breaker = provider_calls.shared_breaker(get_settings())
    breaker._states.clear()
    yield
    breaker._states.clear()


def _submit(
    client,
    headers,
    *,
    student: bytes | None = None,
    scheme: bytes | None = None,
    label: str = "Script A",
):
    return client.post(
        "/api/v1/manual-corrections",
        headers=headers,
        data={
            "student_ref": label,
            "board": "Edexcel",
            "subject": "Mathematics",
            "qualification": "GCSE",
            "paper_code": "1MA1/1H",
        },
        files={
            "student_file": (
                "script.pdf",
                # Identical bytes across submissions: the idempotency key is the
                # content, so a regenerated PDF would be a different request.
                student if student is not None else make_pdf(["Question 1: 3x + 2 = 11"]),
                "application/pdf",
            ),
            "scheme_file": (
                "scheme.pdf",
                scheme if scheme is not None else make_pdf(["Question 1 M1 A1"]),
                "application/pdf",
            ),
        },
    )


def test_a_provider_refusal_keeps_the_first_stage_and_the_next_submit_resumes(
    client, identity, auth_headers, provider_credential, db_session
) -> None:
    headers = auth_headers(identity.user_a)
    scheme = make_pdf(["Question 1 M1 A1"])
    student = make_pdf(["Question 1: 3x + 2 = 11"])
    files = {"student": student, "scheme": scheme}

    # A refusal that outlasts the whole route: every model and every retry the
    # policy permits is refused, so the intake really has to answer 503.  A
    # failure the fallback can absorb is a different test (and a success).
    client.app.state.provider = ScriptedProvider(fail_criteria=99)
    refused = _submit(client, headers, **files)

    assert refused.status_code == 503, refused.text
    error = refused.json()["error"]
    assert error["code"] == "PROVIDER_UNAVAILABLE"
    assert "continues from the stage that failed" in error["message"]
    assert error["details"]["resumable"] is True

    db_session.rollback()
    blueprints = db_session.scalars(select(ExamBlueprintVersion)).all()
    assert [row.status for row in blueprints] == ["APPROVED"]
    # Nothing was queued by the refused intake.
    assert db_session.scalars(select(CorrectionJob)).all() == []

    resumed_provider = ScriptedProvider()
    client.app.state.provider = resumed_provider
    resumed = _submit(client, headers, **files)

    assert resumed.status_code == 201, resumed.text
    # The scheme was not read again: the resumed intake asked only for the mark
    # points, against the structure the first attempt already stored.
    assert resumed_provider.prompts == ["criteria"]

    db_session.rollback()
    jobs = db_session.scalars(select(CorrectionJob)).all()
    assert len(jobs) == 1
    assert jobs[0].idempotency_key.startswith("manual:")

    # Asking again is the same request, not a second job or a second call.
    repeated = _submit(client, headers, **files)
    assert repeated.status_code == 201, repeated.text
    assert repeated.json()["id"] == resumed.json()["id"]
    assert resumed_provider.prompts == ["criteria"]

    db_session.rollback()
    assert len(db_session.scalars(select(CorrectionJob)).all()) == 1
    assert len(db_session.scalars(select(ExamBlueprintVersion)).all()) == 1


@pytest.fixture
def live_server(clean_tables, tmp_path):
    """The real application behind uvicorn on a loopback port."""

    from app.core.config import StorageSettings
    from app.main import create_app

    settings = get_settings().model_copy(
        update={"storage": StorageSettings(root=tmp_path / "documents")}
    )
    application = create_app(settings)
    config = uvicorn.Config(
        application, host="127.0.0.1", port=0, log_level="warning", access_log=False
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 20
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "the test server did not start"
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield application, f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=15)


def test_the_api_answers_while_an_intake_is_reading_a_scheme(
    live_server, identity, auth_headers, provider_credential
) -> None:
    application, base_url = live_server
    provider = ScriptedProvider(delay_seconds=2.0)
    application.state.provider = provider
    headers = auth_headers(identity.user_a)
    outcome: dict[str, httpx.Response] = {}

    with httpx.Client(base_url=base_url, timeout=60) as http:

        def submit() -> None:
            outcome["response"] = _submit(http, headers)

        thread = threading.Thread(target=submit)
        thread.start()
        # The intake is now inside the provider call, which blocks its worker.
        assert provider.started.wait(timeout=15)

        latencies: list[float] = []
        for _ in range(3):
            started = time.perf_counter()
            health = http.get("/health")
            latencies.append(time.perf_counter() - started)
            assert health.status_code == 200
            time.sleep(0.1)

        thread.join(timeout=60)
        assert not thread.is_alive()

    assert outcome["response"].status_code == 201, outcome["response"].text
    # An unrelated request is answered in well under the provider call's duration.
    assert max(latencies) < 1.0, latencies
