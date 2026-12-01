"""0051: close the row-level-security gap on four public tables

Four tables were created without the lockdown every other table in this schema
carries: ``correction_operations`` and the three durable extraction tables.  In
Supabase every table in ``public`` is reachable through PostgREST, and the
project's default privileges grant ``anon`` and ``authenticated`` full access,
so a table with RLS disabled and privileges intact can be read (and written)
directly by a browser session — bypassing every tenant check the API makes.

``tests/integration/test_rls_guard.py`` is what found this: it asserts that
every table in ``public`` has RLS enabled, and it named these four.

This revision follows the established pattern (see 0005/0037): revoke the Data
API grants, then enable RLS with no policy, so only the engine's own role can
touch the rows.  It is additive — no row is rewritten, no column changes.

It revises ``0050_correction_operations`` so the table that revision creates
(``correction_operations``, the durable request budget) is locked down in the
same upgrade rather than staying open until someone notices.

Revision ID: 0051_rls_extraction_operations
Revises: 0050_correction_operations
"""

from __future__ import annotations

from alembic import op

revision = "0051_rls_extraction_operations"
down_revision = "0050_correction_operations"
branch_labels = None
depends_on = None

#: The tables this revision locks down, newest first so a downgrade reverses the
#: upgrade order.
_TABLES = (
    "extraction_job_events",
    "extraction_batches",
    "extraction_jobs",
    "correction_operations",
)


def _roles_exist() -> bool:
    """Whether the Supabase Data API roles are present in this database.

    A bare PostgreSQL cluster (a disposable test database) does not define
    them, and ``REVOKE ... FROM anon`` fails there.  Supabase always does, and
    that is the only place the grant matters, so the revoke is skipped where the
    roles cannot exist rather than failing the migration.
    """

    bind = op.get_bind()
    for role in ("anon", "authenticated"):
        found = bind.exec_driver_sql(
            "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
        ).first()
        if found is None:
            return False
    return True


def upgrade() -> None:
    if _roles_exist():
        for table in _TABLES:
            op.execute(f'REVOKE ALL ON TABLE public."{table}" FROM anon, authenticated')
    for table in _TABLES:
        op.execute(f'ALTER TABLE public."{table}" ENABLE ROW LEVEL SECURITY')


def downgrade() -> None:
    # Disabling RLS re-opens the Data API, so the grants are intentionally not
    # restored: a downgrade returns the schema to its previous shape without
    # handing browser sessions the rows this revision protected.
    for table in reversed(_TABLES):
        op.execute(f'ALTER TABLE public."{table}" DISABLE ROW LEVEL SECURITY')
