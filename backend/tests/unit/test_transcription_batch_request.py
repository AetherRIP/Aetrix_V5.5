"""What a shared reading request carries, and what happens when it comes up short.

Three properties are tested here against the real request builder and the real
reading path, with the provider replaced by a function:

* a shared request carries each question's blind header and the page set once,
  and carries no mark, scheme reference or expected answer;
* one request produces one reading per question it covered;
* a question the reply did not cover is bought its own request, so a shared
  request can never make one question's verification depend on another's.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

from app.core.config import MarkingSettings
from app.correction import transcription_batch as batch
from app.correction.aetrix.pipeline import AetrixPipeline, _MarkingRun
from app.correction.transcription import TranscriptionTarget
from app.providers.gemini import GeminiProvider

#: Every field a blind reader must never see, from the single-reading test.
FORBIDDEN = (
    "Maximum marks",
    "Scheme references",
    "Special instructions",
    "ZEBRA-CRITERION-TEXT",
    "ZEBRA-EXPECTED-ANSWER",
)

BATCH_REPLY = json.dumps(
    {
        "readings": [
            {
                "question_id": "7",
                "evidence_status": "WRITTEN",
                "transcript": "x = 4",
                "confidence": 0.9,
            },
            {
                "question_id": "8",
                "evidence_status": "ABSENT",
                "transcript": None,
                "confidence": 0.9,
            },
        ]
    }
)

#: The same reply with question 8 left out: what an over-long reply looks like.
PARTIAL_REPLY = json.dumps(
    {
        "readings": [
            {
                "question_id": "7",
                "evidence_status": "WRITTEN",
                "transcript": "x = 4",
                "confidence": 0.9,
            }
        ]
    }
)

SINGLE_REPLY = json.dumps(
    {
        "question_id": "8",
        "evidence_status": "WRITTEN",
        "transcript": "2x + 1",
        "confidence": 0.8,
    }
)


class _Storage:
    """A page store that counts reads, so a re-read is visible in the test."""

    def __init__(self) -> None:
        self.reads = 0

    def read(self, key: str) -> bytes:
        self.reads += 1
        return b"\x89PNG\r\n\x1a\n" + key.encode("ascii")


def _page(page_index: int = 2) -> SimpleNamespace:
    return SimpleNamespace(
        id=f"p{page_index}", page_index=page_index, storage_key=f"pages/{page_index}.png"
    )


def _target(question_id: str, rank: int = 1) -> TranscriptionTarget:
    return TranscriptionTarget(
        question_id=question_id,
        score=1.0 / rank,
        reasons=("EVIDENCE_REQUIRED",),
        signals=("EVIDENCE_REQUIRED",),
        max_marks=3,
        rank=rank,
    )


def _call(text: str) -> SimpleNamespace:
    return SimpleNamespace(
        response=SimpleNamespace(text=text, model="gemini-3.1-flash-lite"),
        usage_id=uuid.uuid4(),
        prompt=SimpleNamespace(version=1),
    )


def _run(calls: list[dict], *, batch_text: str = BATCH_REPLY) -> _MarkingRun:
    storage = _Storage()
    settings = SimpleNamespace(marking=MarkingSettings(transcription_enabled=True))
    run = _MarkingRun(
        session=None,  # type: ignore[arg-type]
        job=SimpleNamespace(),  # type: ignore[arg-type]
        settings=settings,  # type: ignore[arg-type]
        structure=None,  # type: ignore[arg-type]
        criteria_by_question={},
        readable=[],
        calls=None,  # type: ignore[arg-type]
        storage=storage,  # type: ignore[arg-type]
        quality=[],
        engine_version="test",
        policy=None,  # type: ignore[arg-type]
    )
    run.storage = storage  # type: ignore[assignment]
    run.leaf_by_question = {
        "7": ("7", 3, "working", "7"),
        "8": ("8", 2, "answer", "8"),
    }

    def call_model(leaf, **kwargs):  # type: ignore[no-untyped-def]
        calls.append(kwargs)
        text = batch_text if kwargs["prompt_id"].endswith("_batch") else SINGLE_REPLY
        return _call(text)

    run.call_model = call_model  # type: ignore[method-assign]
    return run


def test_a_shared_request_carries_every_question_and_one_page() -> None:
    run = _run([])

    inputs, images = run._transcription_batch_inputs(
        [("7", "working"), ("8", "answer")], pages=[_page()]
    )

    parts = [GeminiProvider._part(item) for item in inputs]
    texts = [part["text"] for part in parts if "text" in part]
    assert texts[0].startswith("These questions were answered on the supplied pages")
    assert "Question: 7\nAnswer type: working" in texts
    assert "Question: 8\nAnswer type: answer" in texts
    assert sum(1 for part in parts if "inlineData" in part) == 1
    assert images["pages"] == 1

    serialised = json.dumps(parts).lower()
    for value in FORBIDDEN:
        assert value.lower() not in serialised, f"{value} leaked into the shared request"


def test_one_request_reads_every_question_on_the_page_set() -> None:
    calls: list[dict] = []
    run = _run(calls)
    group = batch.ReadingBatch(
        page_ids=("p2",), page_indices=(2,), question_ids=("7", "8")
    )

    readings, reply = run.read_blind_batch(group, pages=[_page()])

    assert len(calls) == 1
    assert calls[0]["prompt_id"] == "aetrix_v5_5_transcription_batch"
    assert set(readings) == {"7", "8"}
    assert readings["7"].transcript == "x = 4"
    assert readings["8"].evidence_status == "ABSENT"
    # Every reading names the group it was bought with, so a reviewer can see it
    # was shared rather than decided on its own.
    assert readings["7"].batch == ("7", "8")
    assert reply.retry == ()


def test_a_question_left_out_of_the_batch_is_bought_its_own_request() -> None:
    """Failure isolation: one short reply costs one extra request, not the group."""

    calls: list[dict] = []
    run = _run(calls, batch_text=PARTIAL_REPLY)
    group = batch.ReadingBatch(
        page_ids=("p2",), page_indices=(2,), question_ids=("7", "8")
    )
    counts = {"batch_requests": 0, "batch_questions": 0, "batch_fallbacks": 0}
    incoming: dict = {}
    attempted: set[tuple[str, ...]] = set()
    log: list[dict] = []

    first = AetrixPipeline._read_blind(
        None,  # type: ignore[arg-type]
        run,
        target=_target("7"),
        leaf=("7", 3, "working", "7"),
        pages=[_page()],
        batch=group,
        incoming=incoming,
        attempted=attempted,
        batch_log=log,
        counts=counts,
    )
    assert first.transcript == "x = 4"
    assert counts["batch_requests"] == 1
    assert counts["batch_fallbacks"] == 1
    assert log and log[0]["retry"] == ["8"]

    # The group is not re-bought; question 8 is asked on its own.
    second = AetrixPipeline._read_blind(
        None,  # type: ignore[arg-type]
        run,
        target=_target("8", rank=2),
        leaf=("8", 2, "answer", "8"),
        pages=[_page()],
        batch=group,
        incoming=incoming,
        attempted=attempted,
        batch_log=log,
        counts=counts,
    )

    assert second.transcript == "2x + 1"
    assert [call["prompt_id"] for call in calls] == [
        "aetrix_v5_5_transcription_batch",
        "aetrix_v5_5_transcription",
    ]
    assert counts["batch_requests"] == 1


def test_a_single_question_group_takes_the_unshared_path() -> None:
    calls: list[dict] = []
    run = _run(calls)
    group = batch.ReadingBatch(
        page_ids=("p2",), page_indices=(2,), question_ids=("8",)
    )

    reading = AetrixPipeline._read_blind(
        None,  # type: ignore[arg-type]
        run,
        target=_target("8"),
        leaf=("8", 2, "answer", "8"),
        pages=[_page()],
        batch=group,
        incoming={},
        attempted=set(),
        batch_log=[],
        counts={"batch_requests": 0, "batch_questions": 0, "batch_fallbacks": 0},
    )

    assert reading.transcript == "2x + 1"
    assert reading.batch == ()
    assert [call["prompt_id"] for call in calls] == ["aetrix_v5_5_transcription"]


def test_a_page_shared_by_several_readings_is_read_from_storage_once() -> None:
    calls: list[dict] = []
    run = _run(calls)

    run._transcription_inputs(("7", 3, "working", "7"), pages=[_page()])
    run._transcription_inputs(("8", 2, "answer", "8"), pages=[_page()])

    assert run.storage.reads == 1  # type: ignore[attr-defined]
