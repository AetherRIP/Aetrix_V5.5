"""0047: page-anchored criterion adjudication

Awarding a mark and establishing that the page satisfies its criterion are
different facts.  The engine can now record the second one: a separate,
rubric-aware stage reads the **original page image** and returns a verdict per
mark point.

Two schema changes are needed, both additive:

* ``verification_results.kind`` accepts ``CRITERION`` — one record per question,
  carrying each mark point's observation, interpretation and verdict inside its
  detail;
* ``verification_results.status`` accepts ``NOT_RUN`` — the honest state of a
  criterion the stage did not adjudicate.  A ``NOT_RUN`` verdict must never be
  stored as ``PASS`` or omitted, so the vocabulary has to contain it.

``correction_jobs.criterion_adjudication_status`` records whether verification
was **required** for that paper when it was marked.  Approval reads the stored
fact, not the deployment's current configuration, so changing a setting later
cannot retroactively un-require verification for a paper that needed it, nor
require it of a paper marked before this revision.

No award, approval, review decision or existing verdict is touched.  Downgrade
refuses while ``CRITERION`` rows exist, exactly as revision 0036 does for
``EVIDENCE``: derived evidence is archived deliberately, never deleted to satisfy
an older constraint.

Revision ID: 0047_criterion_adjudication
Revises: 0046_platform_settings
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0047_criterion_adjudication"
down_revision = "0046_platform_settings"
branch_labels = None
depends_on = None

_KINDS_WITH_CRITERION = (
    "('MATHEMATICAL','INTEGRITY','DOUBLE_CHECK','SCHEME_MATHEMATICAL',"
    "'TRANSCRIPTION','EVIDENCE','CRITERION')"
)
_KINDS_PREVIOUS = (
    "('MATHEMATICAL','INTEGRITY','DOUBLE_CHECK','SCHEME_MATHEMATICAL',"
    "'TRANSCRIPTION','EVIDENCE')"
)
_STATUSES_WITH_NOT_RUN = (
    "('EQUIVALENT','DIFFERENT','UNKNOWN','PASS','FAIL','REVIEW_REQUIRED',"
    "'AGREES','DISAGREES','UNVERIFIABLE','SKIPPED','DIFFERS','ABSENT','NOT_RUN')"
)
_STATUSES_PREVIOUS = (
    "('EQUIVALENT','DIFFERENT','UNKNOWN','PASS','FAIL','REVIEW_REQUIRED',"
    "'AGREES','DISAGREES','UNVERIFIABLE','SKIPPED','DIFFERS','ABSENT')"
)
_ADJUDICATION_STATUSES = "('NOT_REQUIRED','REQUIRED')"


def upgrade() -> None:
    op.add_column(
        "correction_jobs",
        sa.Column("criterion_adjudication_status", sa.String(20), nullable=True),
    )
    op.create_check_constraint(
        op.f("ck_correction_jobs_criterion_adjudication_status"),
        "correction_jobs",
        "criterion_adjudication_status IS NULL OR "
        f"criterion_adjudication_status IN {_ADJUDICATION_STATUSES}",
    )

    op.drop_constraint(
        op.f("ck_verification_results_kind"), "verification_results", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_verification_results_kind"),
        "verification_results",
        f"kind IN {_KINDS_WITH_CRITERION}",
    )
    op.drop_constraint(
        op.f("ck_verification_results_status"), "verification_results", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_verification_results_status"),
        "verification_results",
        f"status IN {_STATUSES_WITH_NOT_RUN}",
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM verification_results WHERE kind = 'CRITERION'
            ) THEN
                RAISE EXCEPTION
                    'Cannot downgrade 0047: criterion adjudication rows exist. '
                    'Archive them deliberately first.';
            END IF;
        END
        $$;
        """
    )
    op.drop_constraint(
        op.f("ck_verification_results_status"), "verification_results", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_verification_results_status"),
        "verification_results",
        f"status IN {_STATUSES_PREVIOUS}",
    )
    op.drop_constraint(
        op.f("ck_verification_results_kind"), "verification_results", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_verification_results_kind"),
        "verification_results",
        f"kind IN {_KINDS_PREVIOUS}",
    )
    op.drop_constraint(
        op.f("ck_correction_jobs_criterion_adjudication_status"),
        "correction_jobs",
        type_="check",
    )
    op.drop_column("correction_jobs", "criterion_adjudication_status")
