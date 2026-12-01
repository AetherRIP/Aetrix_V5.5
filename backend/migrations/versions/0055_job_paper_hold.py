"""Record a paper-level hold separately from question-level review flags.

A correction job can have accepted decisions *and* a reason the result as a whole
must not be released, for example an ambiguous page mapping.  Holding the paper
used to be expressed by flagging every question for review, which erased the
accepted decisions from the result and sent an entire paper to a person.  These
columns keep the two facts apart: the rows say what was decided, and the job says
whether the paper may be released.

Rows that predate the columns stay NULL, which means "no paper hold".

Revision ID: 0055_job_paper_hold
Revises: 0054_job_input_hash
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0055_job_paper_hold"
down_revision = "0054_job_input_hash"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "correction_jobs",
        sa.Column("paper_hold", sa.String(length=40), nullable=True),
    )
    op.add_column(
        "correction_jobs",
        sa.Column("paper_hold_reason", sa.Text(), nullable=True),
    )
    op.create_check_constraint(
        "paper_hold",
        "correction_jobs",
        "paper_hold IS NULL OR paper_hold IN ('PAGE_COVERAGE')",
    )


def downgrade() -> None:
    # The naming convention renders ``paper_hold`` as
    # ``ck_correction_jobs_paper_hold``; passing that rendered name back through
    # the convention would prefix it twice and drop nothing.  The upgrade and the
    # downgrade therefore both name the constraint the way the model does.
    op.drop_constraint("paper_hold", "correction_jobs", type_="check")
    op.drop_column("correction_jobs", "paper_hold_reason")
    op.drop_column("correction_jobs", "paper_hold")
