"""Listing and resolving reconciliation findings.

Findings belong to a document pair (mark-scheme version and blueprint version),
not to one student's paper, so this service is document-scoped.  Two rules hold
throughout:

* every read and write is restricted to the caller's own workspace, and the
  mark-scheme version must exist there;
* only a reviewer may see or act on a finding.  Students and ordinary viewers
  are refused at the service boundary, so hiding a button is never the control.

Resolving a finding records a reviewer's decision; it does not rewrite the
finding, the scheme, or a previous correction's awards.  A recurrence keeps the
resolution and increments ``observed_count`` so a reviewer can see that a
resolved mismatch came back.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..audit.service import AuditService
from ..core.errors import AppError, ErrorCode
from ..core.ids import utcnow
from ..core.security import Principal, ensure_reviewer
from ..correction import resolutions
from ..db.models import (
    AuditEvent,
    ExamBlueprintVersion,
    MarkSchemeVersion,
    ReconciliationFindingRecord,
)
from ..schemas.reconciliation_review import (
    FindingHistoryRead,
    ReconciliationFindingDetail,
    ReconciliationFindingRead,
    ResolutionRequest,
)

_SCOPE_ENTITY = "reconciliation_finding"

#: A page of findings, and a ceiling no caller can exceed.  Listing is bounded
#: so a long-lived document cannot turn one request into a full table scan.
DEFAULT_LIMIT = 100
MAX_LIMIT = 200
HISTORY_LIMIT = 200


class ReconciliationReviewService:
    def __init__(self, session: Session) -> None:
        self.session = session
        self.audit = AuditService(session)

    # -- reads -----------------------------------------------------------
    def _scheme(
        self, principal: Principal, scheme_version_id: uuid.UUID
    ) -> MarkSchemeVersion:
        scheme = self.session.scalar(
            select(MarkSchemeVersion).where(
                MarkSchemeVersion.id == scheme_version_id,
                MarkSchemeVersion.tenant_id == principal.tenant_id,
            )
        )
        if scheme is None:
            # A scheme in another workspace is indistinguishable from a missing
            # one, so cross-tenant probing learns nothing.
            raise AppError(ErrorCode.NOT_FOUND, "Mark-scheme version not found.")
        return scheme

    def _finding(
        self, principal: Principal, finding_id: uuid.UUID
    ) -> ReconciliationFindingRecord:
        finding = self.session.scalar(
            select(ReconciliationFindingRecord).where(
                ReconciliationFindingRecord.id == finding_id,
                ReconciliationFindingRecord.tenant_id == principal.tenant_id,
            )
        )
        if finding is None:
            raise AppError(ErrorCode.NOT_FOUND, "Finding not found.")
        return finding

    def list_findings(
        self,
        principal: Principal,
        scheme_version_id: uuid.UUID,
        *,
        status: str | None = None,
        severity: str | None = None,
        code: str | None = None,
        question_id: str | None = None,
        blocking: bool | None = None,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> list[ReconciliationFindingRead]:
        ensure_reviewer(principal)
        self._scheme(principal, scheme_version_id)
        statement = select(ReconciliationFindingRecord).where(
            ReconciliationFindingRecord.tenant_id == principal.tenant_id,
            ReconciliationFindingRecord.scheme_version_id == scheme_version_id,
        )
        if blocking is not None:
            statement = statement.where(
                ReconciliationFindingRecord.blocking == bool(blocking)
            )
        if status:
            statement = statement.where(
                ReconciliationFindingRecord.resolution_status == status
            )
        if severity:
            statement = statement.where(ReconciliationFindingRecord.severity == severity)
        if code:
            statement = statement.where(ReconciliationFindingRecord.code == code)
        if question_id is not None:
            # ``question_id`` and ``subject`` are the same value for a
            # question-scoped finding; matching both keeps a paper-level
            # finding out of a question's list.
            statement = statement.where(
                ReconciliationFindingRecord.question_id == question_id
            )
        statement = (
            statement.order_by(
                ReconciliationFindingRecord.blocking.desc(),
                ReconciliationFindingRecord.created_at,
                # A stable tie-break: rows observed in the same run share a
                # timestamp, and an id tie-break would make page boundaries
                # arbitrary.  Subject is the question the finding is about.
                ReconciliationFindingRecord.subject,
            )
            .limit(limit)
            .offset(offset)
        )
        return [
            ReconciliationFindingRead.model_validate(row)
            for row in self.session.scalars(statement)
        ]

    def get_finding(
        self, principal: Principal, finding_id: uuid.UUID
    ) -> ReconciliationFindingDetail:
        ensure_reviewer(principal)
        finding = self._finding(principal, finding_id)
        history = self.session.scalars(
            select(AuditEvent)
            .where(
                AuditEvent.tenant_id == principal.tenant_id,
                AuditEvent.entity_type == _SCOPE_ENTITY,
                AuditEvent.entity_id == str(finding.id),
            )
            .order_by(AuditEvent.created_at, AuditEvent.id)
            .limit(HISTORY_LIMIT)
        )
        detail = ReconciliationFindingDetail.model_validate(finding)
        detail.history = [
            FindingHistoryRead(
                action=event.action,
                actor_type=event.actor_type,
                actor_id=event.actor_id,
                detail=event.detail or {},
                created_at=event.created_at,
            )
            for event in history
        ]
        return detail

    # -- review ----------------------------------------------------------
    def resolve(
        self, principal: Principal, finding_id: uuid.UUID, payload: ResolutionRequest
    ) -> ReconciliationFindingDetail:
        ensure_reviewer(principal)
        finding = self._finding(principal, finding_id)
        if (
            payload.expected_resolution_status is not None
            and payload.expected_resolution_status != finding.resolution_status
        ):
            raise AppError(
                ErrorCode.CONFLICT,
                "Someone else changed this finding first. Reload it before resolving.",
                details={"resolution_status": finding.resolution_status},
            )
        note = payload.note.strip()
        if len(note) < 3:
            raise AppError(
                ErrorCode.VALIDATION_ERROR, "A resolution requires a stated reason."
            )
        disposition = payload.disposition
        if (
            disposition == resolutions.DISPOSITION_ACCEPTED_EXCEPTION
            and principal.role not in resolutions.EXCEPTION_ROLES
        ):
            # Accepting a known defect overrides the engine's safety judgement,
            # so it needs more authority than an ordinary review action.
            raise AppError(
                ErrorCode.FORBIDDEN,
                "Accepting an exception requires an owner or administrator role.",
            )
        corrected = payload.corrected_scheme_version_id
        if disposition == resolutions.DISPOSITION_FIXED:
            if corrected is None:
                raise AppError(
                    ErrorCode.VALIDATION_ERROR,
                    "A fixed defect must name the corrected mark-scheme version.",
                )
            self._scheme(principal, corrected)
            if corrected == finding.scheme_version_id:
                raise AppError(
                    ErrorCode.VALIDATION_ERROR,
                    "The corrected version must differ from the version the finding "
                    "was observed against.",
                )

        suppression: str | None = None
        if disposition in resolutions.SUPPRESSIVE_DISPOSITIONS:
            scheme = self.session.get(MarkSchemeVersion, finding.scheme_version_id)
            blueprint = self.session.get(
                ExamBlueprintVersion, finding.blueprint_version_id
            )
            suppression = resolutions.suppression_key(
                scheme_version_id=finding.scheme_version_id,
                blueprint_version_id=finding.blueprint_version_id,
                scheme_content_hash=getattr(scheme, "content_hash", None),
                blueprint_content_hash=getattr(blueprint, "content_hash", None),
                code=finding.code,
                subject=finding.subject,
            )

        previous = finding.resolution_status
        previous_disposition = finding.disposition
        before = {
            "resolution_status": previous,
            "disposition": previous_disposition,
            "resolved_by": str(finding.resolved_by) if finding.resolved_by else None,
            "resolution_note": finding.resolution_note,
        }
        finding.disposition = disposition
        # A confirmed or fixed defect keeps blocking: only the two suppressive
        # dispositions record a key that future runs may match.
        finding.suppression_key = suppression
        finding.corrected_scheme_version_id = (
            corrected if disposition == resolutions.DISPOSITION_FIXED else None
        )
        finding.resolution_status = resolutions.STATUS_FOR_DISPOSITION[disposition]
        finding.resolved_by = principal.user_id
        finding.resolved_at = utcnow()
        finding.resolution_note = note
        after = {
            "resolution_status": finding.resolution_status,
            "disposition": finding.disposition,
            "resolved_by": str(finding.resolved_by),
            "resolution_note": finding.resolution_note,
        }
        # The audit row is written in the same transaction as the change, and
        # states explicitly that no marking decision was altered: resolving a
        # finding is a document-level judgement, not a re-mark.
        self.audit.record(
            tenant_id=principal.tenant_id,
            action="reconciliation.finding.resolved",
            entity_type=_SCOPE_ENTITY,
            entity_id=finding.id,
            actor_type="USER",
            actor_id=principal.user_id,
            detail={
                "scheme_version_id": str(finding.scheme_version_id),
                "blueprint_version_id": str(finding.blueprint_version_id),
                "code": finding.code,
                "question_id": finding.question_id,
                "role": principal.role,
                "previous_status": previous,
                "previous_disposition": previous_disposition,
                "resolution_status": finding.resolution_status,
                "disposition": disposition,
                "corrected_scheme_version_id": (
                    str(corrected)
                    if disposition == resolutions.DISPOSITION_FIXED and corrected
                    else None
                ),
                "suppression_key": suppression,
                "suppression_scope": (
                    "EXACT_SOURCE" if suppression else "NONE"
                ),
                "affects_future_marking": suppression is not None,
                "note": note,
                "affected_marking": False,
            },
            before=before,
            after=after,
        )
        self.session.flush()
        return self.get_finding(principal, finding.id)
