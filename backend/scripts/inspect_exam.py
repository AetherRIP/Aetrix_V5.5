"""Read-only view of an assignment's exam: blueprints, schemes and criteria.

    sudo -n /opt/aetrix/current/.venv/bin/python /tmp/inspect_exam.py <assignment_id>
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import sqlalchemy as sa

ENV_FILE = Path("/opt/aetrix/shared/.env")


def load_environment() -> None:
    for raw in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip().rstrip("\r")
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


def main() -> None:
    load_environment()
    assignment_id = sys.argv[1]
    from app.core.config import get_settings

    url = get_settings().database.url
    engine = sa.create_engine(url.get_secret_value() if hasattr(url, "get_secret_value") else url)
    with engine.connect() as connection:
        exam_id = connection.execute(
            sa.text("SELECT exam_id FROM assignments WHERE id = :id"), {"id": assignment_id}
        ).scalar()
        print("exam:", exam_id)

        print("== blueprint versions ==")
        for row in connection.execute(
            sa.text(
                "SELECT version, status, total_marks, structure, extraction_metadata "
                "FROM exam_blueprint_versions WHERE exam_id = :exam ORDER BY version"
            ),
            {"exam": exam_id},
        ):
            structure = row.structure or {}
            questions = structure.get("questions") or []
            batches = (row.extraction_metadata or {}).get("batches") or []
            print(
                f"v{row.version} {row.status} total_marks={row.total_marks} "
                f"questions={len(questions)} ids={[q.get('question_id') for q in questions]}"
            )
            for batch in batches:
                print(
                    "  batch",
                    batch.get("number"),
                    batch.get("page_start"),
                    batch.get("page_end"),
                    batch.get("state"),
                    batch.get("model"),
                    batch.get("latency_ms"),
                    batch.get("pool_id"),
                )

        print("== mark scheme versions ==")
        for row in connection.execute(
            sa.text(
                "SELECT id, version, status, source, created_at, criteria_blueprint_version_id "
                "FROM mark_scheme_versions WHERE mark_scheme_id IN "
                "(SELECT id FROM mark_schemes WHERE exam_id = :exam) ORDER BY created_at"
            ),
            {"exam": exam_id},
        ):
            created = f"{row.created_at:%Y-%m-%d %H:%M}"
            print(f"v{row.version} {row.status} {row.source} {created} id={row.id}")

        print("== criteria counts ==")
        for row in connection.execute(
            sa.text(
                "SELECT msv.version, msv.status, count(sc.id), coalesce(sum(sc.marks), 0) "
                "FROM mark_scheme_versions msv LEFT JOIN scheme_criteria sc "
                "ON sc.scheme_version_id = msv.id "
                "WHERE msv.mark_scheme_id IN (SELECT id FROM mark_schemes WHERE exam_id = :exam) "
                "GROUP BY msv.version, msv.status ORDER BY msv.version"
            ),
            {"exam": exam_id},
        ):
            print(f"v{row[0]} {row[1]} criteria={row[2]} marks={row[3]}")


if __name__ == "__main__":
    main()
