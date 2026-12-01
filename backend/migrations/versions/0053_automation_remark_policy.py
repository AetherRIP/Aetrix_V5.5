"""Add the automation re-marking policy.

A correction run is identified by the inputs it used: the submission's content,
the mark scheme version and the blueprint version.  Whether a changed input is
re-marked automatically is a per-assignment decision, so the policy is stored on
the assignment's automation row rather than assumed by the scheduler.

Revision ID: 0053_remark_policy
Revises: 0052_assignment_control
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0053_remark_policy"
down_revision = "0052_assignment_control"
branch_labels = None
depends_on = None

_POLICIES = "remark_policy IN ('NEW_ONLY','CHANGED','ALL_ELIGIBLE')"


def upgrade() -> None:
    op.add_column(
        "assignment_automation",
        sa.Column(
            "remark_policy",
            sa.String(length=24),
            nullable=False,
            server_default="NEW_ONLY",
        ),
    )
    op.create_check_constraint("remark_policy", "assignment_automation", _POLICIES)


def downgrade() -> None:
    op.drop_constraint("remark_policy", "assignment_automation", type_="check")
    op.drop_column("assignment_automation", "remark_policy")
