"""0056: persist examination records and widen the paper-hold vocabulary

Three additions, all additive:

``reconciliation_findings``
    The durable record of a disagreement between a question paper and its mark
    scheme.  It was previously computed nowhere in the live pipeline; when it is
    computed, a reviewer has to be able to see the finding, its scope and its
    resolution, after the job that observed it has finished.

``correction_jobs.paper_hold``
    The check constraint allowed only ``PAGE_COVERAGE``.  Two further hold
    reasons are real: ``IMAGE_BUDGET`` (no page image of the script could be
    sent at a legible size — a document-wide refusal, not a per-question one)
    and ``SCHEME_RECONCILIATION`` (the paper and the scheme do not describe the
    same examination).  Widening the constraint is the supported way to record
    them; writing an unlisted value would make the database lie about what it
    accepts.

``verification_results.kind``
    The independent solution, the scheme audit and the marking-policy result are
    three distinct records.  They are separate kinds on purpose: the mission
    requires the solution to be stored before the comparison that is allowed to
    see the scheme's answer, and a policy outcome must not be mistaken for a
    mathematical verdict.

Every row that predates this revision keeps its data.  The constraint changes
are drop-and-recreate on the same columns, so no row is rewritten.

Revision ID: 0056_examination_records
Revises: 0055_job_paper_hold
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0056_examination_records"
down_revision = "0055_job_paper_hold"
branch_labels = None
depends_on = None

#: The paper-level hold reasons, kept in one place so the upgrade and the
#: downgrade cannot drift apart.
_PAPER_HOLD_UP = (
    "paper_hold IS NULL OR paper_hold IN "
    "('PAGE_COVERAGE','IMAGE_BUDGET','SCHEME_RECONCILIATION')"
)
_PAPER_HOLD_DOWN = "paper_hold IS NULL OR paper_hold IN ('PAGE_COVERAGE')"

_VERIFICATION_KIND_UP = (
    "kind IN ('MATHEMATICAL','INTEGRITY','DOUBLE_CHECK',"
    "'SCHEME_MATHEMATICAL','TRANSCRIPTION','EVIDENCE','CRITERION',"
    "'INDEPENDENT_MATH','SCHEME_AUDIT','MARKING_POLICY')"
)
_VERIFICATION_KIND_DOWN = (
    "kind IN ('MATHEMATICAL','INTEGRITY','DOUBLE_CHECK',"
    "'SCHEME_MATHEMATICAL','TRANSCRIPTION','EVIDENCE','CRITERION')"
)


def _roles_exist() -> bool:
    """Whether the Supabase Data API roles are present in this database."""

    bind = op.get_bind()
    for role in ("anon", "authenticated"):
        found = bind.exec_driver_sql(
            "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
        ).first()
        if found is None:
            return False
    return True


def upgrade() -> None:
    op.drop_constraint("paper_hold", "correction_jobs", type_="check")
    op.create_check_constraint("paper_hold", "correction_jobs", _PAPER_HOLD_UP)

    op.drop_constraint("kind", "verification_results", type_="check")
    op.create_check_constraint("kind", "verification_results", _VERIFICATION_KIND_UP)

    op.create_table(
        "reconciliation_findings",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.Uuid(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "scheme_version_id",
            sa.Uuid(),
            sa.ForeignKey("mark_scheme_versions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "blueprint_version_id",
            sa.Uuid(),
            sa.ForeignKey("exam_blueprint_versions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "first_job_id",
            sa.Uuid(),
            sa.ForeignKey("correction_jobs.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "last_job_id",
            sa.Uuid(),
            sa.ForeignKey("correction_jobs.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "subject", sa.String(length=40), nullable=False, server_default=""
        ),
        sa.Column("question_id", sa.String(length=40), nullable=True),
        sa.Column("code", sa.String(length=60), nullable=False),
        sa.Column(
            "scope", sa.String(length=20), nullable=False, server_default="PAPER"
        ),
        sa.Column(
            "severity", sa.String(length=20), nullable=False, server_default="WARNING"
        ),
        sa.Column("blocking", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), nullable=True),
        sa.Column(
            "pages", sa.JSON(), nullable=False, server_default=sa.text("'[]'::json")
        ),
        sa.Column(
            "detail", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")
        ),
        sa.Column("alignment_confidence", sa.Float(), nullable=True),
        sa.Column(
            "observed_count", sa.Integer(), nullable=False, server_default="1"
        ),
        sa.Column(
            "resolution_status",
            sa.String(length=20),
            nullable=False,
            server_default="OPEN",
        ),
        sa.Column(
            "resolved_by",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolution_note", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "scheme_version_id",
            "blueprint_version_id",
            "subject",
            "code",
            name="uq_reconciliation_identity",
        ),
        sa.CheckConstraint(
            "scope IN ('PAPER','QUESTION','DOCUMENT')", name="scope"
        ),
        sa.CheckConstraint(
            "severity IN ('BLOCKING','WARNING','INFO')", name="severity"
        ),
        sa.CheckConstraint(
            "resolution_status IN ('OPEN','RESOLVED','ACCEPTED_RISK','SUPERSEDED')",
            name="resolution_status",
        ),
    )
    op.create_index(
        "ix_reconciliation_findings_tenant_id",
        "reconciliation_findings",
        ["tenant_id"],
    )
    op.create_index(
        "ix_reconciliation_scheme",
        "reconciliation_findings",
        ["tenant_id", "scheme_version_id"],
    )
    op.create_index(
        "ix_reconciliation_job",
        "reconciliation_findings",
        ["last_job_id"],
    )

    # The table holds findings about student papers and their schemes.  Like
    # every other table in ``public`` it is closed to the Data API roles: the
    # engine reads it through its own connection, and a browser session must
    # never reach another workspace's findings.
    if _roles_exist():
        op.execute(
            'REVOKE ALL ON TABLE public."reconciliation_findings" '
            "FROM anon, authenticated"
        )
    op.execute('ALTER TABLE public."reconciliation_findings" ENABLE ROW LEVEL SECURITY')


def downgrade() -> None:
    op.execute(
        'ALTER TABLE public."reconciliation_findings" DISABLE ROW LEVEL SECURITY'
    )
    op.drop_index("ix_reconciliation_job", table_name="reconciliation_findings")
    op.drop_index("ix_reconciliation_scheme", table_name="reconciliation_findings")
    op.drop_index(
        "ix_reconciliation_findings_tenant_id", table_name="reconciliation_findings"
    )
    op.drop_table("reconciliation_findings")

    # A row that records a hold this revision introduced cannot survive the
    # narrower vocabulary.  It is cleared rather than deleted: the job keeps its
    # result, and the reason it was held becomes NULL, which means "no hold".
    op.execute(
        "UPDATE correction_jobs SET paper_hold = NULL, paper_hold_reason = NULL "
        "WHERE paper_hold IN ('IMAGE_BUDGET','SCHEME_RECONCILIATION')"
    )
    op.drop_constraint("kind", "verification_results", type_="check")
    op.create_check_constraint("kind", "verification_results", _VERIFICATION_KIND_DOWN)

    # Verdicts of the new kinds cannot satisfy the narrower constraint either.
    op.execute(
        "DELETE FROM verification_results WHERE kind IN "
        "('INDEPENDENT_MATH','SCHEME_AUDIT','MARKING_POLICY')"
    )
    op.drop_constraint("paper_hold", "correction_jobs", type_="check")
    op.create_check_constraint("paper_hold", "correction_jobs", _PAPER_HOLD_DOWN)
