"""Findings are reviewer-only, workspace-scoped and auditable.

These tests exercise the HTTP boundary, not the service helpers: permissions are
asserted from the response, and every resolution's audit trail is read back from
the same endpoint a reviewer would use.
"""

from __future__ import annotations

from app.correction import resolutions
from app.db.models import AuditEvent, ReconciliationFindingRecord


def _finding(db_session, paper, identity, *, subject: str = "2", blocking: bool = False):
    row = ReconciliationFindingRecord(
        tenant_id=identity.tenant_a.id,
        scheme_version_id=paper.scheme_version.id,
        blueprint_version_id=paper.blueprint.id,
        subject=subject,
        question_id=subject or None,
        code="PAPER_SCHEME_MISMATCH",
        source_identity=resolutions.source_identity(
            scheme_version_id=paper.scheme_version.id,
            blueprint_version_id=paper.blueprint.id,
            scheme_content_hash=paper.scheme_version.content_hash,
            blueprint_content_hash=paper.blueprint.content_hash,
            paper_content_hash=None,
            code="PAPER_SCHEME_MISMATCH",
            subject=subject,
        ),
        scope="QUESTION" if subject else "PAPER",
        severity="BLOCKING" if blocking else "WARNING",
        blocking=blocking,
        message="The scheme's given differs from the question paper's.",
        action="Confirm which value is correct before marking.",
        pages=[1],
        detail={"paper": "2x + 3 = 7", "scheme": "2x + 4 = 7"},
        alignment_confidence=0.74,
    )
    db_session.add(row)
    db_session.commit()
    return row


def test_findings_are_listed_for_a_scheme_version(
    client, identity, auth_headers, paper, db_session
) -> None:
    finding = _finding(db_session, paper, identity)

    response = client.get(
        f"/api/v1/scheme-versions/{paper.scheme_version.id}/reconciliation-findings",
        headers=auth_headers(identity.user_a),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["id"] for item in body] == [str(finding.id)]
    assert body[0]["code"] == "PAPER_SCHEME_MISMATCH"
    assert body[0]["resolution_status"] == "OPEN"
    assert body[0]["question_id"] == "2"


def test_a_finding_can_be_filtered_by_status_and_question(
    client, identity, auth_headers, paper, db_session
) -> None:
    _finding(db_session, paper, identity, subject="2")
    _finding(db_session, paper, identity, subject="3")
    base = f"/api/v1/scheme-versions/{paper.scheme_version.id}/reconciliation-findings"
    headers = auth_headers(identity.user_a)

    one = client.get(base, params={"question_id": "3"}, headers=headers)
    resolved = client.get(base, params={"status": "RESOLVED"}, headers=headers)

    assert one.status_code == 200, one.text
    assert [item["question_id"] for item in one.json()] == ["3"]
    assert resolved.status_code == 200, resolved.text
    assert resolved.json() == []


def test_listing_is_bounded_paginated_and_filterable(
    client, identity, auth_headers, paper, db_session
) -> None:
    _finding(db_session, paper, identity, subject="2")
    _finding(db_session, paper, identity, subject="3", blocking=True)
    _finding(db_session, paper, identity, subject="4")
    base = f"/api/v1/scheme-versions/{paper.scheme_version.id}/reconciliation-findings"
    headers = auth_headers(identity.user_a)

    first = client.get(base, params={"limit": 2}, headers=headers)
    rest = client.get(base, params={"limit": 2, "offset": 2}, headers=headers)
    blocking = client.get(base, params={"blocking": "true"}, headers=headers)
    too_many = client.get(base, params={"limit": 500}, headers=headers)

    assert first.status_code == 200, first.text
    # Blocking findings sort first, then the stable subject order decides.
    assert [item["subject"] for item in first.json()] == ["3", "2"]
    assert [item["subject"] for item in rest.json()] == ["4"]
    assert [item["subject"] for item in blocking.json()] == ["3"]
    # A caller cannot ask for an unbounded page.
    assert too_many.status_code == 422, too_many.text


def test_a_non_reviewer_cannot_see_findings(
    client, identity, auth_headers, paper, db_session
) -> None:
    # The workspace role set has no student role: a learner is a submission, not
    # a member, so it never holds a token here.  VIEWER is the least-privileged
    # member and is the boundary this read must refuse.
    _finding(db_session, paper, identity)
    url = f"/api/v1/scheme-versions/{paper.scheme_version.id}/reconciliation-findings"

    response = client.get(url, headers=auth_headers(identity.viewer))

    assert response.status_code == 403, response.text


def test_another_workspace_cannot_see_the_findings(
    client, identity, auth_headers, paper, db_session
) -> None:
    _finding(db_session, paper, identity)

    response = client.get(
        f"/api/v1/scheme-versions/{paper.scheme_version.id}/reconciliation-findings",
        headers=auth_headers(identity.user_b),
    )

    assert response.status_code == 404, response.text


def test_resolving_a_finding_records_an_auditable_decision(
    client, identity, auth_headers, paper, db_session
) -> None:
    finding = _finding(db_session, paper, identity)
    headers = auth_headers(identity.user_a)

    response = client.post(
        f"/api/v1/reconciliation-findings/{finding.id}/resolution",
        json={
            "disposition": "CONFIRMED_DEFECT",
            "note": "Checked the printed paper: the scheme is correct.",
            "expected_resolution_status": "OPEN",
        },
        headers=headers,
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["resolution_status"] == "RESOLVED"
    assert body["disposition"] == "CONFIRMED_DEFECT"
    # A confirmed defect keeps blocking, so it records no suppression key.
    assert body["suppression_key"] is None
    assert body["resolved_by"] == str(identity.user_a.id)
    assert body["resolution_note"].startswith("Checked the printed paper")
    assert len(body["history"]) == 1
    event = body["history"][0]
    assert event["action"] == "reconciliation.finding.resolved"
    assert event["detail"]["previous_status"] == "OPEN"
    assert event["detail"]["disposition"] == "CONFIRMED_DEFECT"
    assert event["detail"]["suppression_scope"] == "NONE"
    assert event["detail"]["affected_marking"] is False
    # The finding itself is unchanged apart from the reviewer's decision.
    assert body["code"] == "PAPER_SCHEME_MISMATCH"
    assert body["observed_count"] == 1

    stored = db_session.query(AuditEvent).filter_by(entity_id=str(finding.id)).one()
    assert stored.actor_type == "USER"
    assert stored.actor_id == str(identity.user_a.id)


def test_a_resolution_needs_a_stated_reason(
    client, identity, auth_headers, paper, db_session
) -> None:
    finding = _finding(db_session, paper, identity)

    response = client.post(
        f"/api/v1/reconciliation-findings/{finding.id}/resolution",
        json={"disposition": "CONFIRMED_DEFECT", "note": "ok"},
        headers=auth_headers(identity.user_a),
    )

    assert response.status_code == 422, response.text


def test_a_stale_resolution_is_refused(
    client, identity, auth_headers, paper, db_session
) -> None:
    finding = _finding(db_session, paper, identity)

    response = client.post(
        f"/api/v1/reconciliation-findings/{finding.id}/resolution",
        json={
            "disposition": "CONFIRMED_DEFECT",
            "note": "Confirmed against the printed paper.",
            "expected_resolution_status": "RESOLVED",
        },
        headers=auth_headers(identity.user_a),
    )

    assert response.status_code == 409, response.text


def test_a_reviewer_may_resolve_but_not_from_another_workspace(
    client, identity, auth_headers, paper, db_session
) -> None:
    finding = _finding(db_session, paper, identity)
    payload = {
        "disposition": "CONFIRMED_DEFECT",
        "note": "The printed paper confirms this reading.",
    }

    reviewer = client.post(
        f"/api/v1/reconciliation-findings/{finding.id}/resolution",
        json=payload,
        headers=auth_headers(identity.reviewer),
    )
    outsider = client.post(
        f"/api/v1/reconciliation-findings/{finding.id}/resolution",
        json=payload,
        headers=auth_headers(identity.user_b),
    )

    assert reviewer.status_code == 200, reviewer.text
    assert reviewer.json()["disposition"] == "CONFIRMED_DEFECT"
    assert outsider.status_code == 404, outsider.text


def test_an_accepted_exception_needs_more_authority_than_a_reviewer(
    client, identity, auth_headers, paper, db_session
) -> None:
    finding = _finding(db_session, paper, identity)
    url = f"/api/v1/reconciliation-findings/{finding.id}/resolution"
    payload = {
        "disposition": "ACCEPTED_EXCEPTION",
        "note": "The deviation is immaterial for this cohort.",
    }

    denied = client.post(url, json=payload, headers=auth_headers(identity.reviewer))
    accepted = client.post(url, json=payload, headers=auth_headers(identity.user_a))

    assert denied.status_code == 403, denied.text
    assert accepted.status_code == 200, accepted.text
    body = accepted.json()
    assert body["resolution_status"] == "ACCEPTED_RISK"
    assert body["disposition"] == "ACCEPTED_EXCEPTION"
    # Suppression is limited to these exact source inputs.
    assert body["suppression_key"].startswith("")
    assert len(body["suppression_key"]) == 64
    history = body["history"][0]["detail"]
    assert history["suppression_scope"] == "EXACT_SOURCE"
    assert history["affects_future_marking"] is True


def test_a_fixed_defect_must_name_a_different_corrected_version(
    client, identity, auth_headers, paper, db_session
) -> None:
    from app.db.models import MarkSchemeVersion

    finding = _finding(db_session, paper, identity)
    url = f"/api/v1/reconciliation-findings/{finding.id}/resolution"
    headers = auth_headers(identity.user_a)

    missing = client.post(
        url, json={"disposition": "FIXED_DEFECT", "note": "Corrected in v2."}, headers=headers
    )
    same = client.post(
        url,
        json={
            "disposition": "FIXED_DEFECT",
            "note": "Corrected in v2.",
            "corrected_scheme_version_id": str(paper.scheme_version.id),
        },
        headers=headers,
    )
    corrected = MarkSchemeVersion(
        tenant_id=identity.tenant_a.id,
        mark_scheme_id=paper.scheme.id,
        version=2,
        status="APPROVED",
        source="FIXTURE",
        content_hash="c" * 64,
    )
    db_session.add(corrected)
    db_session.commit()
    fixed = client.post(
        url,
        json={
            "disposition": "FIXED_DEFECT",
            "note": "Corrected in v2.",
            "corrected_scheme_version_id": str(corrected.id),
        },
        headers=headers,
    )

    assert missing.status_code == 422, missing.text
    assert same.status_code == 422, same.text
    assert fixed.status_code == 200, fixed.text
    body = fixed.json()
    assert body["corrected_scheme_version_id"] == str(corrected.id)
    assert body["resolution_status"] == "SUPERSEDED"
    # Fixing is not suppressing: the old version's finding keeps blocking until
    # the corrected version has been reconciled on its own.
    assert body["suppression_key"] is None
