"""finding dispositions and exact-source suppression

A resolution has to say *what was decided*, not merely that the row is closed:
a rejected false positive, a confirmed defect, an authorised exception and a
fixed defect have different consequences for future marking.  This revision adds
the disposition, the exact-source key that limits suppression to the same inputs,
and the corrected version a ``FIXED_DEFECT`` points at.

Revision ID: 0057_finding_dispositions
Revises: 0056_examination_records
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0057_finding_dispositions"
down_revision = "0056_examination_records"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "reconciliation_findings",
        sa.Column("disposition", sa.String(32), nullable=True),
    )
    op.add_column(
        "reconciliation_findings",
        sa.Column("suppression_key", sa.String(64), nullable=True),
    )
    op.add_column(
        "reconciliation_findings",
        sa.Column("corrected_scheme_version_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        "fk_reconciliation_corrected_scheme",
        "reconciliation_findings",
        "mark_scheme_versions",
        ["corrected_scheme_version_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_check_constraint(
        "disposition",
        "reconciliation_findings",
        "disposition IS NULL OR disposition IN "
        "('CONFIRMED_DEFECT','FALSE_POSITIVE','ACCEPTED_EXCEPTION','FIXED_DEFECT')",
    )
    op.create_index(
        "ix_reconciliation_suppression",
        "reconciliation_findings",
        ["tenant_id", "suppression_key"],
    )


def downgrade() -> None:
    op.drop_index("ix_reconciliation_suppression", table_name="reconciliation_findings")
    op.drop_constraint("disposition", "reconciliation_findings", type_="check")
    op.drop_constraint(
        "fk_reconciliation_corrected_scheme",
        "reconciliation_findings",
        type_="foreignkey",
    )
    op.drop_column("reconciliation_findings", "corrected_scheme_version_id")
    op.drop_column("reconciliation_findings", "suppression_key")
    op.drop_column("reconciliation_findings", "disposition")
