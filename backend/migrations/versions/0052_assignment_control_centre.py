"""0052: assignment lifecycle, automation policy and grade release

An assignment had no lifecycle.  Every row could be marked at any moment, and the
only way to stop work was to remove its scheme from the exam.  This revision adds
the four states the product promises — ``DRAFT``, ``PUBLISHED``, ``CLOSED``,
``ARCHIVED`` — the dates that explain them, and the result-release timestamp that
separates "correction finished" from "grades are visible".

Existing rows are classified ``PUBLISHED``: they are already used for marking,
and a migration that called them drafts would silently stop production work.
Their ``published_at`` is left NULL on purpose.  The date was never recorded, so
the read side reports it as unrecorded instead of inventing one.

``assignment_automation`` holds one policy row per assignment.  It is the only
place the reconciliation schedule lives, so the worker's sweep and the teacher's
screen cannot disagree about whether an assignment is automated.

Revision ID: 0052_assignment_control
Revises: 0051_rls_extraction_operations
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0052_assignment_control"
down_revision = "0051_rls_extraction_operations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "assignments",
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            server_default="PUBLISHED",
        ),
    )
    op.add_column("assignments", sa.Column("instructions", sa.Text(), nullable=True))
    op.add_column(
        "assignments",
        sa.Column("due_date", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "assignments",
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "assignments",
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "assignments",
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "assignments",
        sa.Column("results_released_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        "status",
        "assignments",
        "status IN ('DRAFT','PUBLISHED','CLOSED','ARCHIVED')",
    )
    # The class page asks for one course's assignments in lifecycle order; the
    # list endpoint filters on status.  Both are answered by this index.
    op.create_index(
        "ix_assignments_scope",
        "assignments",
        ["tenant_id", "course_id", "status"],
    )

    op.create_table(
        "assignment_automation",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.Uuid(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "assignment_id",
            sa.Uuid(),
            sa.ForeignKey("assignments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        # Queue an eligible new submission as soon as it is registered and its
        # document is stored.  Off by default: automation spends provider
        # requests, so it is an explicit decision about one assignment.
        sa.Column(
            "event_driven", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        # Minutes between reconciliation sweeps.  0 means no schedule.  The set is
        # closed so the worker's sweep and the screen offer the same choices.
        sa.Column(
            "schedule_minutes", sa.Integer(), nullable=False, server_default="0"
        ),
        sa.Column("paused_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "paused_by",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("last_check_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_check_trigger", sa.String(length=20), nullable=True),
        sa.Column("last_check_outcome", sa.String(length=20), nullable=True),
        sa.Column("last_check_eligible", sa.Integer(), nullable=True),
        sa.Column("last_check_queued", sa.Integer(), nullable=True),
        sa.Column("last_check_existing", sa.Integer(), nullable=True),
        sa.Column("last_check_detail", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("assignment_id", name="uq_assignment_automation"),
        sa.CheckConstraint(
            "schedule_minutes IN (0, 15, 30, 60, 360, 1440)", name="schedule_choices"
        ),
        sa.CheckConstraint(
            "last_check_outcome IS NULL OR "
            "last_check_outcome IN ('OK','SKIPPED','FAILED')",
            name="last_check_outcome",
        ),
    )
    op.create_index(
        "ix_assignment_automation_due",
        "assignment_automation",
        ["schedule_minutes", "last_check_at"],
    )

    # Supabase exposes every ``public`` table through PostgREST.  A new table with
    # RLS disabled would be readable by a browser session, bypassing the API's
    # tenant checks.  Follow the schema-wide lockdown: no Data API grants, RLS on
    # with no policy, so only the engine's own role touches the rows.
    bind = op.get_bind()
    roles = bind.exec_driver_sql(
        "SELECT rolname FROM pg_roles WHERE rolname IN ('anon','authenticated')"
    ).fetchall()
    if len(roles) == 2:
        op.execute(
            'REVOKE ALL ON TABLE public."assignment_automation" FROM anon, authenticated'
        )
    op.execute('ALTER TABLE public."assignment_automation" ENABLE ROW LEVEL SECURITY')


def downgrade() -> None:
    op.execute('ALTER TABLE public."assignment_automation" DISABLE ROW LEVEL SECURITY')
    op.drop_index("ix_assignment_automation_due", table_name="assignment_automation")
    op.drop_table("assignment_automation")
    op.drop_index("ix_assignments_scope", table_name="assignments")
    op.drop_constraint("status", "assignments", type_="check")
    for column in (
        "results_released_at",
        "archived_at",
        "closed_at",
        "published_at",
        "due_date",
        "instructions",
        "status",
    ):
        op.drop_column("assignments", column)
