"""What a reviewer decided about a finding, and which inputs it applies to.

A resolution is a human judgement, not a result.  Four dispositions are
distinct because their consequences differ:

``CONFIRMED_DEFECT``
    The source or scheme really is wrong.  The finding keeps blocking; only a
    corrected version (or a separately authorised exception) can release it.

``FALSE_POSITIVE``
    The automated finding was wrong.  It stops blocking *the same inputs only*.

``ACCEPTED_EXCEPTION``
    An authorised reviewer accepts a known issue.  It stops blocking, but only
    for the exact inputs and scope recorded, and never for a viewer or a
    reviewer below the authority this module requires.

``FIXED_DEFECT``
    The reviewer points at a corrected scheme version.  The old version keeps
    its finding and its blocking effect until the corrected version is itself
    reconciled; this module never declares a version clean.

The *suppression key* is the whole safety mechanism: it hashes the source
identities a finding depends on, so dismissing this finding cannot silence a
lookalike against a re-ingested paper, a new scheme version, a different
blueprint or a changed extraction pipeline.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Any

DISPOSITION_CONFIRMED = "CONFIRMED_DEFECT"
DISPOSITION_FALSE_POSITIVE = "FALSE_POSITIVE"
DISPOSITION_ACCEPTED_EXCEPTION = "ACCEPTED_EXCEPTION"
DISPOSITION_FIXED = "FIXED_DEFECT"

DISPOSITIONS = frozenset(
    {
        DISPOSITION_CONFIRMED,
        DISPOSITION_FALSE_POSITIVE,
        DISPOSITION_ACCEPTED_EXCEPTION,
        DISPOSITION_FIXED,
    }
)

#: The dispositions that stop a finding from blocking the *same* inputs again.
#: A confirmed or fixed defect deliberately does not appear here.
SUPPRESSIVE_DISPOSITIONS = frozenset(
    {DISPOSITION_FALSE_POSITIVE, DISPOSITION_ACCEPTED_EXCEPTION}
)

#: An exception is an override of the engine's own safety judgement, so it needs
#: more authority than a normal review action.
EXCEPTION_ROLES = frozenset({"OWNER", "ADMIN", "PLATFORM_OWNER"})

#: The resolution status each disposition leaves behind, for the vocabulary the
#: table and API already expose.
STATUS_FOR_DISPOSITION = {
    DISPOSITION_CONFIRMED: "RESOLVED",
    DISPOSITION_FALSE_POSITIVE: "RESOLVED",
    DISPOSITION_ACCEPTED_EXCEPTION: "ACCEPTED_RISK",
    DISPOSITION_FIXED: "SUPERSEDED",
}

#: Bumped when the inputs a suppression depends on change, so old keys cannot
#: silence a new evaluation.
RECONCILIATION_VERSION = "source_reconciliation/1"

#: Bumped whenever the identity payload changes, so old rows can never collide
#: with a new definition of what "the same finding" means.
SOURCE_IDENTITY_VERSION = "reconciliation-source/1"

#: The extraction version participates: a better extractor may legitimately see
#: a different paper, and that must be a new identity, not a reused dismissal.
EXTRACTION_VERSION = "paper_extraction/1"


def source_identity(
    *,
    scheme_version_id: uuid.UUID | str,
    blueprint_version_id: uuid.UUID | str,
    scheme_content_hash: str | None,
    blueprint_content_hash: str | None,
    paper_content_hash: str | None,
    code: str,
    subject: str,
    reconciliation_version: str = RECONCILIATION_VERSION,
    extraction_version: str = EXTRACTION_VERSION,
) -> str:
    """The exact inputs one finding was produced from, as a stable hash.

    Versions alone are not identity: the same scheme and blueprint used with a
    re-ingested question paper describe different evidence.  A reviewer's
    dismissal belongs to the evidence they saw, so the paper's content hash (and
    the extractor that read it) are part of the key.
    """

    payload = {
        "v": SOURCE_IDENTITY_VERSION,
        "scheme_version_id": str(scheme_version_id),
        "blueprint_version_id": str(blueprint_version_id),
        "scheme_content_hash": scheme_content_hash,
        "blueprint_content_hash": blueprint_content_hash,
        "paper_content_hash": paper_content_hash,
        "code": str(code),
        "subject": str(subject or ""),
        "reconciliation_version": reconciliation_version,
        "extraction_version": extraction_version,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def suppression_key(
    *,
    scheme_version_id: Any,
    blueprint_version_id: Any,
    scheme_content_hash: str | None,
    blueprint_content_hash: str | None,
    code: str,
    subject: str,
) -> str:
    """The exact inputs this finding was observed against, canonically hashed.

    Two findings that differ in any source identity produce different keys, so a
    dismissal cannot leak onto a corrected document, a new scheme version, a
    re-mapped blueprint, or a re-extraction of the same paper.
    """

    payload = {
        "version": RECONCILIATION_VERSION,
        "scheme_version_id": str(scheme_version_id),
        "blueprint_version_id": str(blueprint_version_id),
        "scheme_content_hash": str(scheme_content_hash or ""),
        "blueprint_content_hash": str(blueprint_content_hash or ""),
        "code": str(code),
        "subject": str(subject or ""),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class Suppression:
    """One reviewer decision that applies to a finding's exact inputs."""

    code: str
    subject: str
    disposition: str
    finding_id: str


__all__ = [
    "DISPOSITIONS",
    "DISPOSITION_ACCEPTED_EXCEPTION",
    "DISPOSITION_CONFIRMED",
    "DISPOSITION_FALSE_POSITIVE",
    "DISPOSITION_FIXED",
    "EXCEPTION_ROLES",
    "RECONCILIATION_VERSION",
    "STATUS_FOR_DISPOSITION",
    "SUPPRESSIVE_DISPOSITIONS",
    "Suppression",
    "source_identity",
    "suppression_key",
]
