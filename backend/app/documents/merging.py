"""Merge the batches of one scheme reading into one structure, deterministically.

Batching a document creates the possibility of a broken merge: the same question
returned twice, two batches disagreeing about a question's marks, a batch-local
page number standing in for the document's own.  This module is the only place
those cases are decided, and it decides them without a second provider request.

The rules are the same for both extraction paths:

* order is the document's order: batch number first, position inside the batch
  second, so the merge does not depend on which batch answered first;
* a record repeated by two batches is kept once when the readings are identical,
  and is a **conflict** when they are not — a conflict is reported to a person,
  never silently resolved in one batch's favour;
* every criterion keeps an original PDF page number.  A page outside the batch
  that claims it is refused, because that is what a batch-local number looks like.

Nothing here validates the paper's marks: that stays with the existing blueprint
schema and the existing criteria coverage check, which the merged result still
has to pass.  A conflict is reported before those run, and the caller fails
closed.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from .batches import PlannedBatch


def _canonical(value: Any) -> str:
    """A stable text form, so "identical" does not depend on dict order."""

    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )


def _strings(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if str(item).strip()]


def _union(left: Any, right: Any) -> list[str]:
    merged: list[str] = []
    for item in [*_strings(left), *_strings(right)]:
        if item not in merged:
            merged.append(item)
    return merged


@dataclass(slots=True)
class BlueprintMerge:
    """The merged blueprint document and what merging had to decide."""

    payload: dict[str, Any]
    conflicts: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.conflicts

    def describe(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "questions": len(self.payload.get("questions") or []),
            "duplicates": list(self.duplicates),
            "conflicts": list(self.conflicts),
            "notes": list(self.notes),
        }


def _combine_questions(
    left: dict[str, Any], right: dict[str, Any]
) -> tuple[dict[str, Any], str | None]:
    """Combine two readings of one question, or say why they cannot be combined."""

    left_marks = left.get("max_marks")
    right_marks = right.get("max_marks")
    if (
        isinstance(left_marks, int)
        and isinstance(right_marks, int)
        and left_marks != right_marks
    ):
        return left, (
            f"the batches disagree on its maximum marks ({left_marks} and "
            f"{right_marks})"
        )
    if bool(left.get("excluded")) != bool(right.get("excluded")):
        return left, "one batch excludes it and another does not"

    combined = dict(left)
    if not isinstance(left_marks, int) and isinstance(right_marks, int):
        combined["max_marks"] = right_marks
    for name in ("label", "answer_type", "exclusion_reason"):
        if not combined.get(name) and right.get(name):
            combined[name] = right[name]
    instructions = _union(
        left.get("special_instructions"), right.get("special_instructions")
    )
    if instructions or "special_instructions" in left or "special_instructions" in right:
        combined["special_instructions"] = instructions
    refs = _union(left.get("criteria_refs"), right.get("criteria_refs"))
    if refs or "criteria_refs" in left or "criteria_refs" in right:
        combined["criteria_refs"] = refs

    left_children = left.get("subquestions")
    right_children = right.get("subquestions")
    left_children = left_children if isinstance(left_children, list) else []
    right_children = right_children if isinstance(right_children, list) else []
    if left_children or right_children:
        children: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for source in (left_children, right_children):
            for child in source:
                if not isinstance(child, dict):
                    return left, "one batch returned a sub-question that is not an object"
                identifier = str(child.get("question_id") or "").strip()
                if not identifier:
                    return left, "one batch returned a sub-question with no identifier"
                key = identifier.casefold()
                if key not in children:
                    children[key] = {**child, "question_id": identifier}
                    order.append(key)
                    continue
                merged_child, problem = _combine_questions(children[key], child)
                if problem is not None:
                    return left, f"sub-question {identifier!r} {problem}"
                children[key] = merged_child
        combined["subquestions"] = [children[key] for key in order]
    return combined, None


def merge_blueprints(
    batches: Sequence[tuple[PlannedBatch, dict[str, Any]]],
) -> BlueprintMerge:
    """One blueprint document from the successful batches, in document order.

    ``total_marks`` is computed from the merged questions, never taken from a
    batch's own arithmetic: each batch only saw part of the paper, so its total
    is a partial sum presented as a whole.
    """

    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    conflicts: list[str] = []
    duplicates: list[str] = []
    notes: list[str] = []
    paper_codes: list[str] = []

    for batch, payload in batches:
        prefix = f"batch {batch.number} ({batch.page_label})"
        if not isinstance(payload, dict):
            conflicts.append(f"{prefix} did not return a JSON object")
            continue
        questions = payload.get("questions")
        if not isinstance(questions, list):
            conflicts.append(f"{prefix} returned no question list")
            continue
        seen_here: set[str] = set()
        for raw in questions:
            if not isinstance(raw, dict):
                conflicts.append(f"{prefix} returned a question that is not an object")
                continue
            identifier = str(raw.get("question_id") or "").strip()
            if not identifier:
                conflicts.append(f"{prefix} returned a question with no identifier")
                continue
            key = identifier.casefold()
            if key in seen_here:
                conflicts.append(f"{prefix} lists question {identifier!r} more than once")
                continue
            seen_here.add(key)
            if key not in merged:
                merged[key] = {**raw, "question_id": identifier}
                order.append(key)
                continue
            combined, problem = _combine_questions(merged[key], raw)
            if problem is not None:
                conflicts.append(f"question {identifier!r}: {problem}")
                continue
            if _canonical(combined) == _canonical(merged[key]):
                duplicates.append(f"question {identifier!r} repeated in {prefix}")
            merged[key] = combined
        code = str(payload.get("paper_code") or "").strip()
        if code and code not in paper_codes:
            paper_codes.append(code)
        for note in _strings(payload.get("notes")):
            notes.append(f"Batch {batch.number}: {note}")

    questions = [merged[key] for key in order]
    if not questions:
        conflicts.append("no batch returned a question")
    total = sum(
        question["max_marks"]
        for question in questions
        if not question.get("excluded") and isinstance(question.get("max_marks"), int)
    )
    payload: dict[str, Any] = {
        "questions": questions,
        "total_marks": total,
        "notes": notes,
    }
    if paper_codes:
        payload["paper_code"] = paper_codes[0]
        if len(paper_codes) > 1:
            notes.append(
                "The batches printed different paper codes ("
                + ", ".join(paper_codes)
                + "); the first was kept."
            )
    if len(batches) > 1:
        notes.append(
            "The scheme was read in "
            + str(len(batches))
            + " batches and merged in page order: "
            + ", ".join(
                f"batch {batch.number} = {batch.page_label}" for batch, _ in batches
            )
            + "."
        )
    return BlueprintMerge(
        payload=payload, conflicts=conflicts, duplicates=duplicates, notes=notes
    )


@dataclass(slots=True)
class CriteriaMerge:
    """The merged criteria document and what merging had to decide."""

    payload: dict[str, Any]
    conflicts: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    page_corrections: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.conflicts

    def describe(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "questions": len(self.payload.get("questions") or []),
            "total_marks": self.payload.get("total_marks"),
            "duplicates": list(self.duplicates),
            "conflicts": list(self.conflicts),
            "page_corrections": list(self.page_corrections),
            "warnings": list(self.warnings),
        }


def _integer(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _source_page(
    criterion: dict[str, Any],
    entry: dict[str, Any],
    batch: PlannedBatch,
    *,
    question_id: str,
    conflicts: list[str],
    page_corrections: list[dict[str, Any]],
    warnings: list[str],
) -> None:
    """Keep one criterion's page number in the document's own numbering.

    A page the batch does not carry is refused: that is what a batch-local number
    looks like, and letting it through would attribute the mark point to a page
    that prints something else.  A missing page is filled only when the batch
    carries exactly one page and the answer is therefore unambiguous; otherwise
    it is reported as a warning, never invented.
    """

    identity = f"question {question_id!r} mark point {criterion.get('code')!r}"
    page = _integer(criterion.get("source_page"))
    if page is None:
        page = _integer((entry.get("source_ref") or {}).get("pdf_page"))
    if page is None:
        if len(batch.page_indexes) == 1:
            page = batch.page_indexes[0]
            criterion["source_page"] = page
            page_corrections.append(
                {"question_id": question_id, "code": criterion.get("code"), "page": page}
            )
        else:
            warnings.append(
                f"{identity} names no original page; batch {batch.number} carries "
                f"{batch.page_label}, so a reviewer cannot check it on the page"
            )
        return
    if page < 1 or page not in batch.page_indexes:
        conflicts.append(
            f"{identity} names page {page}, which batch {batch.number} does not "
            f"carry (original {batch.page_label}); a page number inside a batch "
            "must never replace the document's own page number"
        )
        return
    criterion["source_page"] = page


def merge_criteria(
    batches: Sequence[tuple[PlannedBatch, dict[str, Any]]],
) -> CriteriaMerge:
    """One criteria document from the successful batches, in document order.

    A question that continues across a batch boundary appears in both batches;
    its mark points are unioned by ``(code, ordinal)`` and identical readings are
    kept once.  Two different readings of the same printed mark point are a
    conflict, because either could be the printed rule and choosing one would
    invent a marking decision.
    """

    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    identities: dict[str, dict[tuple[str, int], dict[str, Any]]] = {}
    conflicts: list[str] = []
    duplicates: list[str] = []
    page_corrections: list[dict[str, Any]] = []
    warnings: list[str] = []

    for batch, payload in batches:
        prefix = f"batch {batch.number} ({batch.page_label})"
        if not isinstance(payload, dict):
            conflicts.append(f"{prefix} did not return a JSON object")
            continue
        questions = payload.get("questions")
        if not isinstance(questions, list):
            conflicts.append(f"{prefix} returned no question list")
            continue
        for raw in questions:
            if not isinstance(raw, dict):
                conflicts.append(f"{prefix} returned a question that is not an object")
                continue
            question_id = str(raw.get("question_id") or "").strip()
            if not question_id:
                conflicts.append(f"{prefix} returned a question with no identifier")
                continue
            key = question_id.casefold()
            criteria = raw.get("criteria")
            if not isinstance(criteria, list):
                conflicts.append(
                    f"question {question_id!r} in {prefix} returned no criteria list"
                )
                continue
            if key not in merged:
                merged[key] = {
                    "question_id": question_id,
                    "criteria": [],
                }
                if isinstance(raw.get("source_ref"), dict):
                    merged[key]["source_ref"] = dict(raw["source_ref"])
                order.append(key)
                identities[key] = {}
            target = merged[key]
            known = identities[key]
            for position, criterion in enumerate(criteria):
                if not isinstance(criterion, dict):
                    conflicts.append(
                        f"question {question_id!r} in {prefix} has a mark point "
                        "that is not an object"
                    )
                    continue
                code = str(criterion.get("code") or "").strip()
                if not code:
                    conflicts.append(
                        f"question {question_id!r} in {prefix} has a mark point "
                        "with no code"
                    )
                    continue
                _source_page(
                    criterion,
                    raw,
                    batch,
                    question_id=question_id,
                    conflicts=conflicts,
                    page_corrections=page_corrections,
                    warnings=warnings,
                )
                ordinal = _integer(criterion.get("ordinal"))
                identity = (code.upper(), position if ordinal is None else ordinal)
                existing = known.get(identity)
                if existing is None:
                    known[identity] = {
                        "code": code,
                        "position": len(target["criteria"]),
                        "criterion": criterion,
                    }
                    target["criteria"].append(criterion)
                    continue
                if _canonical(existing["criterion"]) == _canonical(criterion):
                    duplicates.append(
                        f"question {question_id!r} mark point {code!r} ordinal "
                        f"{identity[1]} repeated in {prefix}"
                    )
                    continue
                conflicts.append(
                    f"question {question_id!r} mark point {code!r} ordinal "
                    f"{identity[1]} is printed differently by two batches "
                    f"(marks {existing['criterion'].get('marks')!r} and "
                    f"{criterion.get('marks')!r})"
                )

    questions = [merged[key] for key in order]
    for question in questions:
        # Ordinal restores the printed order across batches; the position it was
        # appended at keeps the merge stable when two points share an ordinal.
        indexed = list(enumerate(question["criteria"]))
        indexed.sort(
            key=lambda item: (
                _integer(item[1].get("ordinal"))
                if _integer(item[1].get("ordinal")) is not None
                else 10**6,
                item[0],
            )
        )
        question["criteria"] = [criterion for _, criterion in indexed]
    if not questions:
        conflicts.append("no batch returned a question")
    total = 0
    for question in questions:
        for criterion in question["criteria"]:
            marks = _integer(criterion.get("marks"))
            if marks is not None and marks > 0:
                total += marks
    payload: dict[str, Any] = {
        "questions": questions,
        # Computed from the rows the merge produced, never taken from a batch's
        # own total, which can only describe the part of the paper that batch saw.
        "total_marks": total,
        "notes": list(warnings),
    }
    return CriteriaMerge(
        payload=payload,
        conflicts=conflicts,
        duplicates=duplicates,
        page_corrections=page_corrections,
        warnings=warnings,
    )
