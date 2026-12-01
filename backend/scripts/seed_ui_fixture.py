"""Seed a disposable engine database for the real-engine reviewer tests.

This is development tooling, not a production path: it creates a database named
``aetrix_ui``, migrates it, and writes one workspace with three roles (owner,
reviewer, viewer), a second workspace with an owner who must not see the first,
two scheme versions and six findings.  Every identity is a plain HS256 subject
that the API verifies with the secret printed into the seed file.

Run it, then start the API against the same database and pass the seed file to
Playwright as ``FINDINGS_LIVE_SEED``.  Nothing here touches a production database
or a provider.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import jwt
import psycopg
from app.core.ids import content_hash, utcnow
from app.correction import resolutions
from app.correction.scheme_criteria import criteria_rules_hash
from app.db.models import (
    Exam,
    ExamBlueprintVersion,
    MarkingCriterion,
    MarkScheme,
    MarkSchemeVersion,
    ReconciliationFindingRecord,
    Tenant,
    User,
)
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ADMIN_DSN = "postgresql://postgres@127.0.0.1:5432/postgres"
NAME = "aetrix_ui"
DSN = f"postgresql+psycopg://postgres@127.0.0.1:5432/{NAME}"

STRUCTURE = {
    "paper_code": "UI-01",
    "questions": [
        {"question_id": str(number), "label": f"Question {number}", "max_marks": 5,
         "answer_type": "numeric", "subquestions": []}
        for number in range(1, 7)
    ],
    "total_marks": 30,
    "notes": [],
}

FINDINGS = [
    ("1", "SCHEME_CRITERION_ABSENT", "BLOCKING", True,
     "The approved criteria record 2 A1 mark points for question 1, but the scheme prints 1.",
     {"outcome": "CONFIRMED_DISCREPANCY", "criterion": "A1", "printed": 1,
      "approved": 2, "source_quotes": ["A1 cao x = 5"]}),
    ("2", "SCHEME_FOLLOW_THROUGH_MISSING", "WARNING", False,
     "The scheme marks A1 as follow-through for question 2, but the approved row states no rule.",
     {"outcome": "POSSIBLE_DISCREPANCY", "criterion": "A1"}),
    ("3", "SCHEME_ALTERNATIVE_MISSING", "WARNING", False,
     "The scheme accepts a second answer for question 3 that the approved row does not list.",
     {"outcome": "CONFIRMED_DISCREPANCY", "criterion": "A1"}),
    ("4", "SCHEME_UNIT_MISSING", "WARNING", False,
     "The scheme requires a unit for question 4 that the approved row does not state.",
     {"outcome": "CONFIRMED_DISCREPANCY", "criterion": "A1"}),
    ("5", "SCHEME_TOLERANCE_MISSING", "WARNING", False,
     "The scheme prints a tolerance for question 5 that the approved row does not carry.",
     {"outcome": "POSSIBLE_DISCREPANCY", "criterion": "A1"}),
    ("6", "SCHEME_CAO_MISSING", "INFO", False,
     "The scheme marks question 6 cao, but the approved row states no correct-answer rule.",
     {"outcome": "POSSIBLE_DISCREPANCY", "criterion": "A1"}),
]


def migrate() -> None:
    with psycopg.connect(ADMIN_DSN, autocommit=True) as connection:
        connection.execute(f'DROP DATABASE IF EXISTS "{NAME}" WITH (FORCE)')
        connection.execute(f'CREATE DATABASE "{NAME}"')
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        env={**os.environ, "AETRIX_TEST_DATABASE_URL": DSN},
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise SystemExit(result.stderr[-1200:])


def workspace(session, slug: str, *, with_findings: bool):
    tenant = Tenant(name=slug.title(), slug=slug)
    session.add(tenant)
    session.flush()
    owner = User(tenant_id=tenant.id, subject=f"owner-{slug}", role="OWNER")
    session.add(owner)
    session.flush()

    exam = Exam(tenant_id=tenant.id, title=f"{slug} paper")
    session.add(exam)
    session.flush()
    blueprint = ExamBlueprintVersion(
        tenant_id=tenant.id, exam_id=exam.id, version=1, status="APPROVED",
        structure=STRUCTURE, total_marks=30, content_hash=content_hash(STRUCTURE),
        created_by=owner.id, approved_by=owner.id, approved_at=utcnow(),
        approval_reason="ui fixture",
    )
    session.add(blueprint)
    session.flush()

    scheme = MarkScheme(tenant_id=tenant.id, exam_id=exam.id, title=f"{slug} scheme")
    session.add(scheme)
    session.flush()

    versions = []
    for number, digest in ((1, "a" * 64), (2, "b" * 64)):
        version = MarkSchemeVersion(
            tenant_id=tenant.id, mark_scheme_id=scheme.id, version=number,
            status="APPROVED", source="FIXTURE", content_hash=digest,
            approved_at=utcnow(), criteria_blueprint_version_id=blueprint.id,
            criteria_approved_at=utcnow(), criteria_approved_by=owner.id,
            criteria_approval_reason="ui fixture",
        )
        session.add(version)
        session.flush()
        rows = []
        for question in range(1, 7):
            rows.append(MarkingCriterion(
                tenant_id=tenant.id, scheme_version_id=version.id,
                blueprint_version_id=blueprint.id, question_id=str(question),
                code="M1", ordinal=0, marks=2, description="M1 for a correct method",
                dependencies=[], alternatives=[], source_ref={},
            ))
            rows.append(MarkingCriterion(
                tenant_id=tenant.id, scheme_version_id=version.id,
                blueprint_version_id=blueprint.id, question_id=str(question),
                code="A1", ordinal=1, marks=3, description="A1 for the completed working",
                dependencies=[], alternatives=[], source_ref={},
            ))
        session.add_all(rows)
        session.flush()
        version.criteria_rules_hash = criteria_rules_hash(rows, STRUCTURE)
        session.flush()
        versions.append(version)

    current, corrected = versions
    created = []
    for subject, code, severity, blocking, message, detail in FINDINGS if with_findings else []:
        finding = ReconciliationFindingRecord(
            tenant_id=tenant.id, scheme_version_id=current.id,
            blueprint_version_id=blueprint.id, subject=subject, question_id=subject,
            code=code,
            source_identity=resolutions.source_identity(
                scheme_version_id=current.id, blueprint_version_id=blueprint.id,
                scheme_content_hash=current.content_hash,
                blueprint_content_hash=blueprint.content_hash,
                paper_content_hash=None, code=code, subject=subject,
            ),
            scope="QUESTION", severity=severity, blocking=blocking,
            message=message,
            action="Compare the printed mark point with the approved row.",
            pages=[1], detail=detail,
        )
        session.add(finding)
        session.flush()
        created.append(finding)
    return tenant, owner, current, corrected, created


def main() -> None:
    migrate()
    engine = create_engine(DSN)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    session = Session()
    try:
        tenant, _owner, current, corrected, findings = workspace(
            session, "ui-alpha", with_findings=True
        )
        other, _other_owner, other_current, _, _ = workspace(
            session, "ui-beta", with_findings=False
        )
        reviewer = User(tenant_id=tenant.id, subject="reviewer-ui", role="REVIEWER")
        viewer = User(tenant_id=tenant.id, subject="viewer-ui", role="VIEWER")
        session.add_all([reviewer, viewer])
        session.commit()

        secret = secrets.token_hex(32)
        now = datetime.now(UTC)

        def token(subject: str, tenant_id) -> str:
            return jwt.encode(
                {
                    "sub": subject,
                    "aud": "authenticated",
                    "iat": now,
                    "exp": now + timedelta(hours=8),
                    "app_metadata": {"tenant_id": str(tenant_id)},
                },
                secret,
                algorithm="HS256",
            )

        payload = {
            "tenant_id": str(tenant.id),
            "scheme_version_id": str(current.id),
            "corrected_scheme_version_id": str(corrected.id),
            "empty_scheme_version_id": str(corrected.id),
            "other_tenant_id": str(other.id),
            "other_scheme_version_id": str(other_current.id),
            "finding_ids": [str(finding.id) for finding in findings],
            "owner_token": token("owner-ui-alpha", tenant.id),
            "reviewer_token": token("reviewer-ui", tenant.id),
            "viewer_token": token("viewer-ui", tenant.id),
            "outsider_token": token("owner-ui-beta", other.id),
            "jwt_secret": secret,
        }
        target = os.path.join(os.environ["TEMP"], "aetrix_mission8", "seed.json")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
        print(f"seeded {target}")
    finally:
        session.close()
        engine.dispose()


if __name__ == "__main__":
    main()
