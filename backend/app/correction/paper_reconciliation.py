"""Comparing the actual question paper and mark scheme with each other.

``reconciliation`` compares structures.  This module adds the source-level
comparison it cannot do on its own: the question paper's own text layer (read by
``paper_extraction`` from the stored pages) becomes the paper side, and each
approved criterion is grounded against the scheme document's text.  The
blueprint still supplies the question list and the marks the engine awards, so a
paper whose text could not be read degrades to exactly the structural comparison
that existed before — it never becomes a false match.

Scope rules are unchanged and deliberate: every content finding is attached to
the question it concerns; only a document-wide failure (no text on any page) is
paper-scoped, and even that is non-blocking and reported as ``UNVERIFIABLE``
because a scan is a limitation of this check, not an error in the paper.  A
missing question is blocking only when the extraction is trustworthy.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from . import paper_extraction, reconciliation, scheme_extraction
from .reconciliation import (
    CODE_PAPER_EXTRA_QUESTION,
    CODE_PAPER_EXTRACTION_INCOMPLETE,
    CODE_PAPER_MARK_DRIFT,
    CODE_PAPER_NUMBERING_AMBIGUOUS,
    CODE_PAPER_QUESTION_ABSENT,
    CODE_PAPER_TEXT_LAYER_UNAVAILABLE,
    CODE_SCHEME_TEXT_LAYER_PARTIAL,
    CODE_SCHEME_TEXT_LAYER_UNAVAILABLE,
    CODE_SCHEME_TRANSCRIPTION_UNGROUNDED,
    SCOPE_PAPER,
    SCOPE_QUESTION,
    SEVERITY_BLOCKING,
    SEVERITY_INFO,
    SEVERITY_WARNING,
    PaperQuestion,
    ReconciliationFinding,
    ReconciliationReport,
)

#: Typed outcomes, recorded in each finding's detail so the API and UI never
#: have to infer a meaning from severity alone.
OUTCOME_CONFIRMED_DISCREPANCY = "CONFIRMED_DISCREPANCY"
OUTCOME_POSSIBLE_DISCREPANCY = "POSSIBLE_DISCREPANCY"
OUTCOME_UNVERIFIABLE = "UNVERIFIABLE"
OUTCOME_MAPPING_FAILURE = "MAPPING_FAILURE"


def _key(value: str) -> str:
    return "".join(str(value or "").split()).casefold()


def _finding(
    code: str,
    message: str,
    *,
    scope: str,
    severity: str,
    outcome: str,
    question_ids: Iterable[str] = (),
    pages: Iterable[int] = (),
    action: str | None = None,
    detail: dict[str, Any] | None = None,
) -> ReconciliationFinding:
    return ReconciliationFinding(
        code=code,
        message=message,
        scope=scope,
        severity=severity,
        question_ids=tuple(dict.fromkeys(str(item) for item in question_ids)),
        pages=tuple(dict.fromkeys(int(page) for page in pages)),
        action=action,
        detail={**(detail or {}), "outcome": outcome},
    )


def _scheme_findings(
    scheme: scheme_extraction.SchemeExtraction | None,
    criteria: Iterable[Any],
) -> list[ReconciliationFinding]:
    """What the scheme's own mark points disagree with the approved rows about.

    A missing text layer is already reported by the transcription grounding, so
    it is not repeated here.  A confirmed disagreement blocks the question it
    concerns; a possible one is a warning that a person adjudicates.  Structural
    limits (no recognisable mark points, ambiguous attribution) are never
    content findings.
    """

    if scheme is None or scheme.status == scheme_extraction.STATUS_NO_TEXT_LAYER:
        return []
    findings: list[ReconciliationFinding] = []
    for item in scheme_extraction.compare(scheme, criteria):
        findings.append(
            _finding(
                item.code,
                item.message,
                scope=SCOPE_QUESTION if item.question_id else SCOPE_PAPER,
                severity=(
                    SEVERITY_BLOCKING if item.confirmed else SEVERITY_WARNING
                ),
                outcome=(
                    OUTCOME_CONFIRMED_DISCREPANCY
                    if item.confirmed
                    else OUTCOME_POSSIBLE_DISCREPANCY
                ),
                question_ids=(item.question_id,) if item.question_id else (),
                pages=item.pages,
                action=(
                    "Compare the printed mark point with the approved criterion, "
                    "then confirm the defect or dismiss the finding."
                ),
                detail={"criterion": item.criterion_code, **item.detail},
            )
        )
    for item in scheme_extraction.structure_findings(scheme):
        findings.append(
            _finding(
                item.code,
                item.message,
                scope=SCOPE_PAPER,
                severity=SEVERITY_WARNING,
                outcome=OUTCOME_UNVERIFIABLE,
                pages=item.pages,
                action=(
                    "Provide a scheme with a readable text layer, or review its mark "
                    "points by hand."
                ),
                detail=item.detail,
            )
        )
    return findings


def _source_findings(
    *,
    leaves: Sequence[tuple[str, int, str | None, str]],
    extraction: paper_extraction.PaperExtraction,
    grounding: paper_extraction.SchemeGrounding,
    criteria: Iterable[Any] = (),
    scheme: scheme_extraction.SchemeExtraction | None = None,
) -> list[ReconciliationFinding]:
    findings: list[ReconciliationFinding] = []
    leaf_marks = {_key(leaf[0]): int(leaf[1]) for leaf in leaves}
    extracted = {_key(question.number): question for question in extraction.questions}

    if extraction.status != paper_extraction.STATUS_EXTRACTED:
        findings.append(
            _finding(
                CODE_PAPER_TEXT_LAYER_UNAVAILABLE,
                "The question paper's own text could not be read "
                f"({extraction.status}), so its wording, givens and marks were not "
                "compared with the scheme. This is an unverified check, not a match.",
                scope=SCOPE_PAPER,
                severity=SEVERITY_INFO,
                outcome=OUTCOME_UNVERIFIABLE,
                pages=extraction.pages_without_text,
                action=(
                    "Provide a question paper with an embedded text layer, or accept "
                    "that source-level reconciliation is unavailable for this paper."
                ),
                detail={
                    "status": extraction.status,
                    "pages_with_text": list(extraction.pages_with_text),
                    "pages_without_text": list(extraction.pages_without_text),
                    "pipeline_version": extraction.pipeline_version,
                },
            )
        )
    elif extraction.ambiguous:
        findings.append(
            _finding(
                CODE_PAPER_NUMBERING_AMBIGUOUS,
                "The question paper repeats a question number, so its questions "
                "cannot be matched to the scheme by numbering alone; no content "
                "finding is claimed from this extraction.",
                scope=SCOPE_PAPER,
                severity=SEVERITY_WARNING,
                outcome=OUTCOME_MAPPING_FAILURE,
                pages=extraction.pages_with_text,
                action="Confirm the paper's numbering before relying on the mapping.",
            )
        )

    if extraction.incomplete_pages:
        findings.append(
            _finding(
                CODE_PAPER_EXTRACTION_INCOMPLETE,
                "Stored text on page(s) "
                + ", ".join(str(page) for page in extraction.incomplete_pages)
                + " reaches the ingestion storage limit, so anything after it was not "
                "read. Questions there are unverifiable, and a question that was not "
                "found is not therefore missing.",
                scope=SCOPE_PAPER,
                severity=SEVERITY_WARNING,
                outcome=OUTCOME_UNVERIFIABLE,
                pages=extraction.incomplete_pages,
                action=(
                    "Re-ingest the question paper so its page text is stored whole "
                    "before relying on content-level reconciliation."
                ),
                detail={"text_limit": paper_extraction.TEXT_EXCERPT_LIMIT},
            )
        )

    for question in extraction.questions:
        key = _key(question.number)
        if key not in leaf_marks:
            findings.append(
                _finding(
                    CODE_PAPER_EXTRA_QUESTION,
                    f"The question paper contains question {question.number}, which "
                    "the approved blueprint does not list; it is not marked.",
                    scope=SCOPE_PAPER,
                    severity=SEVERITY_WARNING,
                    outcome=OUTCOME_POSSIBLE_DISCREPANCY,
                    pages=question.pages,
                    action="Confirm whether this question belongs to the paper.",
                )
            )
            continue
        blueprint_marks = leaf_marks[key]
        if question.marks is not None and question.marks != blueprint_marks:
            findings.append(
                _finding(
                    CODE_PAPER_MARK_DRIFT,
                    f"The question paper prints {question.marks} mark(s) for question "
                    f"{question.number}, while the approved blueprint awards "
                    f"{blueprint_marks}. One of the two states the wrong maximum.",
                    scope=SCOPE_QUESTION,
                    severity=SEVERITY_WARNING,
                    outcome=OUTCOME_POSSIBLE_DISCREPANCY,
                    question_ids=(question.number,),
                    pages=question.pages,
                    action="Confirm this question's maximum before releasing its marks.",
                    detail={
                        "paper_marks": question.marks,
                        "blueprint_marks": blueprint_marks,
                    },
                )
            )

    for question_id, max_marks, _answer_type, _parent in leaves:
        if _key(question_id) in extracted:
            continue
        trusted = extraction.trusted
        findings.append(
            _finding(
                CODE_PAPER_QUESTION_ABSENT,
                (
                    f"Question {question_id} is marked from the blueprint but does not "
                    "appear in the question paper's own text; the papers may be the "
                    "wrong pair or the blueprint may contain an extra question."
                    if trusted
                    else f"Question {question_id} could not be found in the question "
                    "paper's text, but the extraction is not trustworthy enough to "
                    "call it missing; this check is unverified."
                ),
                scope=SCOPE_QUESTION,
                severity=SEVERITY_BLOCKING if trusted else SEVERITY_WARNING,
                outcome=(
                    OUTCOME_CONFIRMED_DISCREPANCY
                    if trusted
                    else OUTCOME_UNVERIFIABLE
                ),
                question_ids=(question_id,),
                pages=extraction.pages_with_text,
                action=(
                    "Confirm the question paper and blueprint describe the same paper."
                    if trusted
                    else "Provide a readable question paper before relying on this check."
                ),
                detail={"blueprint_marks": int(max_marks), "trusted": trusted},
            )
        )

    if not grounding.available:
        findings.append(
            _finding(
                CODE_SCHEME_TEXT_LAYER_UNAVAILABLE,
                "The mark scheme's own text could not be read, so its approved "
                "criteria could not be checked against the scheme document. This is "
                "an unverified check, not a match.",
                scope=SCOPE_PAPER,
                severity=SEVERITY_INFO,
                outcome=OUTCOME_UNVERIFIABLE,
                pages=grounding.pages_without_text,
                action="Provide a scheme with an embedded text layer for this check.",
                detail={"pipeline_version": grounding.pipeline_version},
            )
        )
    elif grounding.partial:
        findings.append(
            _finding(
                CODE_SCHEME_TEXT_LAYER_PARTIAL,
                "The mark scheme's stored text reaches the ingestion limit on at "
                "least one page, so a criterion that was not found may still be in "
                "the part that was not stored. No transcription claim is made.",
                scope=SCOPE_PAPER,
                severity=SEVERITY_INFO,
                outcome=OUTCOME_UNVERIFIABLE,
                pages=grounding.pages_with_text,
                action="Re-ingest the scheme so its page text is stored whole.",
                detail={"text_limit": paper_extraction.TEXT_EXCERPT_LIMIT},
            )
        )
    else:
        for item in grounding.ungrounded:
            findings.append(
                _finding(
                    CODE_SCHEME_TRANSCRIPTION_UNGROUNDED,
                    f"Criterion {item.code} for question {item.question_id} records "
                    f"{item.claim!r}, which does not appear in the mark scheme's own "
                    "text. The approved transcription may differ from the document.",
                    scope=SCOPE_QUESTION,
                    severity=SEVERITY_WARNING,
                    outcome=OUTCOME_POSSIBLE_DISCREPANCY,
                    question_ids=(item.question_id,),
                    pages=grounding.pages_with_text,
                    action="Compare the criterion with the scheme page it came from.",
                    detail={"criterion": item.code, "claim": item.claim},
                )
            )
    findings.extend(_scheme_findings(scheme, criteria))
    return findings


def reconcile_with_sources(
    *,
    leaves: Sequence[tuple[str, int, str | None, str]],
    criteria: Iterable[Any],
    extraction: paper_extraction.PaperExtraction,
    grounding: paper_extraction.SchemeGrounding,
    scheme: scheme_extraction.SchemeExtraction | None = None,
) -> ReconciliationReport:
    """Reconcile the paper's own text and the scheme's rows, then structures.

    The source findings are handed to ``reconciliation.reconcile`` so that
    readiness, held questions and the paper hold are derived in exactly one
    place from the complete finding set.
    """

    # Imported here, not at module scope: ``examination`` imports the engine
    # package, which imports this module, and a module-level import would close
    # that cycle while ``examination`` is still initialising.
    from .examination import scheme_questions

    criteria_list = list(criteria)
    paper: tuple[PaperQuestion, ...] = extraction.paper_questions(leaves)
    return reconciliation.reconcile(
        paper_questions=paper,
        scheme_questions=scheme_questions(criteria_list),
        extra_findings=_source_findings(
            leaves=leaves,
            extraction=extraction,
            grounding=grounding,
            criteria=criteria_list,
            scheme=scheme,
        ),
    )


__all__ = [
    "OUTCOME_CONFIRMED_DISCREPANCY",
    "OUTCOME_MAPPING_FAILURE",
    "OUTCOME_POSSIBLE_DISCREPANCY",
    "OUTCOME_UNVERIFIABLE",
    "reconcile_with_sources",
]
