"""Controlled reproduction of the reported 34-page extraction failure.

Builds the scheme the report describes — pages 1-24 with a text layer, pages
25-34 without one — and runs it through the real page planner, the real bounded
batch runner, and the real merge.  The provider is scripted: this demonstrates
the planning, parallelism and merge path, not the model's reading, and it is not
presented as a live Gemini test.  No database and no network are used.

Run from ``backend/``:

    .venv/Scripts/python.exe scripts/controlled_batch_extraction.py
"""

from __future__ import annotations

import io
import sys
import threading
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.correction.scheme_criteria import validate
from app.documents.batch_runner import (
    BatchExecution,
    extraction_limiter,
    run_batch_plan,
)
from app.documents.batches import (
    SourcePage,
    batch_prompt_preamble,
    plan_page_batches,
)
from app.documents.merging import merge_blueprints, merge_criteria
from app.prompts.registry import PromptAsset
from app.providers.base import LLMResponse, TokenUsage
from app.schemas.blueprint import BlueprintStructure
from app.services.provider_calls import ProviderCallResult
from PIL import Image

PAGES = 34
BUDGET = 18 * 1024 * 1024


def _page_png(index: int) -> bytes:
    image = Image.new("RGB", (120, 160), "white")
    for offset in range(0, 120, 8):
        image.putpixel((offset, index % 160), (0, 0, 0))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _provider_result(number: int) -> ProviderCallResult:
    prompt = PromptAsset(
        prompt_id="blueprint_extraction",
        version=2,
        path="blueprint_extraction/v2.md",
        model_role="primary",
        content_hash="controlled",
        content="controlled",
    )
    return ProviderCallResult(
        response=LLMResponse(
            text="{}",
            model="gemini-scripted",
            usage=TokenUsage(input_tokens=1000, output_tokens=100),
            provider_request_id=f"scripted-{number}",
        ),
        usage_id=uuid.uuid4(),
        prompt=prompt,
        prompt_version_id=uuid.uuid4(),
        cost_usd=None,
        provider_name="scripted",
        pool_id=f"scripted-pool-{number}",
    )


def main() -> int:
    pages = [
        SourcePage(
            page_index=index,
            text_excerpt=f"printed scheme text for page {index}" if index <= 24 else None,
            image=_page_png(index),
        )
        for index in range(1, PAGES + 1)
    ]
    plan = plan_page_batches(pages, image_budget_bytes=BUDGET)
    print(f"pages: {plan.total_pages}")
    print(f"batches: {[list(batch.page_indexes) for batch in plan.batches]}")
    print(f"image-only pages: {list(plan.image_only_pages)}")
    for batch in plan.batches:
        print(f"  batch {batch.number}: {batch_prompt_preamble(plan, batch).strip()}")

    tracker = {"active": 0, "max": 0}
    guard = threading.Lock()

    # The replies: questions 1-11 in the first batch, question 12 starting on
    # page 24 and continuing onto page 25 with its sub-parts.
    def blueprint_reply(batch) -> dict:
        if batch.number == 1:
            questions = [
                {"question_id": str(number), "max_marks": 2} for number in range(1, 12)
            ]
            questions.append({"question_id": "12", "max_marks": 5})
            return {"questions": questions, "total_marks": 27}
        return {
            "questions": [
                {
                    "question_id": "12",
                    "max_marks": 5,
                    "subquestions": [
                        {"question_id": "12a", "max_marks": 2},
                        {"question_id": "12b", "max_marks": 3},
                    ],
                }
            ],
            "total_marks": 5,
        }

    def criteria_reply(batch) -> dict:
        if batch.number == 1:
            questions = [
                {
                    "question_id": str(number),
                    "criteria": [
                        {
                            "code": "A1",
                            "marks": 2,
                            "ordinal": 0,
                            "description": f"printed {number}",
                            "source_page": number,
                        }
                    ],
                }
                for number in range(1, 12)
            ]
            # The parent 12 is marked through its parts, so the transcription
            # emits 12a, the leaf printed on page 24.
            questions.append(
                {
                    "question_id": "12a",
                    "criteria": [
                        {
                            "code": "M1",
                            "marks": 2,
                            "ordinal": 0,
                            "description": "method",
                            "source_page": 24,
                        }
                    ],
                }
            )
            return {"questions": questions, "total_marks": 23}
        return {
            "questions": [
                {
                    "question_id": "12b",
                    "criteria": [
                        {
                            "code": "A1",
                            "marks": 3,
                            "ordinal": 0,
                            "description": "answer",
                            "source_page": 25,
                        }
                    ],
                }
            ],
            "total_marks": 4,
        }

    def execute(batch) -> BatchExecution:
        with guard:
            tracker["active"] += 1
            tracker["max"] = max(tracker["max"], tracker["active"])
        try:
            time.sleep(0.3)
            payload = (
                blueprint_reply(batch)
                if mode["value"] == "blueprint"
                else criteria_reply(batch)
            )
            return BatchExecution(payload=payload, provider=_provider_result(batch.number))
        finally:
            with guard:
                tracker["active"] -= 1

    mode = {"value": "blueprint"}
    started = time.perf_counter()
    blueprint_outcomes = run_batch_plan(
        plan,
        execute=execute,
        concurrency=2,
        max_attempts=2,
        limiter=extraction_limiter(2),
        sleep=lambda _seconds: None,
    )
    blueprint_seconds = time.perf_counter() - started
    print(f"simultaneous blueprint requests: {tracker['max']}")
    for outcome in blueprint_outcomes:
        pool = outcome.provider.pool_id if outcome.provider else None
        print(
            f"  blueprint batch {outcome.batch.number}: {outcome.state} "
            f"{outcome.duration_ms} ms pool={pool}"
        )

    merged = merge_blueprints([(o.batch, o.payload) for o in blueprint_outcomes])
    assert merged.ok, merged.conflicts
    structure = BlueprintStructure.model_validate(merged.payload)
    print(f"merged questions: {len(structure.questions)}, total marks: {structure.total_marks}")
    print(f"question 12 sub-parts: {[s.question_id for s in structure.questions[-1].subquestions]}")

    tracker["max"] = 0
    mode["value"] = "criteria"
    started = time.perf_counter()
    criteria_outcomes = run_batch_plan(
        plan,
        execute=execute,
        concurrency=2,
        max_attempts=2,
        limiter=extraction_limiter(2),
        sleep=lambda _seconds: None,
    )
    criteria_seconds = time.perf_counter() - started
    print(f"simultaneous criteria requests: {tracker['max']}")
    criteria_merge = merge_criteria([(o.batch, o.payload) for o in criteria_outcomes])
    assert criteria_merge.ok, criteria_merge.conflicts
    report = validate(criteria_merge.payload, structure.model_dump())
    print(
        f"criteria: {report.total_criteria}/{report.total_expected} marks, "
        f"complete={report.complete}, problems={list(report.problems)}"
    )
    pages_read = {
        criterion.get("source_page")
        for question in criteria_merge.payload["questions"]
        for criterion in question["criteria"]
    }
    print(f"source pages on merged criteria: {sorted(p for p in pages_read if p)}")
    print(f"blueprint pass: {blueprint_seconds:.2f}s, criteria pass: {criteria_seconds:.2f}s")
    assert report.complete
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
