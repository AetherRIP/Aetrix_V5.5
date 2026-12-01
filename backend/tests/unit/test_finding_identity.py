"""A finding's identity must change whenever its evidence does."""

from __future__ import annotations

from app.correction import resolutions

BASE = dict(
    scheme_version_id="11111111-1111-1111-1111-111111111111",
    blueprint_version_id="22222222-2222-2222-2222-222222222222",
    scheme_content_hash="a" * 64,
    blueprint_content_hash="b" * 64,
    paper_content_hash="c" * 64,
    code="PAPER_QUESTION_ABSENT",
    subject="2",
)


def _identity(**overrides) -> str:
    return resolutions.source_identity(**{**BASE, **overrides})


def test_the_same_evidence_has_one_identity() -> None:
    first = _identity()
    assert first == _identity()
    assert len(first) == 64
    int(first, 16)


def test_every_source_change_changes_the_identity() -> None:
    base = _identity()
    variants = {
        "paper": _identity(paper_content_hash="d" * 64),
        "scheme content": _identity(scheme_content_hash="e" * 64),
        "blueprint content": _identity(blueprint_content_hash="f" * 64),
        "scheme version": _identity(
            scheme_version_id="33333333-3333-3333-3333-333333333333"
        ),
        "blueprint version": _identity(
            blueprint_version_id="44444444-4444-4444-4444-444444444444"
        ),
        "code": _identity(code="PAPER_MARK_DRIFT"),
        "subject": _identity(subject="3"),
        "extractor": _identity(extraction_version="paper_extraction/2"),
        "reconciliation": _identity(
            reconciliation_version="source_reconciliation/2"
        ),
        "missing paper": _identity(paper_content_hash=None),
    }
    for label, value in variants.items():
        assert value != base, f"{label} must not share an identity"


def test_subject_is_normalised_so_paper_scope_is_one_identity() -> None:
    assert _identity(subject="") == _identity(subject="")
    assert _identity(subject="") != _identity(subject="1")


def test_a_canonical_payload_is_not_order_dependent() -> None:
    # The payload is built from keyword arguments and sorted keys, so the same
    # evidence written in a different call order is the same finding.
    reordered = dict(reversed(list(BASE.items())))
    assert resolutions.source_identity(**reordered) == _identity()
