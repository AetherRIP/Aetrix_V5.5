"""Give each finding the exact source identity that produced it.

A finding used to be unique per ``(scheme_version, blueprint_version, subject,
code)``.  The question paper was not part of that key, so re-ingesting the paper
could land on the previous row and silently keep the reviewer's dismissal
against evidence they never saw.

This revision adds ``source_identity`` — a hash over the paper hash, scheme hash,
blueprint hash, extractor and reconciliation versions, code and subject — and
makes it part of the uniqueness.  Existing rows are backfilled from the hashes
already stored on the scheme and blueprint versions (their paper hash is
unknowable in hindsight, so it is recorded as NULL and those rows keep their old
identity semantics).

Revision ID: 0058_finding_source_identity
Revises: 0057_finding_dispositions
"""

from __future__ import annotations

import hashlib
import json

import sqlalchemy as sa
from alembic import op

revision = "0058_finding_source_identity"
down_revision = "0057_finding_dispositions"
branch_labels = None
depends_on = None


def _backfill_identity(connection) -> None:
    rows = connection.execute(
        sa.text(
            """
            SELECT f.id, f.scheme_version_id, f.blueprint_version_id, f.subject,
                   f.code, s.content_hash AS scheme_hash,
                   b.content_hash AS blueprint_hash
            FROM reconciliation_findings f
            LEFT JOIN mark_scheme_versions s ON s.id = f.scheme_version_id
            LEFT JOIN exam_blueprint_versions b ON b.id = f.blueprint_version_id
            """
        )
    ).mappings()
    for row in list(rows):
        payload = {
            "v": "reconciliation-source/1",
            "scheme_version_id": str(row["scheme_version_id"]),
            "blueprint_version_id": str(row["blueprint_version_id"]),
            "scheme_content_hash": row["scheme_hash"],
            "blueprint_content_hash": row["blueprint_hash"],
            "paper_content_hash": None,
            "code": row["code"],
            "subject": row["subject"] or "",
            "reconciliation_version": "source_reconciliation/1",
            "extraction_version": "paper_extraction/1",
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        connection.execute(
            sa.text(
                "UPDATE reconciliation_findings SET source_identity = :digest "
                "WHERE id = :id"
            ),
            {"digest": digest, "id": row["id"]},
        )


def upgrade() -> None:
    op.add_column(
        "reconciliation_findings",
        sa.Column("source_identity", sa.String(length=64), nullable=True),
    )
    _backfill_identity(op.get_bind())
    op.alter_column(
        "reconciliation_findings", "source_identity", nullable=False
    )
    op.drop_constraint(
        "uq_reconciliation_identity", "reconciliation_findings", type_="unique"
    )
    op.create_index(
        "uq_reconciliation_source_identity",
        "reconciliation_findings",
        [
            "scheme_version_id",
            "blueprint_version_id",
            "subject",
            "code",
            "source_identity",
        ],
        unique=True,
    )


def downgrade() -> None:
    # Rows created under the new identity may share the old tuple; the old
    # constraint cannot represent them, so failing loudly is correct rather than
    # deleting a reviewer's history to make the schema fit.
    op.drop_index(
        "uq_reconciliation_source_identity", table_name="reconciliation_findings"
    )
    op.create_unique_constraint(
        "uq_reconciliation_identity",
        "reconciliation_findings",
        ["scheme_version_id", "blueprint_version_id", "subject", "code"],
    )
    op.drop_column("reconciliation_findings", "source_identity")
