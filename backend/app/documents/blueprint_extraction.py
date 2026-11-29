"""Extract a draft blueprint from an uploaded mark scheme.

The result always goes through ``BlueprintService.create_extracted_draft``:
status ``DRAFT``, a content hash, provenance and an audit event.  There is no
code path from extraction to ``APPROVED``; a teacher must use the existing
save-then-approve gate.

A scheme longer than one request's page limit is planned into batches of at most
:data:`app.documents.batches.BATCH_MAX_PAGES` original pages.  Every batch is a
normal provider call through the same prompt, schema and credential lease, so
each request is charged to its own key pool exactly as a single-page scheme was.
The batches are merged deterministically here, without a further request, and
the merged structure still has to satisfy the canonical blueprint schema.  A
failed batch leaves nothing extracted: a partial reading is never stored as a
draft that looks complete.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from sqlalchemy.orm import Session

from ..core.config import Settings
from ..core.errors import AppError, ErrorCode
from ..core.security import Principal, ensure_exam_manager
from ..db.models import ExamBlueprintVersion
from ..db.repositories import MarkSchemeRepository
from ..db.session import get_session_factory
from ..prompts.registry import PromptRegistry
from ..providers.base import LLMInput
from ..providers.json import parse_json_text
from ..schemas.blueprint import BlueprintStructure
from ..services.exams import BlueprintService
from ..services.provider_calls import ProviderCallResult, ProviderCallService
from ..storage.base import Storage
from .batch_runner import (
    BatchExecution,
    BatchOutcome,
    extraction_acquire_lock,
    extraction_limiter,
    run_batch_plan,
)
from .batches import (
    BATCH_MAX_PAGES,
    PagePlan,
    PagePlanError,
    PlannedBatch,
    SourcePage,
    batch_prompt_preamble,
    plan_page_batches,
)
from .merging import merge_blueprints
from .service import DocumentService


@dataclass(frozen=True, slots=True)
class ExtractionResult:
    blueprint: ExamBlueprintVersion
    provider: ProviderCallResult
    #: One record per batch, in page order.  Empty only for a caller that never
    #: ran a request (no such production path).
    batches: tuple[BatchOutcome, ...] = ()
    plan: PagePlan | None = None


@dataclass(frozen=True, slots=True)
class PreparedBlueprint:
    """Everything a reading needs, resolved before the first paid request.

    It is a separate object because the durable job splits the reading in two:
    the worker validates and plans once (``prepare``), then stores every batch
    reply as it lands, and only then merges (``finalize``).  Keeping the two
    halves apart is what lets a resumed job reuse what it already paid for.
    """

    principal: Principal
    exam_id: uuid.UUID
    document: Any
    plan: PagePlan
    prompt_version: int | None


def blueprint_response_schema() -> dict[str, Any]:
    """A small OpenAPI-subset schema accepted by Gemini's responseSchema field."""
    subquestion = {
        "type": "object",
        "properties": {
            "question_id": {"type": "string"},
            "label": {"type": "string"},
            "max_marks": {"type": "integer"},
            "answer_type": {"type": "string"},
            "excluded": {"type": "boolean"},
            "exclusion_reason": {"type": "string"},
            "special_instructions": {"type": "array", "items": {"type": "string"}},
            "criteria_refs": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["question_id", "max_marks"],
    }
    question = {
        "type": "object",
        "properties": {
            "question_id": {"type": "string"},
            "label": {"type": "string"},
            "max_marks": {"type": "integer"},
            "answer_type": {"type": "string"},
            "excluded": {"type": "boolean"},
            "exclusion_reason": {"type": "string"},
            "subquestions": {"type": "array", "items": subquestion},
            "special_instructions": {"type": "array", "items": {"type": "string"}},
            "criteria_refs": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["question_id", "max_marks"],
    }
    return {
        "type": "object",
        "properties": {
            "paper_code": {"type": "string"},
            "questions": {"type": "array", "items": question},
            "total_marks": {"type": "integer"},
            "notes": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["questions", "total_marks"],
    }


def _repair_total(payload: dict[str, Any]) -> dict[str, Any]:
    """Derive ``total_marks`` from the extracted questions.

    The total is arithmetic over the questions, and a model's own sum drifts on
    long scanned schemes (61 vs 63, then 83 vs 91 on the same paper).  Trusting
    that number would reject usable extractions; deriving it keeps the strict
    schema check intact and records what the model declared, so a reviewer can
    see the correction on the draft.

    A batched extraction computes the total from the *merged* questions before
    this runs, so the number here is already the merge's, not a batch's partial
    sum.
    """
    questions = payload.get("questions")
    if not isinstance(questions, list):
        return payload
    total = 0
    for question in questions:
        if not isinstance(question, dict) or question.get("excluded") is True:
            continue
        marks = question.get("max_marks")
        if not isinstance(marks, int) or isinstance(marks, bool):
            return payload
        total += marks
    declared = payload.get("total_marks")
    if declared == total:
        return payload
    notes = payload.get("notes")
    notes = list(notes) if isinstance(notes, list) else []
    notes.append(
        f"The model declared total_marks={declared}, but its extracted questions "
        f"sum to {total}; the total was derived from the questions."
    )
    return {**payload, "total_marks": total, "notes": notes}


class BlueprintExtractionService:
    def __init__(
        self,
        session: Session,
        settings: Settings,
        storage: Storage,
        registry: PromptRegistry,
        provider_calls: ProviderCallService,
        *,
        session_factory: Any | None = None,
    ) -> None:
        self.session = session
        self.settings = settings
        self.storage = storage
        self.registry = registry
        self.provider_calls = provider_calls
        # Every batch runs in its own worker thread with its own session: a
        # SQLAlchemy session is not shareable between threads.  The factory is
        # injectable so a test can supply a session bound to its own engine.
        self.session_factory = session_factory or get_session_factory(settings)
        self.schemes = MarkSchemeRepository(session)
        self.documents = DocumentService(session, settings, storage)

    def prepare(
        self,
        principal: Principal,
        exam_id: uuid.UUID,
        scheme_version_id: uuid.UUID,
        *,
        prompt_version: int | None = None,
    ) -> PreparedBlueprint:
        """Validate the request and plan its requests, spending nothing."""

        ensure_exam_manager(principal)
        version = self.schemes.get_version(principal.tenant_id, scheme_version_id)
        if version is None:
            raise AppError(ErrorCode.NOT_FOUND, "Mark-scheme version not found.")
        scheme = self.schemes.get_scheme(principal.tenant_id, version.mark_scheme_id)
        if scheme is None or scheme.exam_id != exam_id:
            raise AppError(ErrorCode.NOT_FOUND, "Mark-scheme version not found for this exam.")
        if version.status == "SUPERSEDED":
            raise AppError(ErrorCode.CONFLICT, "A superseded mark scheme cannot be extracted.")
        if scheme.document_id is None:
            raise AppError(
                ErrorCode.CONFLICT,
                "This mark-scheme version has no uploaded document to extract from.",
            )
        document = self.documents.get(principal.tenant_id, scheme.document_id)
        if document.kind != "MARK_SCHEME" or document.status != "PROCESSED":
            raise AppError(
                ErrorCode.CONFLICT,
                "The mark-scheme document is not processed and available for extraction.",
            )
        images = self.documents.page_images(principal.tenant_id, document.id)
        plan = self._plan(images)
        return PreparedBlueprint(
            principal=principal,
            exam_id=exam_id,
            document=document,
            plan=plan,
            prompt_version=prompt_version,
        )

    def extract(
        self,
        principal: Principal,
        exam_id: uuid.UUID,
        scheme_version_id: uuid.UUID,
        *,
        prompt_version: int | None = None,
    ) -> ExtractionResult:
        """Read every batch in this call and store the draft it describes."""

        prepared = self.prepare(
            principal, exam_id, scheme_version_id, prompt_version=prompt_version
        )
        outcomes = self._read(
            prepared.plan,
            tenant_id=principal.tenant_id,
            prompt_version=prompt_version,
        )
        return self.finalize(prepared, outcomes)

    def finalize(
        self, prepared: PreparedBlueprint, outcomes: Sequence[BatchOutcome]
    ) -> ExtractionResult:
        """Merge the batches that came back and store the draft, or refuse."""

        principal = prepared.principal
        exam_id = prepared.exam_id
        document = prepared.document
        plan = prepared.plan
        failed = [outcome for outcome in outcomes if not outcome.succeeded]
        if failed:
            raise self._batch_refusal(plan, outcomes, failed)
        merge = merge_blueprints(
            [(outcome.batch, outcome.payload) for outcome in outcomes if outcome.payload]
        )
        if not merge.ok:
            raise AppError(
                ErrorCode.EXTRACTION_INVALID,
                "The extraction batches do not agree on one structure, so nothing "
                "was stored. " + "; ".join(merge.conflicts[:4]) + ".",
                details={
                    "plan": plan.describe(),
                    "merge": merge.describe(),
                    "batches": [outcome.describe() for outcome in outcomes],
                },
            )
        payload = _repair_total(merge.payload)
        provider = outcomes[0].provider
        try:
            structure = BlueprintStructure.model_validate(payload)
        except ValidationError as error:
            problems = [
                {"location": list(item.get("loc", ())), "message": str(item.get("msg", ""))}
                for item in error.errors()
            ]
            raise AppError(
                ErrorCode.EXTRACTION_INVALID,
                "The merged blueprint did not satisfy the canonical structure.",
                details={
                    "usage_ids": [str(outcome.provider.usage_id) for outcome in outcomes],
                    "problems": problems,
                    "plan": plan.describe(),
                    "merge": merge.describe(),
                },
            ) from error

        blueprint = BlueprintService(self.session).create_extracted_draft(
            principal,
            exam_id,
            structure,
            source_document_id=document.id,
            extraction_metadata={
                "provider": provider.response.model,
                "prompt_id": provider.prompt.prompt_id,
                "prompt_version": provider.prompt.version,
                "prompt_hash": provider.prompt.content_hash,
                "prompt_versions": sorted(
                    {
                        outcome.provider.prompt.version
                        for outcome in outcomes
                        if outcome.provider is not None
                    }
                ),
                "usage_id": str(provider.usage_id),
                "usage_ids": [str(outcome.provider.usage_id) for outcome in outcomes],
                "cost_usd": str(provider.cost_usd)
                if provider.cost_usd is not None
                else None,
                "plan": plan.describe(),
                "merge": merge.describe(),
                "batches": [outcome.describe() for outcome in outcomes],
            },
        )
        return ExtractionResult(
            blueprint=blueprint,
            provider=provider,
            batches=tuple(outcomes),
            plan=plan,
        )

    # -- page planning and batch execution -------------------------------
    def _plan(self, images: Sequence[tuple[Any, bytes]]) -> PagePlan:
        """The document's own pages, split into requests, before any is sent."""

        try:
            return plan_page_batches(
                [
                    SourcePage(
                        page_index=int(page.page_index),
                        text_excerpt=page.text_excerpt,
                        image=image,
                    )
                    for page, image in images
                ],
                image_budget_bytes=self.settings.extraction.image_budget_bytes,
            )
        except PagePlanError as error:
            raise AppError(
                ErrorCode.DOCUMENT_REJECTED,
                "This scheme cannot be split into complete extraction batches, so "
                f"nothing was extracted: {error}",
                details={"max_pages_per_batch": BATCH_MAX_PAGES},
            ) from error

    def _batch_inputs(self, plan: PagePlan, batch: PlannedBatch) -> list[LLMInput]:
        """One request's inputs: its pages, as the fitted images it will send."""

        inputs: list[LLMInput] = [
            LLMInput.text_part(batch_prompt_preamble(plan, batch))
        ]
        for offset, page in enumerate(batch.pages):
            inputs.append(LLMInput.text_part(f"\n--- page {page.page_index} ---\n"))
            inputs.append(
                LLMInput.image_part(batch.fitted.images[offset], batch.fitted.mime)
            )
        return inputs

    def _read(
        self,
        plan: PagePlan,
        *,
        tenant_id: uuid.UUID,
        prompt_version: int | None,
    ) -> list[BatchOutcome]:
        """Send every batch, at most the configured number at a time.

        Each thread leases its own credential through the unchanged provider-call
        path, so one key's budget, health and cooldown stay its own.  The lock
        passed to each service serialises the read-and-reserve step, which is the
        window in which two threads could otherwise spend the same remaining
        allowance.
        """

        settings = self.settings

        def execute(batch: PlannedBatch) -> BatchExecution:
            return self.execute_batch(
                plan,
                batch,
                tenant_id=tenant_id,
                prompt_version=prompt_version,
            )

        return run_batch_plan(
            plan,
            execute=execute,
            concurrency=settings.extraction.max_parallel_batches,
            max_attempts=settings.extraction.batch_max_attempts,
            limiter=extraction_limiter(settings.extraction.max_parallel_extractions),
        )

    def execute_batch(
        self,
        plan: PagePlan,
        batch: PlannedBatch,
        *,
        tenant_id: uuid.UUID,
        prompt_version: int | None,
        session: Session | None = None,
    ) -> BatchExecution:
        """One request for one batch, on a session the caller may own.

        The durable runner passes a session so the reply can be committed as the
        batch's stored result before the call returns; the synchronous path lets
        this method open its own, exactly as before.
        """

        inputs = self._batch_inputs(plan, batch)
        settings = self.settings
        if session is not None:
            calls = ProviderCallService(
                session,
                settings,
                self.provider_calls.provider,
                self.registry,
                acquire_lock=extraction_acquire_lock(),
            )
            result = self._call(calls, tenant_id, inputs, prompt_version)
            return BatchExecution(payload=_payload(result), provider=result)
        with self.session_factory() as owned:
            calls = ProviderCallService(
                owned,
                settings,
                self.provider_calls.provider,
                self.registry,
                acquire_lock=extraction_acquire_lock(),
            )
            result = self._call(calls, tenant_id, inputs, prompt_version)
        return BatchExecution(payload=_payload(result), provider=result)

    @staticmethod
    def _call(
        calls: ProviderCallService,
        tenant_id: uuid.UUID,
        inputs: Sequence[LLMInput],
        prompt_version: int | None,
    ) -> ProviderCallResult:
        return calls.call(
            tenant_id=tenant_id,
            purpose="BLUEPRINT_EXTRACTION",
            prompt_id="blueprint_extraction",
            inputs=tuple(inputs),
            prompt_version=prompt_version,
            response_schema=blueprint_response_schema(),
            max_output_tokens=16384,
        )

    @staticmethod
    def _batch_refusal(
        plan: PagePlan, outcomes: list[BatchOutcome], failed: list[BatchOutcome]
    ) -> AppError:
        """A refusal that says which pages were not read, and nothing was stored."""

        provider_only = all(
            outcome.error_code
            in {ErrorCode.PROVIDER_UNAVAILABLE.value, ErrorCode.SERVICE_NOT_READY.value}
            for outcome in failed
        )
        named = "; ".join(
            f"batch {outcome.batch.number} ({outcome.batch.page_label}): "
            f"{outcome.error_message or outcome.error_code or 'failed'}"
            for outcome in failed[:4]
        )
        return AppError(
            ErrorCode.PROVIDER_UNAVAILABLE if provider_only else ErrorCode.EXTRACTION_INVALID,
            f"Nothing was extracted: {len(failed)} of {len(outcomes)} extraction "
            f"batch(es) did not complete, so this scheme has no complete reading. {named}."
            + (
                " The provider was unavailable; extract again to retry the "
                "unfinished batches."
                if provider_only
                else " Review the named pages and extract again."
            ),
            details={
                "plan": plan.describe(),
                "batches": [outcome.describe() for outcome in outcomes],
            },
        )


def _payload(result: ProviderCallResult) -> dict[str, Any]:
    try:
        payload = parse_json_text(result.response.text)
    except ValueError as error:
        raise AppError(
            ErrorCode.EXTRACTION_INVALID,
            "A batch of the blueprint extraction was not valid JSON.",
            details={"usage_id": str(result.usage_id)},
        ) from error
    if not isinstance(payload, dict):
        raise AppError(
            ErrorCode.EXTRACTION_INVALID,
            "A batch of the blueprint extraction was not a JSON object.",
            details={"usage_id": str(result.usage_id)},
        )
    return payload
