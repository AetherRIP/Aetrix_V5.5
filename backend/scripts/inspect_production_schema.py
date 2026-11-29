"""Read-only report of the production database's revision and a few columns.

Run on the VM against the release's environment; it issues SELECTs only, so it
is safe to run against production while the API is serving.

    sudo -n bash -c 'set -a; . /opt/aetrix/shared/.env; set +a; \
        cd /opt/aetrix/current && .venv/bin/python /tmp/inspect_production_schema.py'
"""

from __future__ import annotations

import sqlalchemy as sa
from app.core.config import get_settings


def main() -> None:
    url = get_settings().database.url
    engine = sa.create_engine(url.get_secret_value() if hasattr(url, "get_secret_value") else url)
    with engine.connect() as connection:
        revision = connection.execute(
            sa.text("SELECT version_num FROM alembic_version")
        ).scalar()
        print("db_revision:", revision)

        columns = {
            row[0]
            for row in connection.execute(
                sa.text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'correction_jobs'"
                )
            )
        }
        print("correction_jobs_columns:", len(columns))
        for name in (
            "criterion_adjudication_status",
            "marking_mode",
            "requested_engine_name",
        ):
            print(f"has_{name}:", name in columns)

        for row in connection.execute(
            sa.text(
                "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) "
                "FROM pg_constraint "
                "WHERE conname IN ('ck_verification_results_kind', "
                "'ck_verification_results_status', "
                "'ck_correction_jobs_criterion_adjudication_status') "
                "ORDER BY 1, 2"
            )
        ):
            print("constraint:", row[0], row[1], "=>", row[2])


if __name__ == "__main__":
    main()
