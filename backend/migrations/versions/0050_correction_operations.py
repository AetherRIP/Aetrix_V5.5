"""0050: durable per-operation request budgets

The marking ceiling and the verification allowance were enforced per worker
call, so a reclaimed job (or a second worker delivery) started a fresh count.
This table is the durable unit: one row per job and kind, with the authorised
maximum written once and every request reserved against it atomically.

Revision ID: 0050_correction_operations
Revises: 0049_extraction_time_defaults
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0050_correction_operations"
down_revision = "0049_extraction_time_defaults"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "correction_operations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.Uuid(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("correction_jobs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("operation_number", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("attempt_number", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("max_requests", sa.Integer(), nullable=False),
        sa.Column(
            "reserved_requests", sa.Integer(), nullable=False, server_default="0"
        ),
        sa.Column(
            "completed_requests", sa.Integer(), nullable=False, server_default="0"
        ),
        sa.Column("failed_requests", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "transient_retries_used", sa.Integer(), nullable=False, server_default="0"
        ),
        sa.Column("models_attempted", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("pools", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="OPEN"),
        sa.Column(
            "previous_operation_id",
            sa.Uuid(),
            sa.ForeignKey("correction_operations.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "opened_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.UniqueConstraint(
            "job_id", "kind", "operation_number", name="uq_correction_operation"
        ),
        sa.CheckConstraint("kind IN ('MARKING','VERIFICATION')", name="kind"),
        sa.CheckConstraint(
            "status IN ('OPEN','CLOSED','EXHAUSTED')", name="status"
        ),
        sa.CheckConstraint("max_requests >= 1", name="max_requests_positive"),
        sa.CheckConstraint("reserved_requests >= 0", name="reserved_non_negative"),
    )
    op.create_index(
        "ix_correction_operations_job",
        "correction_operations",
        ["job_id", "kind"],
    )
    # Supabase exposes every ``public`` table through PostgREST, so a new table
    # with RLS disabled is readable by a browser session.  The lockdown is the
    # one every other table in this schema carries: no Data API grants, RLS on
    # with no policy, so only the engine's own role can touch the rows.
    bind = op.get_bind()
    roles = bind.exec_driver_sql(
        "SELECT rolname FROM pg_roles WHERE rolname IN ('anon','authenticated')"
    ).fetchall()
    if len(roles) == 2:
        op.execute(
            'REVOKE ALL ON TABLE public."correction_operations" '
            "FROM anon, authenticated"
        )
    op.execute('ALTER TABLE public."correction_operations" ENABLE ROW LEVEL SECURITY')


def downgrade() -> None:
    op.drop_index("ix_correction_operations_job", table_name="correction_operations")
    op.drop_table("correction_operations")
