"""0049: give the extraction tables their timestamp defaults

``TimestampMixin`` declares ``created_at``/``updated_at`` as NOT NULL with a
``now()`` **server** default.  Revision 0048 created those columns without one,
so the first real insert failed with a NOT NULL violation instead of being
timed by the database — the failure the live website produced, not a test.

This revision restores the shared column contract on all three extraction
tables.  It is additive: no row is rewritten and no column is dropped, and the
default is what every other table in this schema already has.

Revision ID: 0049_extraction_time_defaults
Revises: 0048_extraction_jobs
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0049_extraction_time_defaults"
down_revision = "0048_extraction_jobs"
branch_labels = None
depends_on = None

_TABLES = ("extraction_jobs", "extraction_batches", "extraction_job_events")


def upgrade() -> None:
    for table in _TABLES:
        op.alter_column(
            table,
            "created_at",
            existing_type=sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            existing_nullable=False,
        )
    op.alter_column(
        "extraction_jobs",
        "updated_at",
        existing_type=sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
        existing_nullable=False,
    )


def downgrade() -> None:
    op.alter_column(
        "extraction_jobs",
        "updated_at",
        existing_type=sa.DateTime(timezone=True),
        server_default=None,
        existing_nullable=False,
    )
    for table in _TABLES:
        op.alter_column(
            table,
            "created_at",
            existing_type=sa.DateTime(timezone=True),
            server_default=None,
            existing_nullable=False,
        )
