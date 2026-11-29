"""Read-only dump of the exam's blueprint structure and criteria provenance.

    sudo -n /opt/aetrix/current/.venv/bin/python /tmp/inspect_live_extraction.py <exam_id>
"""

from __future__ import annotations

import json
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
    exam_id = sys.argv[1]
    from app.core.config import get_settings

    url = get_settings().database.url
    engine = sa.create_engine(url.get_secret_value() if hasattr(url, "get_secret_value") else url)
    with engine.connect() as connection:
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
            print(
                f"v{row.version} {row.status} "
                f"total_marks={row.total_marks} questions={len(questions)}"
            )
            for question in questions:
                pages = {key: question.get(key) for key in question if "page" in key.lower()}
                print(
                    "   q",
                    question.get("question_id"),
                    "marks",
                    question.get("max_marks"),
                    pages,
                )
            for batch in (row.extraction_metadata or {}).get("batches") or []:
                print("   batch", json.dumps(batch)[:220])

        print("== criteria ==")
        for row in connection.execute(
            sa.text(
                "SELECT msv.version, sc.question_id, sc.code, sc.marks, sc.source_page, "
                "sc.blueprint_version_id "
                "FROM marking_criteria sc "
                "JOIN mark_scheme_versions msv ON msv.id = sc.scheme_version_id "
                "WHERE msv.mark_scheme_id IN (SELECT id FROM mark_schemes WHERE exam_id = :exam) "
                "ORDER BY sc.question_id, sc.ordinal"
            ),
            {"exam": exam_id},
        ):
            print(f"scheme v{row[0]} q{row[1]} {row[2]} {row[3]} mark(s) page={row[4]}")


if __name__ == "__main__":
    main()
