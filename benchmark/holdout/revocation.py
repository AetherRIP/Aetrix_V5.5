"""Revoking a certified holdout paper, and recording why.

A holdout paper stops being evidence when its reference changes, when a dispute is
upheld or when the school withdraws the material.  Removing it from the working
manifest by hand is not auditable, so this module writes a *new manifest
revision* from which the paper is absent and which carries an immutable
revocation record naming the approval that authorised it.

Three properties are deliberate:

* the input manifest is never modified — the revocation is a new revision;
* the validator still has the final word: the projected manifest is validated
  before anything is written, and the dataset status is recomputed from the
  papers that remain (``blocked_no_certified_papers`` when none do);
* revocation needs the same explicit human approval as promotion, validated by
  the same schema, so a script cannot silently retire evidence.

It is not re-certification: a corrected paper must be registered again from its
own workspace.
"""

from __future__ import annotations

import copy
from pathlib import Path

from . import manifest, reference, schemas, store

PROTOCOL_VERSION = "holdout-revocation/1"
RECORD_VERSION = 1
MIN_REASON_CHARS = 20

_STATUS_BY_COUNT = (
    ("blocked_no_certified_papers", 0),
    ("underpowered_descriptive", manifest.MIN_PAPERS_FOR_DECISION),
    ("certified_holdout", None),
)


class RevocationError(ValueError):
    """The revocation gate failed; no evidence was changed."""


def revocation_id(manifest_path: Path, paper_id: str) -> str:
    """The identifier an approval must name for this paper and manifest state."""

    digest = store.sha256_file(Path(manifest_path))[:12]
    return f"revoke-{paper_id}-{digest}"


def _status_for(certified: int) -> str:
    if certified == 0:
        return "blocked_no_certified_papers"
    if certified < manifest.MIN_PAPERS_FOR_DECISION:
        return "underpowered_descriptive"
    return "certified_holdout"


def revoke(
    *,
    manifest_path: Path,
    paper_id: str,
    reason: str,
    approval: dict | None,
    root: Path | None = None,
    output_dir: Path | None = None,
    dry_run: bool = False,
) -> dict:
    """Write a manifest revision without ``paper_id`` and the approval that did it."""

    manifest_file = Path(manifest_path)
    if not manifest_file.is_file():
        raise RevocationError("manifest does not exist")
    base_sha = store.sha256_file(manifest_file)
    data = manifest.load(manifest_file)
    papers = list(data.get("papers") or [])
    entry = next(
        (item for item in papers if str(item.get("paper_id")) == str(paper_id)), None
    )
    if entry is None:
        raise RevocationError(f"paper {paper_id!r} is not in this manifest")
    if str(entry.get("status")) != "certified":
        raise RevocationError("only a certified paper can be revoked")

    statement = str(reason or "").strip()
    if len(statement) < MIN_REASON_CHARS:
        raise RevocationError(
            f"a revocation reason of at least {MIN_REASON_CHARS} characters is required"
        )
    identifying = list(schemas.find_identifying_information(statement))
    if identifying:
        raise RevocationError("revocation reason contains " + ", ".join(identifying))

    revision = revocation_id(manifest_file, str(paper_id))
    problems = schemas.validate_approval_evidence(approval, revision_id=revision)
    if problems:
        raise RevocationError("; ".join(sorted(set(problems))))

    payload = copy.deepcopy(data)
    payload["papers"] = [
        item for item in payload.get("papers") or []
        if str(item.get("paper_id")) != str(paper_id)
    ]
    certified = sum(
        1 for item in payload["papers"] if str(item.get("status")) == "certified"
    )
    payload["status"] = _status_for(certified)
    payload["revocation"] = {
        "protocol_version": PROTOCOL_VERSION,
        "record_version": RECORD_VERSION,
        "revision_id": revision,
        "paper_id": str(paper_id),
        "reason": statement,
        "approver_id": approval["approver_id"],
        "approved_on": approval["approved_on"],
        "approval_sha256": store.sha256_bytes(reference.canonical_bytes(approval)),
        "manifest_base_sha256": base_sha,
        "removed_entry_sha256": reference.canonical_sha256(entry),
        "revoked_at": store.now_iso(),
        "identity_verified": False,
    }

    result = manifest.validate_manifest(
        payload,
        base_dir=Path(root) if root is not None else None,
        check_code=False,
    )
    if not result["valid"]:
        raise RevocationError(
            "revoked manifest is invalid: " + "; ".join(result["problems"])
        )

    digest = reference.canonical_sha256(payload)
    payload["manifest_revision_id"] = f"manifest-{digest[:12]}"
    if not dry_run:
        directory = (
            Path(output_dir)
            if output_dir is not None
            else Path(root or store.BENCHMARK_DIR) / "holdout" / "manifests"
        )
        path = store.safe_child(directory, f"holdout_manifest.{digest[:12]}.json")
        try:
            store.write_json_atomic(path, payload, replace=False)
        except store.StoreError as error:
            raise RevocationError(f"cannot write manifest revision: {error}") from error
        payload["path"] = str(path)
    return payload


__all__ = [
    "MIN_REASON_CHARS",
    "PROTOCOL_VERSION",
    "RECORD_VERSION",
    "RevocationError",
    "revocation_id",
    "revoke",
]
