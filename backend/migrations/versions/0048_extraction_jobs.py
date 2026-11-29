"""0048: durable, resumable scheme-extraction jobs

Extraction used to run inside the request that asked for it.  A long criteria
transcription could outlive the browser's HTTP timeout: the server committed the
result and the screen said the engine was unreachable, and a second attempt paid
for the same pages again.

Two additive tables and one log table fix that without touching any existing
row:

* ``extraction_jobs`` — the request, its stage, its lease and its outcome;
* ``extraction_batches`` — one row per provider request, carrying the pages it
  reads and, once it succeeds, the parsed reply itself.  A resumed job reuses
  those rows instead of paying for the same pages twice;
* ``extraction_job_events`` — an append-only transition log.

Nothing is altered or dropped: blueprints, schemes, criteria, correction jobs and
their results are untouched, and the downgrade only removes tables this revision
created (with no foreign key from existing tables pointing at them).

Revision ID: 0048_extraction_jobs
Revises: 0047_criterion_adjudication
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0048_extraction_jobs"
down_revision = "0047_criterion_adjudication"
branch_labels = None
depends_on = None

_JOB_STATES = (
    "('QUEUED','VALIDATING','PLANNING','RUNNING','MERGING',"
    "'VALIDATING_RESULT','SUCCEEDED','FAILED','CANCELLED','RETRY_WAIT')"
)
_BATCH_STATES = "('PENDING','RUNNING','SUCCEEDED','FAILED')"


def upgrade() -> None:
    op.create_table(
        "extraction_jobs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("exam_id", sa.Uuid(), nullable=False),
        sa.Column("scheme_version_id", sa.Uuid(), nullable=False),
        sa.Column("blueprint_version_id", sa.Uuid(), nullable=True),
        sa.Column("extraction_type", sa.String(length=20), nullable=False),
        sa.Column("state", sa.String(length=30), nullable=False),
        sa.Column("progress", sa.Float(), nullable=False),
        sa.Column("source_document_id", sa.Uuid(), nullable=True),
        sa.Column("source_document_hash", sa.String(length=64), nullable=True),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=200), nullable=False),
        sa.Column("prompt_id", sa.String(length=80), nullable=True),
        sa.Column("prompt_version", sa.Integer(), nullable=True),
        sa.Column("prompt_hash", sa.String(length=64), nullable=True),
        sa.Column("model", sa.String(length=120), nullable=True),
        sa.Column("plan", sa.JSON(), nullable=False),
        sa.Column("batch_count", sa.Integer(), nullable=False),
        sa.Column("completed_batches", sa.Integer(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column("error_code", sa.String(length=80), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("failure_class", sa.String(length=40), nullable=True),
        sa.Column("retryable", sa.Boolean(), nullable=True),
        sa.Column("lease_owner", sa.String(length=120), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retry_after", sa.DateTime(timezone=True), nullable=True),
        sa.Column("result_blueprint_version_id", sa.Uuid(), nullable=True),
        sa.Column("result_summary", sa.JSON(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["exam_id"], ["exams.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["scheme_version_id"], ["mark_scheme_versions.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["blueprint_version_id"], ["exam_blueprint_versions.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["result_blueprint_version_id"],
            ["exam_blueprint_versions.id"],
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(f"state IN {_JOB_STATES}", name="state"),
        sa.CheckConstraint(
            "extraction_type IN ('BLUEPRINT','CRITERIA')", name="extraction_type"
        ),
        sa.CheckConstraint("progress >= 0.0 AND progress <= 1.0", name="progress_range"),
        sa.CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        sa.UniqueConstraint(
            "tenant_id", "idempotency_key", name="uq_extraction_job_idempotency"
        ),
    )
    op.create_index(
        "ix_extraction_jobs_state_created", "extraction_jobs", ["state", "created_at"]
    )
    op.create_index(
        "ix_extraction_jobs_lease", "extraction_jobs", ["lease_expires_at"]
    )
    op.create_index("ix_extraction_jobs_exam", "extraction_jobs", ["exam_id", "created_at"])
    op.create_index(
        "ix_extraction_jobs_scheme", "extraction_jobs", ["scheme_version_id"]
    )

    op.create_table(
        "extraction_batches",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("batch_number", sa.Integer(), nullable=False),
        sa.Column("first_page", sa.Integer(), nullable=False),
        sa.Column("last_page", sa.Integer(), nullable=False),
        sa.Column("page_indexes", sa.JSON(), nullable=False),
        sa.Column("image_only_pages", sa.JSON(), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("state", sa.String(length=20), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("prompt_version", sa.Integer(), nullable=True),
        sa.Column("prompt_hash", sa.String(length=64), nullable=True),
        sa.Column("model", sa.String(length=120), nullable=True),
        sa.Column("pool_id", sa.String(length=80), nullable=True),
        sa.Column("provider_request_id", sa.String(length=120), nullable=True),
        sa.Column("usage_id", sa.Uuid(), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("validation_status", sa.String(length=20), nullable=True),
        sa.Column("error_code", sa.String(length=80), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("lease_owner", sa.String(length=120), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["job_id"], ["extraction_jobs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(f"state IN {_BATCH_STATES}", name="state"),
        sa.CheckConstraint("batch_number >= 1", name="batch_number_positive"),
        sa.CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        sa.UniqueConstraint("job_id", "batch_number", name="uq_extraction_batch_number"),
    )
    op.create_index(
        "ix_extraction_batches_job", "extraction_batches", ["job_id", "batch_number"]
    )
    op.create_index(
        "ix_extraction_batches_state", "extraction_batches", ["job_id", "state"]
    )

    op.create_table(
        "extraction_job_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("from_state", sa.String(length=30), nullable=True),
        sa.Column("to_state", sa.String(length=30), nullable=False),
        sa.Column("detail", sa.JSON(), nullable=False),
        sa.Column("actor", sa.String(length=120), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["job_id"], ["extraction_jobs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_extraction_job_events_job", "extraction_job_events", ["job_id", "created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_extraction_job_events_job", table_name="extraction_job_events")
    op.drop_table("extraction_job_events")
    op.drop_index("ix_extraction_batches_state", table_name="extraction_batches")
    op.drop_index("ix_extraction_batches_job", table_name="extraction_batches")
    op.drop_table("extraction_batches")
    op.drop_index("ix_extraction_jobs_scheme", table_name="extraction_jobs")
    op.drop_index("ix_extraction_jobs_exam", table_name="extraction_jobs")
    op.drop_index("ix_extraction_jobs_lease", table_name="extraction_jobs")
    op.drop_index("ix_extraction_jobs_state_created", table_name="extraction_jobs")
    op.drop_table("extraction_jobs")
