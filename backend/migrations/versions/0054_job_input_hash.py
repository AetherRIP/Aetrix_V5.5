"""Record the inputs a correction run was created for.

``submission_hash`` is rewritten by the engine from the ingested documents, so it
describes what was marked rather than what was requested; a re-mark decision needs
the latter.  This column is written once, at creation, and never changed.  Rows
that predate it stay NULL, which callers must read as "unknown" and treat as
unchanged so history is never re-marked on a guess.

Revision ID: 0054_job_input_hash
Revises: 0053_remark_policy
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0054_job_input_hash"
down_revision = "0053_remark_policy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "correction_jobs",
        sa.Column("input_content_hash", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("correction_jobs", "input_content_hash")
