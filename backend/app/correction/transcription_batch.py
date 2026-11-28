"""Several blind readings of one page set, carried by one request.

The independent reading is bought per awarded question, and on a real paper that
is forty requests for seven pages: the same page image is transmitted six times,
and the reader is told the same rules six times before it is asked a different
question.  The cost is not the reading; it is the repetition around it.

Two rules shape everything here:

* **sharing is only ever within one page set.**  Two questions answered on
  different pages cannot share a request without sending a page the reader was
  not asked about, so they never do.  The planner groups by the exact page ids
  the selector chose, and a group that would exceed the operator's limit is
  split rather than thinned.
* **no question's outcome depends on another's.**  A reply is accepted one
  question at a time, and a question that is missing, duplicated or malformed is
  named in ``retry`` so the caller can buy it its own request.  One bad reading
  therefore costs one extra request, never the batch.

Nothing here marks, verifies or decides.  The planner is a pure function of the
page sets and the parser is a pure function of the reply, so both are tested
without a provider, a database or a page image.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

#: What a blind reader may say it found: writing, no writing, or writing it
#: cannot read.  Illegible is not an empty answer, and an unknown value is not
#: read as agreement.
EVIDENCE_STATUSES = frozenset({"WRITTEN", "ABSENT", "ILLEGIBLE"})
STATUS_WRITTEN = "WRITTEN"
STATUS_ABSENT = "ABSENT"
STATUS_ILLEGIBLE = "ILLEGIBLE"

#: Why one question's reading of a batch reply was not usable.  The caller buys
#: that question its own request; the code is recorded so an operator can see why.
PROBLEM_MISSING = "MISSING_FROM_REPLY"
PROBLEM_DUPLICATE = "DUPLICATED_IN_REPLY"


@dataclass(frozen=True, slots=True)
class ReadingBatch:
    """One request: a page set, and the questions answered on it."""

    page_ids: tuple[str, ...]
    page_indices: tuple[int, ...]
    question_ids: tuple[str, ...]

    @property
    def shared(self) -> bool:
        """Whether this request carries more than one question."""

        return len(self.question_ids) > 1

    def describe(self) -> dict[str, object]:
        return {
            "pages": list(self.page_indices),
            "questions": list(self.question_ids),
            "shared": self.shared,
        }


def plan_batches(
    targets: Iterable[tuple[str, Sequence[str], Sequence[int]]],
    *,
    max_questions: int,
) -> list[ReadingBatch]:
    """Group questions that read exactly the same pages, in selection order.

    ``targets`` yields ``(question_id, page_ids, page_indices)`` in the order the
    selector ranked them, so the batch order is that ranking too: the riskiest
    award is read first, and an interrupted run has spent its requests on the
    questions that mattered most.  A duplicate question id is ignored rather than
    counted twice, and a question with no page set is left to the caller, which
    records it as unavailable without spending a request.
    """

    limit = max(1, int(max_questions))
    order: list[tuple[str, ...]] = []
    members: dict[tuple[str, ...], list[tuple[str, tuple[int, ...]]]] = {}
    for question_id, page_ids, page_indices in targets:
        key = tuple(str(page_id) for page_id in page_ids)
        if not key:
            continue
        entry = members.setdefault(key, [])
        if any(existing == str(question_id) for existing, _ in entry):
            continue
        if key not in order:
            order.append(key)
        entry.append((str(question_id), tuple(int(index) for index in page_indices)))

    batches: list[ReadingBatch] = []
    for key in order:
        rows = members[key]
        indices = rows[0][1]
        for start in range(0, len(rows), limit):
            chunk = rows[start : start + limit]
            batches.append(
                ReadingBatch(
                    page_ids=key,
                    page_indices=indices,
                    question_ids=tuple(question_id for question_id, _ in chunk),
                )
            )
    return batches


@dataclass(frozen=True, slots=True)
class Reading:
    """One question's reading as the batch reply stated it."""

    question_id: str
    evidence_status: str
    transcript: str | None
    confidence: float | None
    review_reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class BatchReply:
    """What one batch reply gave, and what must be bought again."""

    readings: Mapping[str, Reading]
    retry: tuple[str, ...] = ()
    unexpected: tuple[str, ...] = ()
    #: Set when the reply as a whole could not be read; then every question is
    #: in ``retry`` and nothing from it is used.
    problem: str | None = None

    def describe(self) -> dict[str, object]:
        return {
            "readings": len(self.readings),
            "retry": list(self.retry),
            "unexpected": list(self.unexpected),
            "problem": self.problem,
        }


def _reading(question_id: str, item: Mapping[str, object]) -> Reading:
    """One entry of a batch reply, normalised exactly as the single reply is.

    A reader that says nothing is written and then transcribes something, or
    says work is written and returns nothing, has contradicted itself; neither
    reply can verify a mark, so both are recorded as illegible.  The same rule is
    applied here as in the single-question path, because the comparison that
    follows must not depend on which request shape carried the reading.
    """

    declared = item.get("evidence_status")
    status = (
        str(declared).strip().upper()
        if declared is not None and str(declared).strip().upper() in EVIDENCE_STATUSES
        else STATUS_ILLEGIBLE
    )
    raw = item.get("transcript")
    transcript = raw if isinstance(raw, str) else None
    if raw is not None and not isinstance(raw, str):
        status = STATUS_ILLEGIBLE
    confidence: float | None
    declared_confidence = item.get("confidence")
    try:
        confidence = float(declared_confidence) if declared_confidence is not None else None
    except (TypeError, ValueError):
        confidence = None
    if status == STATUS_ABSENT and (transcript or "").strip():
        status = STATUS_ILLEGIBLE
    if status == STATUS_WRITTEN and not (transcript or "").strip():
        status = STATUS_ILLEGIBLE
    reasons = item.get("review_reasons")
    review_reasons = (
        tuple(str(reason) for reason in reasons)
        if isinstance(reasons, list)
        else ()
    )
    return Reading(
        question_id=question_id,
        evidence_status=status,
        transcript=transcript,
        confidence=confidence,
        review_reasons=review_reasons,
    )


def parse_batch_reply(payload: object, *, expected: Sequence[str]) -> BatchReply:
    """Read one batch reply against the questions that were asked.

    The reply is untrusted.  An entry for a question that was not asked is
    recorded as unexpected and used for nothing; a question that appears twice is
    ambiguous and therefore given to neither entry; a question that is absent is
    retried on its own.  When the envelope itself cannot be read, every question
    is retried — the caller falls back to one request per question, which is the
    behaviour that existed before batching, so a malformed batch degrades the
    request shape and never the verification.
    """

    wanted = [str(question_id) for question_id in expected]
    if not isinstance(payload, dict):
        return BatchReply(readings={}, retry=tuple(wanted), problem="NOT_AN_OBJECT")
    raw = payload.get("readings")
    if not isinstance(raw, list):
        return BatchReply(readings={}, retry=tuple(wanted), problem="NO_READINGS")

    readings: dict[str, Reading] = {}
    duplicated: set[str] = set()
    unexpected: list[str] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        question_id = str(item.get("question_id") or "").strip()
        if question_id not in wanted:
            if question_id:
                unexpected.append(question_id)
            continue
        if question_id in readings:
            duplicated.add(question_id)
            continue
        readings[question_id] = _reading(question_id, item)
    for question_id in duplicated:
        readings.pop(question_id, None)

    retry = tuple(question_id for question_id in wanted if question_id not in readings)
    return BatchReply(
        readings=readings,
        retry=retry,
        unexpected=tuple(sorted(set(unexpected))),
        problem=None,
    )


__all__ = [
    "EVIDENCE_STATUSES",
    "PROBLEM_DUPLICATE",
    "PROBLEM_MISSING",
    "STATUS_ABSENT",
    "STATUS_ILLEGIBLE",
    "STATUS_WRITTEN",
    "BatchReply",
    "Reading",
    "ReadingBatch",
    "parse_batch_reply",
    "plan_batches",
]
