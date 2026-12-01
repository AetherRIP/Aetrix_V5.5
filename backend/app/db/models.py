"""Phase 1 relational model.

Every tenant-owned table carries ``tenant_id``.  Enumerations are stored as
checked strings rather than PostgreSQL enum types: the vocabulary is part of
the API contract and a check constraint is easier to migrate than a type.

The schema deliberately separates *what was extracted* (blueprints, schemes),
*what the examiner produced* (question results, criteria, evidence), *what was
verified* (verification results), and *what was decided* (review decisions,
audit events).  Re-running a correction writes a new job; it never overwrites
the record of the previous one.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..jobs.states import JobState
from .base import Base, TenantScoped, TimestampMixin, UUIDPrimaryKey

# Imported for registration: the extraction-job tables live in their own module
# so the job-state vocabulary stays next to the extraction code that owns it.
from .extraction_models import ExtractionBatch, ExtractionJob, ExtractionJobEvent  # noqa: F401

JOB_STATES_SQL = ", ".join(f"'{state.value}'" for state in JobState)


class Tenant(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "tenants"

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    slug: Mapped[str] = mapped_column(String(80), nullable=False, unique=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    #: A demo workspace is a real tenant whose principals are refused every
    #: mutation, so the public demo can never reach production data.
    is_demo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    #: Which registered creation template produced this workspace (see
    #: ``app.core.workspace_templates``).  NULL means the workspace predates the
    #: record; it is never rewritten, so changing the platform default cannot
    #: retroactively restyle an existing tenant.
    workspace_template: Mapped[str | None] = mapped_column(String(40))


class PlatformSettings(Base):
    """The single authoritative platform configuration record.

    Exactly one row exists, fixed at ``id = 1`` and enforced by a check
    constraint: there is no per-workspace copy and no second configuration
    system.  ``version`` makes a concurrent update visible to the writer instead
    of silently overwriting it, and the last-change fields record the verified
    actor rather than a browser-supplied name.
    """

    __tablename__ = "platform_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton"),
        CheckConstraint(
            "uploaded_script_retention_days BETWEEN 1 AND 3650",
            name="retention_days_range",
        ),
        CheckConstraint("version >= 1", name="version_positive"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    default_workspace_template: Mapped[str] = mapped_column(String(40), nullable=False)
    uploaded_script_retention_days: Mapped[int] = mapped_column(Integer, nullable=False)
    audit_view_allowed_account_types: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    #: The actor as they were named at the time, so the record survives the
    #: account being removed.
    updated_by_label: Mapped[str | None] = mapped_column(String(320))
    updated_by_subject: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=text("now()"),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )


class ServiceHeartbeat(Base):
    """Liveness evidence written by a long-lived process.

    The API cannot inspect the worker's process table, so "is the worker
    running?" had no honest answer and the interface guessed.  The worker renews
    this row and ``GET /status`` reads it; a missing or stale row is reported as
    unknown or unavailable, never as online.  It is not tenant data and carries
    no secret — only the process name, the time it was last seen and harmless
    detail such as the PID.
    """

    __tablename__ = "service_heartbeats"

    name: Mapped[str] = mapped_column(String(40), primary_key=True)
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)


class User(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("tenant_id", "subject", name="uq_users_tenant_subject"),
        CheckConstraint(
            # PLATFORM_OWNER is platform ownership, not a fifth workspace role:
            # it keeps the workspace capabilities and adds the platform ones.
            "role IN ('OWNER','ADMIN','TEACHER','REVIEWER','VIEWER','PLATFORM_OWNER')",
            name="role",
        ),
        Index("ix_users_subject", "subject"),
    )

    subject: Mapped[str] = mapped_column(String(200), nullable=False)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    role: Mapped[str] = mapped_column(String(20), nullable=False, default="TEACHER")
    display_name: Mapped[str | None] = mapped_column(String(200), nullable=True)


class Exam(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    __tablename__ = "exams"

    title: Mapped[str] = mapped_column(String(300), nullable=False)
    board: Mapped[str | None] = mapped_column(String(80), nullable=True)
    paper_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class ExamBlueprintVersion(UUIDPrimaryKey, TenantScoped, Base):
    __tablename__ = "exam_blueprint_versions"
    __table_args__ = (
        UniqueConstraint("exam_id", "version", name="uq_blueprint_exam_version"),
        CheckConstraint("status IN ('DRAFT','APPROVED','SUPERSEDED')", name="status"),
        CheckConstraint("total_marks >= 0", name="total_marks_non_negative"),
        Index("ix_blueprint_exam_status", "exam_id", "status"),
    )

    exam_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("exams.id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="DRAFT")
    structure: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    total_marks: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    source_document_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True))
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="MANUAL")
    extraction_metadata: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approval_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class MarkScheme(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    __tablename__ = "mark_schemes"

    exam_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("exams.id", ondelete="CASCADE"), nullable=False
    )
    # Provenance only.  A foreign key here creates a table-creation cycle
    # (documents -> submissions -> assignments -> mark_scheme_versions ->
    # mark_schemes -> documents); the document id is retained as an audit
    # reference without pretending the cycle is free.
    document_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    title: Mapped[str] = mapped_column(String(300), nullable=False)


class MarkSchemeVersion(UUIDPrimaryKey, TenantScoped, Base):
    __tablename__ = "mark_scheme_versions"
    __table_args__ = (
        UniqueConstraint("mark_scheme_id", "version", name="uq_scheme_version"),
        CheckConstraint("status IN ('DRAFT','APPROVED','SUPERSEDED')", name="status"),
    )

    mark_scheme_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("mark_schemes.id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="DRAFT")
    source: Mapped[str] = mapped_column(String(40), nullable=False, default="UPLOAD")
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    #: The review trail for the criteria transcribed from this scheme (migration
    #: 0026).  All nullable: a scheme whose criteria were never reviewed carries
    #: none of them, and nothing is backfilled.
    criteria_blueprint_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("exam_blueprint_versions.id", ondelete="SET NULL"), nullable=True
    )
    criteria_blueprint_hash: Mapped[str | None] = mapped_column(String(64))
    #: SHA-256 over the approved marking rules and the blueprint they were
    #: reviewed against (migration 0031).  Null means the approval predates the
    #: digest, which the readiness gate refuses rather than assumes.
    criteria_rules_hash: Mapped[str | None] = mapped_column(String(64))
    criteria_approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    criteria_approved_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    criteria_approval_reason: Mapped[str | None] = mapped_column(Text)


class MarkingCriterion(UUIDPrimaryKey, TenantScoped, Base):
    __tablename__ = "marking_criteria"
    __table_args__ = (
        UniqueConstraint(
            "scheme_version_id", "question_id", "code", "ordinal", name="uq_criterion_identity"
        ),
        CheckConstraint("marks >= 0", name="marks_non_negative"),
    )

    scheme_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("mark_scheme_versions.id", ondelete="CASCADE"), nullable=False
    )
    question_id: Mapped[str] = mapped_column(String(40), nullable=False)
    code: Mapped[str] = mapped_column(String(20), nullable=False)
    marks: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    required_evidence: Mapped[str | None] = mapped_column(Text)
    dependencies: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    alternatives: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    award_conditions: Mapped[str | None] = mapped_column(Text)
    withhold_conditions: Mapped[str | None] = mapped_column(Text)
    source_ref: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    #: The blueprint these criteria were reviewed against, the printed question
    #: and answer, and where in the scheme they were read from.  All nullable:
    #: criteria recorded before migration 0026 carry none of them.
    blueprint_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("exam_blueprint_versions.id", ondelete="CASCADE"), nullable=True
    )
    question_text: Mapped[str | None] = mapped_column(Text)
    expected_answer: Mapped[str | None] = mapped_column(Text)
    source_page: Mapped[int | None] = mapped_column(Integer)
    source_quote: Mapped[str | None] = mapped_column(Text)


class Assignment(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    __tablename__ = "assignments"
    __table_args__ = (
        CheckConstraint("review_mode IN ('ECONOMY','BALANCED','ACCURACY')", name="review_mode"),
        CheckConstraint(
            "completion_threshold >= 0.0 AND completion_threshold <= 1.0",
            name="completion_threshold_range",
        ),
        CheckConstraint(
            "status IN ('DRAFT','PUBLISHED','CLOSED','ARCHIVED')", name="status"
        ),
        Index("ix_assignments_scope", "tenant_id", "course_id", "status"),
    )

    exam_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("exams.id", ondelete="CASCADE"), nullable=False
    )
    blueprint_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("exam_blueprint_versions.id", ondelete="SET NULL"), nullable=True
    )
    scheme_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("mark_scheme_versions.id", ondelete="SET NULL"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    completion_threshold: Mapped[float] = mapped_column(Float, nullable=False, default=0.8)
    review_mode: Mapped[str] = mapped_column(String(20), nullable=False, default="BALANCED")
    #: The Classroom class this assignment belongs to.  The allocation is the
    #: validated owner of the course, so a class reference cannot cross a
    #: workspace boundary or survive a released allocation.  NULL marks a
    #: legacy or manually created assignment: it is never attached to a class
    #: by a migration, and it stays out of every class-scoped list.
    classroom_allocation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("classroom_allocations.id", ondelete="SET NULL"), nullable=True
    )
    #: Snapshots read by lists and audits without another join.  They are
    #: written only from the allocation the service validated.
    course_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    class_name: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    #: Lifecycle, enforced rather than decorative: ``JobService.create`` refuses a
    #: correction job for a DRAFT or ARCHIVED assignment, so the state is a real
    #: gate between a stored script and a paid marking run.  Rows written before
    #: migration 0052 default to PUBLISHED because they were already markable.
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="PUBLISHED")
    instructions: Mapped[str | None] = mapped_column(Text)
    due_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: When the teacher released the assignment's grades.  Correction completion
    #: and grade publication are separate facts and are stored separately.
    results_released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AssignmentAutomation(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    """The correction policy of one assignment.

    This is the single source of truth for automation.  The worker's scheduled
    sweep and the teacher's Automation tab read the same row, so a paused
    assignment cannot keep being swept by a process that believes otherwise.

    ``last_check_*`` describe the most recent reconciliation that actually ran,
    including one that found nothing to do.  They are written from the outcome of
    the run, never from what the caller intended.
    """

    __tablename__ = "assignment_automation"
    __table_args__ = (
        UniqueConstraint("assignment_id", name="uq_assignment_automation"),
        CheckConstraint(
            "schedule_minutes IN (0, 15, 30, 60, 360, 1440)", name="schedule_choices"
        ),
        CheckConstraint(
            "last_check_outcome IS NULL OR "
            "last_check_outcome IN ('OK','SKIPPED','FAILED')",
            name="last_check_outcome",
        ),
        CheckConstraint(
            "remark_policy IN ('NEW_ONLY','CHANGED','ALL_ELIGIBLE')",
            name="remark_policy",
        ),
        Index("ix_assignment_automation_due", "schedule_minutes", "last_check_at"),
    )

    assignment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False
    )
    event_driven: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    schedule_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: Which changed inputs may be re-marked without a person asking again.
    #: ``NEW_ONLY`` never re-marks; ``CHANGED`` re-marks revised files;
    #: ``ALL_ELIGIBLE`` also re-marks work whose scheme version changed.
    remark_policy: Mapped[str] = mapped_column(
        String(24), nullable=False, default="NEW_ONLY"
    )
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paused_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    last_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_check_trigger: Mapped[str | None] = mapped_column(String(20))
    last_check_outcome: Mapped[str | None] = mapped_column(String(20))
    last_check_eligible: Mapped[int | None] = mapped_column(Integer)
    last_check_queued: Mapped[int | None] = mapped_column(Integer)
    last_check_existing: Mapped[int | None] = mapped_column(Integer)
    last_check_detail: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )


class Submission(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    __tablename__ = "submissions"
    __table_args__ = (
        CheckConstraint(
            "status IN ('REGISTERED','PROCESSING','PROCESSED','FAILED')", name="status"
        ),
        Index("ix_submissions_assignment", "assignment_id", "status"),
    )

    assignment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False
    )
    student_ref: Mapped[str] = mapped_column(String(120), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="REGISTERED")
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)


class Document(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    __tablename__ = "documents"
    __table_args__ = (
        CheckConstraint("kind IN ('STUDENT','MARK_SCHEME','QUESTION_PAPER')", name="kind"),
        CheckConstraint("status IN ('UPLOADED','VALIDATED','REJECTED','PROCESSED')", name="status"),
        CheckConstraint(
            "ordering_status IN ('ORDERED','ORDER_SUSPECT','UNVERIFIED')",
            name="ordering_status",
        ),
        CheckConstraint(
            "mapping_status IN ('UNMAPPED','MAPPED','PARTIAL','UNVERIFIED')",
            name="mapping_status",
        ),
        Index("ix_documents_exam_kind", "exam_id", "kind"),
    )

    submission_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("submissions.id", ondelete="CASCADE"), nullable=True
    )
    exam_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("exams.id", ondelete="CASCADE"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(500), nullable=False)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(120), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    page_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="UPLOADED")
    validation_errors: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    ordering_status: Mapped[str] = mapped_column(String(20), nullable=False, default="UNVERIFIED")
    ordering_reasons: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    mapping_status: Mapped[str] = mapped_column(String(20), nullable=False, default="UNMAPPED")
    mapping_reasons: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    error_code: Mapped[str | None] = mapped_column(String(80))
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: When the retention sweep removed this document's stored bytes.  The row,
    #: its hash and its page text stay: the record of what was ingested and what
    #: was decided remains traceable long after the paper itself is gone.
    storage_purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DocumentPage(UUIDPrimaryKey, TenantScoped, Base):
    __tablename__ = "document_pages"
    __table_args__ = (
        UniqueConstraint("document_id", "page_index", name="uq_page_document_index"),
        CheckConstraint(
            "quality_status IN ('READABLE','LOW_QUALITY','ROTATED','PARTIALLY_UNREADABLE',"
            "'UNREADABLE','EMPTY')",
            name="quality_status",
        ),
        CheckConstraint("page_index >= 1", name="page_index_positive"),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    page_index: Mapped[int] = mapped_column(Integer, nullable=False)
    storage_key: Mapped[str] = mapped_column(String(500), nullable=False)
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    quality_status: Mapped[str] = mapped_column(String(30), nullable=False, default="READABLE")
    quality_reasons: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    ordering_reasons: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    printed_page_number: Mapped[int | None] = mapped_column(Integer)
    text_excerpt: Mapped[str | None] = mapped_column(Text)
    rotation_degrees: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    #: Set when the retention sweep deleted this page's rendered image.  The
    #: extracted text, quality verdicts and dimensions are kept.
    storage_purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    duplicate_of_page_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("document_pages.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class PageQuestionMapping(UUIDPrimaryKey, TenantScoped, Base):
    __tablename__ = "page_question_mappings"
    __table_args__ = (
        UniqueConstraint(
            "page_id", "question_id", "blueprint_version_id", name="uq_page_question_blueprint"
        ),
        CheckConstraint("method IN ('TEXT_MATCH','MODEL','MANUAL')", name="method"),
        CheckConstraint("confidence >= 0.0 AND confidence <= 1.0", name="confidence"),
        Index("ix_page_mapping_document", "document_id"),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    page_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("document_pages.id", ondelete="CASCADE"), nullable=False
    )
    blueprint_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("exam_blueprint_versions.id", ondelete="RESTRICT"), nullable=False
    )
    question_id: Mapped[str] = mapped_column(String(40), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    method: Mapped[str] = mapped_column(String(20), nullable=False, default="TEXT_MATCH")
    source_ref: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class BlueprintOverride(UUIDPrimaryKey, TenantScoped, Base):
    __tablename__ = "blueprint_overrides"
    __table_args__ = (Index("ix_blueprint_override_exam", "exam_id", "created_at"),)

    exam_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("exams.id", ondelete="CASCADE"), nullable=False
    )
    base_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("exam_blueprint_versions.id", ondelete="RESTRICT"), nullable=False
    )
    result_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("exam_blueprint_versions.id", ondelete="RESTRICT"), nullable=False
    )
    author_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    patch: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class ProviderProjectCooldown(Base):
    """A platform-level pause on one Google Cloud project.

    Shared free-tier quota is exhausted for the *project*, so every key under it
    has to stand down together.  A key-level cooldown would let the next key in
    rotation walk straight into the same 429.
    """

    __tablename__ = "provider_project_cooldowns"

    project_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    reason: Mapped[str] = mapped_column(String(300), nullable=False)
    cooldown_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class ProviderQuotaReservation(UUIDPrimaryKey, TenantScoped, Base):
    __tablename__ = "provider_quota_reservations"
    __table_args__ = (
        #: ``UNCONFIRMED`` is a request whose consumption Google did not confirm:
        #: a 5xx or a transport failure.  It is recorded as an attempt and is
        #: counted per minute, but it is *not* treated as a confirmed daily
        #: charge — a provider outage must not exhaust the day's allowance.
        CheckConstraint(
            "status IN ('RESERVED','CONSUMED','RELEASED','UNCONFIRMED')",
            name="status",
        ),
        Index("ix_provider_reservation_credential", "credential_id", "created_at"),
        Index("ix_provider_reservation_project_model", "credential_id", "model", "created_at"),
    )

    credential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("provider_credentials.id", ondelete="CASCADE"), nullable=False
    )
    #: Gemini meters per project **and model**.  A reservation without the model
    #: cannot be counted against the right allowance and was the reason a flash
    #: call consumed the review model's budget.
    model: Mapped[str | None] = mapped_column(String(120))
    purpose: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="RESERVED")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class CorrectionJob(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    __tablename__ = "correction_jobs"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_job_idempotency"),
        CheckConstraint(f"state IN ({JOB_STATES_SQL})", name="state"),
        CheckConstraint("progress >= 0.0 AND progress <= 1.0", name="progress_range"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        Index("ix_jobs_state_created", "state", "created_at"),
        Index("ix_jobs_lease", "lease_expires_at"),
        Index("ix_jobs_submission", "submission_id"),
        Index("ix_jobs_recovery_of", "recovery_of_job_id"),
        CheckConstraint(
            "marking_mode IS NULL OR marking_mode IN "
            "('PER_QUESTION','WHOLE_PAPER','PARALLEL')",
            name="marking_mode",
        ),
        CheckConstraint(
            "verification_status IS NULL OR verification_status IN "
            "('FULLY_VERIFIED','PARTIALLY_VERIFIED','REVIEW_REQUIRED',"
            "'VERIFICATION_FAILED','VERIFICATION_NOT_REQUIRED')",
            name="verification_status",
        ),
        CheckConstraint(
            "criterion_adjudication_status IS NULL OR "
            "criterion_adjudication_status IN ('NOT_REQUIRED','REQUIRED')",
            name="criterion_adjudication_status",
        ),
        # Every reason a *paper* may be withheld.  Each code is about the
        # submission or the document pair, never about one answer:
        # ``PAGE_COVERAGE`` (a declared page is missing or unreadable),
        # ``IMAGE_BUDGET`` (no page image of the script could be sent at a
        # legible size) and ``SCHEME_RECONCILIATION`` (the paper and scheme do
        # not describe the same examination).
        CheckConstraint(
            "paper_hold IS NULL OR paper_hold IN "
            "('PAGE_COVERAGE','IMAGE_BUDGET','SCHEME_RECONCILIATION')",
            name="paper_hold",
        ),
    )

    assignment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False
    )
    submission_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("submissions.id", ondelete="CASCADE"), nullable=False
    )
    blueprint_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("exam_blueprint_versions.id", ondelete="RESTRICT"), nullable=False
    )
    scheme_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("mark_scheme_versions.id", ondelete="RESTRICT"), nullable=False
    )
    state: Mapped[str] = mapped_column(String(30), nullable=False, default=JobState.CREATED)
    progress: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    lease_owner: Mapped[str | None] = mapped_column(String(120))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    error_code: Mapped[str | None] = mapped_column(String(80))
    error_message: Mapped[str | None] = mapped_column(Text)
    retryable: Mapped[bool | None] = mapped_column(Boolean)
    resume_state: Mapped[str | None] = mapped_column(String(30))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    record_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: Provenance: which engine, which prompt, which models, which inputs.  All
    #: nullable because rows written before the seam existed have none of it.
    engine_name: Mapped[str | None] = mapped_column(String(40))
    engine_version: Mapped[str | None] = mapped_column(String(40))
    primary_model: Mapped[str | None] = mapped_column(String(120))
    secondary_model: Mapped[str | None] = mapped_column(String(120))
    result_source: Mapped[str | None] = mapped_column(String(40))
    submission_hash: Mapped[str | None] = mapped_column(String(64))
    #: The submission content the run was created for, written once.  The engine
    #: rewrites ``submission_hash`` from the ingested documents, so the control
    #: centre compares inputs against this column instead.
    input_content_hash: Mapped[str | None] = mapped_column(String(64))
    scheme_hash: Mapped[str | None] = mapped_column(String(64))
    double_check_status: Mapped[str | None] = mapped_column(String(40))
    disagreement_status: Mapped[str | None] = mapped_column(String(40))
    #: How thoroughly this paper's decisions were verified, derived from the
    #: stored per-question verdicts.  Completion is a different fact: a fully
    #: decided paper is normally only partially verified because the expensive
    #: independent checks are sampled.  Null on rows written before the column.
    verification_status: Mapped[str | None] = mapped_column(String(30))
    recovery_rounds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: The refused run this job re-marks, if any.  Set only on a recovery job;
    #: the source keeps its rows, guard decision and engine attribution intact.
    recovery_of_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("correction_jobs.id", ondelete="SET NULL")
    )
    #: The engine this job was created for.  A job with a value here may only be
    #: marked by that engine; a mismatch fails loudly instead of switching.
    requested_engine_name: Mapped[str | None] = mapped_column(String(40))
    requested_engine_version: Mapped[str | None] = mapped_column(String(40))
    #: The marking mode this paper was first marked in.  Fixed on the first
    #: marking execution: a deployment changing its configuration must not switch
    #: a paper that is part way through, and a resumed job keeps the mode its
    #: rows were produced in.  Null only for jobs that never reached marking.
    marking_mode: Mapped[str | None] = mapped_column(String(20))
    #: Whether page-anchored criterion verification was **required** for this
    #: paper when it was marked.  Approval reads this stored fact rather than the
    #: deployment's current configuration, so a later configuration change cannot
    #: retroactively un-require verification for a paper that needed it — or
    #: retroactively require it for a paper that predates the stage.  Null on
    #: rows written before the column existed.
    criterion_adjudication_status: Mapped[str | None] = mapped_column(String(20))
    #: Why the **paper** is withheld, when the reason is about the submission
    #: rather than about any question.  A held paper may still have accepted
    #: decisions; the hold means the result as a whole may not be released.  Null
    #: means no paper-level hold, so readers must not infer one from a job state.
    paper_hold: Mapped[str | None] = mapped_column(String(40))
    paper_hold_reason: Mapped[str | None] = mapped_column(Text)


class CorrectionOperation(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    """One durable, bounded allowance of real provider requests.

    A worker operation is not the unit that must be bounded: a job is reclaimed,
    resumed and delivered twice, and an in-process counter starts again every
    time.  This row is the unit.  ``MAX_REQUESTS_PER_OPERATION`` marking requests
    and the planned verification allowance are written once, and every request
    is reserved against the row *before* it is sent, so a restart continues the
    same allowance instead of granting a fresh one.

    ``MARKING`` and ``VERIFICATION`` are separate rows on purpose.  A six-request
    marking route and a verification manifest of dozens of readings are
    different allowances, and counting one against the other would either stop a
    paper's marking early or hide how much verification actually cost.

    A user-authorised retry creates the next ``operation_number`` with a link to
    the previous row; nothing ever rewrites an allowance's history.
    """

    __tablename__ = "correction_operations"
    __table_args__ = (
        UniqueConstraint(
            "job_id", "kind", "operation_number", name="uq_correction_operation"
        ),
        CheckConstraint("kind IN ('MARKING','VERIFICATION')", name="kind"),
        CheckConstraint(
            "status IN ('OPEN','CLOSED','EXHAUSTED')", name="status"
        ),
        CheckConstraint("max_requests >= 1", name="max_requests_positive"),
        CheckConstraint("reserved_requests >= 0", name="reserved_non_negative"),
        Index("ix_correction_operations_job", "job_id", "kind"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("correction_jobs.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    operation_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    #: The job attempt that opened the operation.  Recorded, never used to hand
    #: out a second allowance: an automatic retry continues this row.
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    max_requests: Mapped[int] = mapped_column(Integer, nullable=False)
    #: Reserved == requests this operation has authorised, including any still in
    #: flight.  It can never exceed ``max_requests``; the check is the update's
    #: own WHERE clause, so two workers cannot both spend the last request.
    reserved_requests: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completed_requests: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed_requests: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    transient_retries_used: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    #: Models actually sent a request, and the masked pools that issued them.
    models_attempted: Mapped[list[Any]] = mapped_column(
        JSON, nullable=False, default=list
    )
    pools: Mapped[list[Any]] = mapped_column(JSON, nullable=False, default=list)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="OPEN")
    previous_operation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("correction_operations.id", ondelete="SET NULL")
    )
    opened_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def remaining_requests(self) -> int:
        return max(0, int(self.max_requests) - int(self.reserved_requests))


class JobEvent(UUIDPrimaryKey, TenantScoped, Base):
    __tablename__ = "job_events"
    __table_args__ = (UniqueConstraint("job_id", "event_seq", name="uq_job_event_seq"),)

    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("correction_jobs.id", ondelete="CASCADE"), nullable=False
    )
    event_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    from_state: Mapped[str | None] = mapped_column(String(30))
    to_state: Mapped[str] = mapped_column(String(30), nullable=False)
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    actor: Mapped[str] = mapped_column(String(120), nullable=False, default="system")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class QuestionResult(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    __tablename__ = "question_results"
    __table_args__ = (
        UniqueConstraint("job_id", "question_id", name="uq_question_result_job_question"),
        CheckConstraint("awarded_marks >= 0", name="awarded_non_negative"),
        CheckConstraint("awarded_marks <= max_marks", name="awarded_within_max"),
        CheckConstraint(
            "status IN ('AWARDED','ZERO','UNMARKED','REVIEW_REQUIRED','EXCLUDED')",
            name="status",
        ),
        CheckConstraint(
            "processing_state IS NULL OR processing_state IN "
            "('MARKED','CONFIRMED_ZERO','UNMARKED','NEEDS_REVIEW')",
            name="processing_state",
        ),
        CheckConstraint(
            "response_source IS NULL OR response_source IN "
            "('PER_QUESTION','WHOLE_PAPER','PARALLEL')",
            name="response_source",
        ),
        Index("ix_question_results_provider_usage_id", "provider_usage_id"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("correction_jobs.id", ondelete="CASCADE"), nullable=False
    )
    question_id: Mapped[str] = mapped_column(String(40), nullable=False)
    max_marks: Mapped[int] = mapped_column(Integer, nullable=False)
    awarded_marks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="UNMARKED")
    student_answer: Mapped[str | None] = mapped_column(Text)
    working_summary: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float | None] = mapped_column(Float)
    review_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    scheme_concerns: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    #: What the engine claims about this question.  ``status`` remains the API
    #: contract; this column is the narrower, explicit state.
    processing_state: Mapped[str | None] = mapped_column(String(20))
    #: The model's own award, preserved when normalisation changes the stored
    #: mark, plus the anomaly code and the detail behind it.
    raw_awarded_marks: Mapped[int | None] = mapped_column(Integer)
    normalised_awarded_marks: Mapped[int | None] = mapped_column(Integer)
    normalisation_anomaly: Mapped[str | None] = mapped_column(String(40))
    normalisation_detail: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    #: The raw model reply, so an unusable response stays inspectable instead of
    #: being reduced to an error message.
    raw_response: Mapped[Any | None] = mapped_column(JSON)
    raw_response_truncated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    engine_version: Mapped[str | None] = mapped_column(String(40))
    prompt_version: Mapped[str | None] = mapped_column(String(80))
    #: Which request produced this row's award: one question's request or the
    #: paper's.  A whole-paper job's fallback rows are ``PER_QUESTION``, which is
    #: the truth about them — the paper request did not answer that question.
    response_source: Mapped[str | None] = mapped_column(String(20))
    #: The row's position inside a whole-paper reply.  Null for a question that
    #: had a reply of its own.
    response_sequence: Mapped[int | None] = mapped_column(Integer)
    #: The audited provider call behind this row.  It also addresses the archived
    #: body in ``provider_responses``, so a stored mark can be traced to the
    #: exact reply it came from.
    provider_usage_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("provider_usage.id", ondelete="SET NULL")
    )


class ProviderResponse(UUIDPrimaryKey, TenantScoped, Base):
    """The complete reply one provider request received, kept once.

    A per-question reply is small enough to live in the row it marked.  A
    whole-paper reply is a single document that many rows depend on, so it is
    stored once, addressed by its own SHA-256, and every row it produced reaches
    it through ``provider_usage_id``.  Bodies are evidence about an award, not
    client data: the migration closes the table to the Data API roles.
    """

    __tablename__ = "provider_responses"
    __table_args__ = (
        UniqueConstraint("provider_usage_id", name="uq_provider_responses_usage"),
        CheckConstraint(
            "response_source IN ('PER_QUESTION','WHOLE_PAPER')", name="response_source"
        ),
        Index("ix_provider_responses_job", "job_id", "created_at"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("correction_jobs.id", ondelete="CASCADE"), nullable=False
    )
    provider_usage_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("provider_usage.id", ondelete="SET NULL")
    )
    prompt_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("prompt_versions.id", ondelete="SET NULL")
    )
    response_source: Mapped[str] = mapped_column(String(20), nullable=False)
    #: Position of this reply among the job's replies of the same source.
    sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    content_length: Mapped[int] = mapped_column(Integer, nullable=False)
    body: Mapped[Any] = mapped_column(JSON, nullable=False)
    body_truncated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    finish_reason: Mapped[str | None] = mapped_column(String(40))
    model: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class CriterionResult(UUIDPrimaryKey, TenantScoped, Base):
    __tablename__ = "criterion_results"
    __table_args__ = (
        Index("ix_criterion_result_question", "question_result_id"),
        # One stored row per mark point per question.  A criterion_id is only
        # written when the reply named exactly one approved mark point, so a
        # duplicate here would mean one mark point was paid twice; the database
        # refuses it.  Historical rows carry no link and are unaffected.
        Index(
            "uq_criterion_result_once_per_criterion",
            "question_result_id",
            "criterion_id",
            unique=True,
            postgresql_where=text("criterion_id IS NOT NULL"),
        ),
    )

    question_result_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("question_results.id", ondelete="CASCADE"), nullable=False
    )
    criterion_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("marking_criteria.id", ondelete="SET NULL"), nullable=True
    )
    code: Mapped[str] = mapped_column(String(20), nullable=False)
    awarded: Mapped[bool] = mapped_column(Boolean, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    evidence: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class MarkingEvidence(UUIDPrimaryKey, TenantScoped, Base):
    __tablename__ = "marking_evidence"

    question_result_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("question_results.id", ondelete="CASCADE"), nullable=False
    )
    #: The approved mark point this quotation was awarded against.  Nullable:
    #: evidence recorded before the identity existed keeps no link, and an award
    #: whose mark point could not be identified is stored unlinked rather than
    #: attached to a guessed criterion.
    criterion_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("marking_criteria.id", ondelete="SET NULL"), nullable=True
    )
    page_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("document_pages.id", ondelete="SET NULL"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    # ``none_as_null`` is what keeps a missing box out of the JSON document:
    # without it SQLAlchemy writes the JSON literal ``null``, so the column is
    # NOT NULL to a reviewer's query while holding no coordinates at all.  A box
    # that is absent must be SQL NULL and must never be invented.
    bbox: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    quote: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class VerificationResult(UUIDPrimaryKey, TenantScoped, Base):
    __tablename__ = "verification_results"
    __table_args__ = (
        UniqueConstraint("job_id", "question_id", "kind", name="uq_verification_identity"),
        CheckConstraint(
            "kind IN ('MATHEMATICAL','INTEGRITY','DOUBLE_CHECK',"
            "'SCHEME_MATHEMATICAL','TRANSCRIPTION','EVIDENCE','CRITERION',"
            "'INDEPENDENT_MATH','SCHEME_AUDIT','MARKING_POLICY')",
            name="kind",
        ),
        CheckConstraint(
            "status IN ('EQUIVALENT','DIFFERENT','UNKNOWN','PASS','FAIL',"
            "'REVIEW_REQUIRED','AGREES','DISAGREES','UNVERIFIABLE',"
            "'SKIPPED','DIFFERS','ABSENT','NOT_RUN')",
            name="status",
        ),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("correction_jobs.id", ondelete="CASCADE"), nullable=False
    )
    question_id: Mapped[str] = mapped_column(String(40), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False)
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class ReconciliationFindingRecord(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    """One disagreement between a question paper and its mark scheme.

    A finding belongs to the *documents*, not to a correction job: its identity
    is (scheme version, blueprint version, subject, code).  Re-marking a paper
    therefore re-observes the same finding instead of duplicating it, and
    uploading a replacement scheme writes findings against the new version
    rather than rewriting the record of the scheme it replaced.

    ``subject`` is the question the finding is about, or the empty string for a
    finding about the paper as a whole.  It is a separate column because a
    nullable ``question_id`` cannot take part in a unique constraint in
    PostgreSQL (two NULLs are not equal), and a paper-level finding that
    duplicated on every run would be worse than no record at all.

    Resolution is a reviewer's decision, stored with who made it.  A recurrence
    never clears it silently: the row keeps its resolution and its observation
    count, so a reviewer can see that a resolved mismatch came back.
    """

    __tablename__ = "reconciliation_findings"
    __table_args__ = (
        #: The finding is unique per *source identity*, not per version pair:
        #: the same scheme and blueprint against a re-ingested question paper is
        #: different evidence, and must not inherit a reviewer's dismissal.
        Index(
            "uq_reconciliation_source_identity",
            "scheme_version_id",
            "blueprint_version_id",
            "subject",
            "code",
            "source_identity",
            unique=True,
        ),
        CheckConstraint(
            "scope IN ('PAPER','QUESTION','DOCUMENT')", name="scope"
        ),
        CheckConstraint(
            "severity IN ('BLOCKING','WARNING','INFO')", name="severity"
        ),
        CheckConstraint(
            "resolution_status IN "
            "('OPEN','RESOLVED','ACCEPTED_RISK','SUPERSEDED')",
            name="resolution_status",
        ),
        #: What the reviewer actually decided.  NULL means no decision yet.
        CheckConstraint(
            "disposition IS NULL OR disposition IN "
            "('CONFIRMED_DEFECT','FALSE_POSITIVE','ACCEPTED_EXCEPTION','FIXED_DEFECT')",
            name="disposition",
        ),
        Index("ix_reconciliation_scheme", "tenant_id", "scheme_version_id"),
        Index("ix_reconciliation_job", "last_job_id"),
        Index("ix_reconciliation_suppression", "tenant_id", "suppression_key"),
    )

    scheme_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("mark_scheme_versions.id", ondelete="CASCADE"), nullable=False
    )
    blueprint_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("exam_blueprint_versions.id", ondelete="CASCADE"), nullable=False
    )
    #: The first run that observed the finding, and the latest one.  Both are
    #: nullable because the finding outlives every job that looked at it.
    first_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("correction_jobs.id", ondelete="SET NULL"), nullable=True
    )
    last_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("correction_jobs.id", ondelete="SET NULL"), nullable=True
    )
    #: The question this finding is about, or ``""`` for the paper as a whole.
    subject: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    question_id: Mapped[str | None] = mapped_column(String(40))
    code: Mapped[str] = mapped_column(String(60), nullable=False)
    scope: Mapped[str] = mapped_column(String(20), nullable=False, default="PAPER")
    severity: Mapped[str] = mapped_column(String(20), nullable=False, default="WARNING")
    blocking: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str | None] = mapped_column(Text)
    pages: Mapped[list[int]] = mapped_column(JSON, nullable=False, default=list)
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    alignment_confidence: Mapped[float | None] = mapped_column(Float)
    #: How many runs have observed this finding.  It only ever increases, so a
    #: resolved finding that keeps recurring is visible as such.
    observed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    resolution_status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="OPEN"
    )
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolution_note: Mapped[str | None] = mapped_column(Text)
    #: The decision itself, distinct from the status vocabulary above.
    disposition: Mapped[str | None] = mapped_column(String(32))
    #: The exact source inputs (paper, scheme, blueprint, extractor, finding) as
    #: a stable hash.  It is the finding's identity: a changed paper creates a
    #: new row instead of reviving a dismissal that belonged to other evidence.
    source_identity: Mapped[str] = mapped_column(String(64), nullable=False)
    #: A hash of the exact source inputs this finding was observed against.  A
    #: false positive or an accepted exception suppresses only an identical key.
    suppression_key: Mapped[str | None] = mapped_column(String(64))
    #: The scheme version a ``FIXED_DEFECT`` refers to; it is never assumed valid.
    corrected_scheme_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "mark_scheme_versions.id",
            ondelete="SET NULL",
            name="fk_reconciliation_corrected_scheme",
        )
    )


class ReviewDecision(UUIDPrimaryKey, TenantScoped, Base):
    __tablename__ = "review_decisions"

    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("correction_jobs.id", ondelete="CASCADE"), nullable=False
    )
    question_id: Mapped[str] = mapped_column(String(40), nullable=False)
    requested_reason: Mapped[str] = mapped_column(Text, nullable=False)
    mode: Mapped[str] = mapped_column(String(20), nullable=False, default="BALANCED")
    independent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    first_award: Mapped[int | None] = mapped_column(Integer)
    second_award: Mapped[int | None] = mapped_column(Integer)
    outcome: Mapped[str | None] = mapped_column(String(40))
    decided_by: Mapped[str | None] = mapped_column(String(120))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class ProviderContributor(UUIDPrimaryKey, TimestampMixin, Base):
    """An independent person who lent API keys to the platform.

    A contributor is not a tenant and not a role: the keys they lend belong to
    an external Google Cloud account, and the platform's job is to keep the
    contribution attributable, revocable and consent-bound.  ``user_id`` is the
    Aetrix account that may act on the contribution (register keys, withdraw
    them); it is nullable because a contributor can exist before they sign in.

    Status is the single source of truth for eligibility:

    * ``ACTIVE``    — keys may be leased.
    * ``SUSPENDED`` — keys are disabled but the ciphertext is kept, so the
      contribution can be reinstated without asking for the secret again.
    * ``WITHDRAWN`` — the contributor took the keys back.  Ciphertext is
      destroyed and status never returns to ACTIVE; a new contribution is a new
      row.
    """

    __tablename__ = "provider_contributors"
    __table_args__ = (
        CheckConstraint("status IN ('ACTIVE','SUSPENDED','WITHDRAWN')", name="status"),
        UniqueConstraint("user_id", name="uq_provider_contributor_user"),
        Index("ix_provider_contributor_status", "status"),
    )

    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    contact_email: Mapped[str | None] = mapped_column(String(320))
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="ACTIVE")
    #: The agreement the contributor accepted, and when.  Consent is a record,
    #: not a checkbox that disappears with the form.
    consent_version: Mapped[str] = mapped_column(String(40), nullable=False)
    consent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consent_reference: Mapped[str | None] = mapped_column(String(200))
    status_reason: Mapped[str | None] = mapped_column(String(300))
    suspended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


#: The three states of a credential's Google Cloud project identity.
#: ``VERIFIED`` comes only from Google Resource Manager, ``DECLARED`` from an
#: audited administrator assertion, and anything else is unestablished.  This is
#: *evidence about Google's meter*, not the Aetrix accounting unit: an
#: unestablished project makes Google-level capacity UNKNOWN, and it never makes
#: the credential unusable as its own Aetrix pool.
PROJECT_IDENTITY_VERIFIED = "VERIFIED"
PROJECT_IDENTITY_DECLARED = "DECLARED"
PROJECT_IDENTITY_UNVERIFIED = "PROJECT_IDENTITY_UNVERIFIED"
ESTABLISHED_PROJECT_IDENTITIES = (
    PROJECT_IDENTITY_VERIFIED,
    PROJECT_IDENTITY_DECLARED,
)

#: Every credential is its own operational pool.  The prefix is part of the
#: stored value so a dashboard can tell an Aetrix pool from a Google project.
POOL_ID_PREFIX = "gemini-key-"

#: What Aetrix can say about the *Google* allowance behind a credential:
#: ``KNOWN`` (an established project, a configured limit, no active quota
#: quarantine), ``EXHAUSTED`` (Google returned a quota refusal and the key is
#: quarantined), ``UNKNOWN`` (no established project, so per-project capacity
#: cannot be stated at all).
GOOGLE_QUOTA_KNOWN = "KNOWN"
GOOGLE_QUOTA_EXHAUSTED = "EXHAUSTED"
GOOGLE_QUOTA_UNKNOWN = "UNKNOWN"


class ProviderCredential(UUIDPrimaryKey, TimestampMixin, Base):
    """One Gemini API key, and therefore one Aetrix credential pool.

    ``pool_id`` is ``gemini-key-{id}`` and is the unit of *Aetrix* accounting:
    reservations, budgets, quarantine and failure counters are kept per pool, so
    fifteen lent keys can each be observed and enabled on their own.

    Aetrix pools are **not** evidence of separate Google Cloud projects.  Google
    may meter several API keys under one project, so ``project_id`` and
    ``project_identity`` remain the only statement about Google's own meter, and
    when the identity is unestablished the Google allowance behind a pool is
    ``UNKNOWN``.  ``project_id`` is never derived from the key itself.

    ``contributor_id`` is null for a key the platform owns itself; a null is an
    explicit "platform-provisioned", never an unattributed contribution.  The
    ownership chain is contributor -> credential pool -> (possibly shared)
    Google Cloud project -> model quota.
    """

    __tablename__ = "provider_credentials"
    __table_args__ = (
        CheckConstraint(
            # This is credential validity only.  A timeout, quota rejection or
            # provider 5xx does not make a key invalid or healthy; those are
            # operational outcomes recorded in the usage ledger.
            "health IN ('HEALTHY','INVALID','DISABLED','UNKNOWN')",
            name="health",
        ),
        CheckConstraint("tier IN ('FREE','PAID','UNKNOWN')", name="tier"),
        CheckConstraint("auth_type IN ('api_key','oauth')", name="auth_type"),
        UniqueConstraint("key_fingerprint", name="uq_provider_credential_fingerprint"),
        UniqueConstraint("pool_id", name="uq_provider_credential_pool_id"),
        CheckConstraint(
            "pool_id LIKE 'gemini-key-%'", name="pool_id"
        ),
        CheckConstraint(
            "cooldown_kind IS NULL OR cooldown_kind IN ('QUOTA','AUTH')",
            name="cooldown_kind",
        ),
        Index("ix_provider_credential_project", "project_id"),
        Index("ix_provider_credential_project_health", "project_id", "health"),
        Index("ix_provider_credential_project_identity", "project_identity"),
        CheckConstraint(
            "project_identity IN "
            "('VERIFIED','DECLARED','PROJECT_IDENTITY_UNVERIFIED')",
            name="project_identity",
        ),
        Index("ix_provider_credential_contributor", "contributor_id"),
        Index("ix_provider_credential_cooldown", "cooldown_until"),
    )

    contributor_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("provider_contributors.id", ondelete="SET NULL"), nullable=True
    )
    #: Set when a contributor withdraws a key or an administrator revokes it.
    #: The row is kept because the usage ledger must keep its provenance.
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_reason: Mapped[str | None] = mapped_column(String(300))

    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True, index=True
    )
    #: The Aetrix operational pool, ``gemini-key-{id}``.  Never a Google project
    #: id and never shared between credentials.
    pool_id: Mapped[str] = mapped_column(String(64), nullable=False)
    #: Google Cloud project id (or a legacy pooled label for keys with no
    #: established project).  Shared by keys when Google meters them together.
    project_id: Mapped[str] = mapped_column(String(100), nullable=False)
    #: Whether that id is established (see ``app.services.project_identity``).
    #: ``PROJECT_IDENTITY_UNVERIFIED`` means nobody has asserted it: Google-level
    #: capacity for this key is UNKNOWN.  The key is still a usable Aetrix pool.
    project_identity: Mapped[str] = mapped_column(
        String(40), nullable=False, default=PROJECT_IDENTITY_UNVERIFIED
    )
    project_identity_reason: Mapped[str | None] = mapped_column(String(300))
    project_identity_declared_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    project_identity_declared_by: Mapped[str | None] = mapped_column(String(200))
    auth_type: Mapped[str] = mapped_column(String(20), nullable=False, default="api_key")
    #: FREE / PAID / UNKNOWN.  UNKNOWN is never upgraded by guessing.
    tier: Mapped[str] = mapped_column(String(20), nullable=False, default="UNKNOWN")
    account_label: Mapped[str] = mapped_column(String(120), nullable=False)
    key_fingerprint: Mapped[str] = mapped_column(String(32), nullable=False)
    encrypted_secret: Mapped[str] = mapped_column(Text, nullable=False)
    model_access: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    budget: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    health: Mapped[str] = mapped_column(String(20), nullable=False, default="UNKNOWN")
    #: When the pool may be leased again after a quota refusal or a refusal of
    #: its credential.  Quarantine is per pool, never per Google project.
    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: Why the cooldown exists.  ``QUOTA`` makes Google quota ``EXHAUSTED``;
    #: ``AUTH`` accompanies an ``INVALID`` health verdict.
    cooldown_kind: Mapped[str | None] = mapped_column(String(20))
    #: Consecutive failed attempts since the last success, reset by one success.
    #: A count, not a verdict: only a 401 changes ``health``.
    consecutive_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    #: The last time Google said this pool's allowance was exhausted, and the
    #: reason it gave, preserved verbatim so an operator can act on it.
    last_quota_exhausted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    last_quota_reason: Mapped[str | None] = mapped_column(String(300))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_failure_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_failure_status: Mapped[int | None] = mapped_column(Integer)
    last_validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(400))


class ProviderModelSelection(UUIDPrimaryKey, Base):
    """The model an operator chose for one correction role.

    Stored rather than read from the environment so a change is auditable and
    effective without a redeploy.  The row is platform-wide: which models a
    credential can reach is a Google Cloud project property, but which role the
    engine uses is not.  ``role`` is one of primary, review, lightweight.
    """

    __tablename__ = "provider_model_selections"
    __table_args__ = (
        CheckConstraint(
            "role IN ('primary','review','lightweight')", name="role"
        ),
        UniqueConstraint("role", name="uq_provider_model_selection_role"),
    )

    role: Mapped[str] = mapped_column(String(20), nullable=False)
    model: Mapped[str] = mapped_column(String(120), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    updated_by: Mapped[str | None] = mapped_column(String(200))


class ProviderUsage(UUIDPrimaryKey, Base):
    """The append-only ledger of Aetrix-recorded provider calls.

    ``project_id`` is denormalised so a project's consumption can be aggregated
    without joining every credential, and so history survives a key being
    deleted.  ``contributor_id`` is denormalised for the same reason: a
    contribution statistic must survive the key being retired.  It is Aetrix's
    own record; Google's console remains the only authoritative source for what
    Google billed.
    """

    __tablename__ = "provider_usage"
    __table_args__ = (
        Index("ix_provider_usage_tenant_created", "tenant_id", "created_at"),
        Index("ix_provider_usage_job", "job_id"),
        Index("ix_provider_usage_project_created", "project_id", "created_at"),
        Index("ix_provider_usage_model_created", "model", "created_at"),
        Index("ix_provider_usage_contributor_created", "contributor_id", "created_at"),
        Index(
            "ix_provider_usage_failure_created",
            "created_at",
            postgresql_where=text("success = false"),
        ),
    )

    contributor_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("provider_contributors.id", ondelete="SET NULL"), nullable=True
    )

    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True
    )
    credential_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("provider_credentials.id", ondelete="SET NULL"), nullable=True
    )
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("correction_jobs.id", ondelete="SET NULL"), nullable=True
    )
    project_id: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    provider: Mapped[str] = mapped_column(String(40), nullable=False, default="google")
    model: Mapped[str] = mapped_column(String(120), nullable=False)
    purpose: Mapped[str] = mapped_column(String(40), nullable=False)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    prompt_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("prompt_versions.id", ondelete="SET NULL"), nullable=True
    )
    cached_tokens: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    reported: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    request_id: Mapped[str | None] = mapped_column(String(120))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    #: Time spent waiting for a credential lease and its quota reservation,
    #: including any wait for a concurrent worker's brief bookkeeping.  Provider
    #: latency is a separate number: queue time is Aetrix's own contention.
    queue_wait_ms: Mapped[int | None] = mapped_column(Integer)
    http_status: Mapped[int | None] = mapped_column(Integer)
    error_class: Mapped[str | None] = mapped_column(String(80))
    #: Diagnostic detail.  Historical rows keep nulls because the ledger is
    #: append-only; the API derives a category from error_class for those rows.
    error_category: Mapped[str | None] = mapped_column(String(40))
    provider_code: Mapped[str | None] = mapped_column(String(80))
    provider_message: Mapped[str | None] = mapped_column(String(300))
    reached_provider: Mapped[bool | None] = mapped_column(Boolean)
    finish_reason: Mapped[str | None] = mapped_column(String(40))
    #: The correction role whose chain this attempt belongs to (primary, review,
    #: lightweight).  Null on historical rows, which had one model per role.
    model_role: Mapped[str | None] = mapped_column(String(20))
    #: Zero-based position of this model in that role's ordered chain.  A row's
    #: position is what makes a fallback visible after the fact.
    model_chain_position: Mapped[int | None] = mapped_column(Integer)
    #: Zero-based attempt number within this model, so a retry and a fallback are
    #: distinguishable without reading two rows together.
    attempt_index: Mapped[int | None] = mapped_column(Integer)
    #: What the routing policy did after this attempt: SUCCESS,
    #: RETRY_SAME_MODEL, ROTATE_CREDENTIAL, NEXT_MODEL or STOP.
    routing_decision: Mapped[str | None] = mapped_column(String(40))
    #: KNOWN when a configured rate produced ``cost_usd``; COST_UNKNOWN when the
    #: model has no configured price.  Never a made-up zero.
    cost_status: Mapped[str | None] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class AuditEvent(UUIDPrimaryKey, Base):
    __tablename__ = "audit_events"
    __table_args__ = (
        Index("ix_audit_tenant_created", "tenant_id", "created_at"),
        Index("ix_audit_entity", "entity_type", "entity_id"),
        CheckConstraint("actor_type IN ('USER','SYSTEM','WORKER')", name="actor_type"),
    )

    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True
    )
    actor_type: Mapped[str] = mapped_column(String(20), nullable=False)
    actor_id: Mapped[str | None] = mapped_column(String(200))
    #: The actor's name as it was when the event was written. Auditors must still
    #: be able to read a decision after the person who made it has been removed.
    actor_label: Mapped[str | None] = mapped_column(String(320))
    action: Mapped[str] = mapped_column(String(120), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(80), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(200), nullable=False)
    before_hash: Mapped[str | None] = mapped_column(String(64))
    after_hash: Mapped[str | None] = mapped_column(String(64))
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    request_id: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class PlatformAuditEvent(UUIDPrimaryKey, Base):
    """A platform-level administrative action, recorded outside any tenant.

    ``audit_events`` is tenant-scoped, and a platform account action has no
    single tenant: listing every account, changing a platform role or suspending
    an identity crosses workspaces.  This table is append-only at the database
    layer (migration 0016 adds the same update guard the tenant ledgers use), and
    it stores identifiers and decisions only — never a credential or a token.
    """

    __tablename__ = "platform_audit_events"
    __table_args__ = (
        Index("ix_platform_audit_target", "target_subject", "created_at"),
        Index("ix_platform_audit_created", "created_at"),
        Index("ix_platform_audit_action", "action", "created_at"),
    )

    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True))
    actor_subject: Mapped[str] = mapped_column(String(200), nullable=False)
    actor_platform_role: Mapped[str] = mapped_column(String(20), nullable=False)
    action: Mapped[str] = mapped_column(String(120), nullable=False)
    target_subject: Mapped[str] = mapped_column(String(200), nullable=False)
    target_email: Mapped[str | None] = mapped_column(String(320))
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    request_id: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class PromptVersion(UUIDPrimaryKey, Base):
    __tablename__ = "prompt_versions"
    __table_args__ = (UniqueConstraint("prompt_id", "version", name="uq_prompt_identity"),)

    prompt_id: Mapped[str] = mapped_column(String(120), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    path: Mapped[str] = mapped_column(String(500), nullable=False)
    model_role: Mapped[str] = mapped_column(String(40), nullable=False, default="primary")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class ModelVersion(UUIDPrimaryKey, Base):
    __tablename__ = "model_versions"
    __table_args__ = (UniqueConstraint("provider", "model_id", "role", name="uq_model_identity"),)

    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    model_id: Mapped[str] = mapped_column(String(120), nullable=False)
    role: Mapped[str] = mapped_column(String(40), nullable=False)
    capabilities: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class CohortAnalysis(UUIDPrimaryKey, TenantScoped, Base):
    __tablename__ = "cohort_analyses"
    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING','RUNNING','COMPLETED','FAILED','INSUFFICIENT_COHORT')",
            name="status",
        ),
    )

    assignment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="PENDING")
    cohort_size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    report: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class LearningFeedback(UUIDPrimaryKey, TenantScoped, Base):
    __tablename__ = "learning_feedback"
    __table_args__ = (
        CheckConstraint("original_mark >= 0 AND revised_mark >= 0", name="marks_non_negative"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("correction_jobs.id", ondelete="CASCADE"), nullable=False
    )
    question_id: Mapped[str] = mapped_column(String(40), nullable=False)
    criterion_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("marking_criteria.id", ondelete="SET NULL"), nullable=True
    )
    original_mark: Mapped[int] = mapped_column(Integer, nullable=False)
    revised_mark: Mapped[int] = mapped_column(Integer, nullable=False)
    original_explanation: Mapped[str | None] = mapped_column(Text)
    teacher_explanation: Mapped[str | None] = mapped_column(Text)
    engine_version: Mapped[str] = mapped_column(String(40), nullable=False)
    model_version: Mapped[str | None] = mapped_column(String(120))
    approved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class JobApproval(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    """A named person's decision that a job's marks are final.

    Approval is deliberately a separate record from the correction job: the
    engine finishing a marking run is not the same event as a teacher accepting
    its output, and the gradebook must be able to say which one happened.
    """

    __tablename__ = "job_approvals"
    __table_args__ = (
        UniqueConstraint("job_id", name="uq_job_approval_job"),
        CheckConstraint("approved_marks >= 0", name="approved_marks_non_negative"),
        CheckConstraint("total_marks >= 0", name="total_marks_non_negative"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("correction_jobs.id", ondelete="CASCADE"), nullable=False
    )
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    #: The approver as they were named at the time, so the record survives the
    #: account being removed.
    approved_by_label: Mapped[str | None] = mapped_column(String(320))
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    approved_marks: Mapped[int] = mapped_column(Integer, nullable=False)
    total_marks: Mapped[int] = mapped_column(Integer, nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
    record_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class EngineRun(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    """One stage of one execution, recorded as it happened.

    Provenance is written per stage rather than inferred from the final marks,
    so a job can say which engine and prompt produced it, and whether a guard
    or a recovery step changed what would otherwise have been stored.
    """

    __tablename__ = "engine_runs"
    __table_args__ = (Index("ix_engine_runs_job", "job_id"),)

    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("correction_jobs.id", ondelete="CASCADE"), nullable=False
    )
    engine_name: Mapped[str] = mapped_column(String(40), nullable=False)
    engine_version: Mapped[str] = mapped_column(String(40), nullable=False)
    prompt_version: Mapped[str | None] = mapped_column(String(80))
    stage: Mapped[str] = mapped_column(String(40), nullable=False)
    outcome: Mapped[str] = mapped_column(String(40), nullable=False)
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)


class GradeBoundary(UUIDPrimaryKey, TimestampMixin, Base):
    """A configurable percentage boundary for one qualification sitting.

    Present so a grade is a lookup against stated boundaries for a named
    specification and session, never a percentage band presented as an official
    Edexcel grade.  Nothing writes to it yet; grading is a later slice.
    """

    __tablename__ = "grade_boundaries"
    __table_args__ = (
        UniqueConstraint(
            "qualification", "session", "specification", "grade", name="uq_grade_boundary"
        ),
        CheckConstraint(
            "min_percent >= 0 AND min_percent <= 100", name="min_percent_range"
        ),
    )

    qualification: Mapped[str] = mapped_column(String(120), nullable=False)
    session: Mapped[str] = mapped_column(String(80), nullable=False)
    specification: Mapped[str] = mapped_column(String(80), nullable=False)
    grade: Mapped[str] = mapped_column(String(8), nullable=False)
    min_percent: Mapped[float] = mapped_column(Float, nullable=False)
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="operator")


class Invitation(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    """A deliberate grant of one workspace role to one verified email address.

    Provisioning is invitation-only.  An authenticated subject with no ``users``
    row is refused (``PROVISIONING_REQUIRED``) unless a live invitation matches
    the verified email claim, so no one can create a workspace membership by
    signing in.  ``PLATFORM_OWNER`` is deliberately absent from the vocabulary:
    platform ownership is assigned by the operator CLI, never by an invitation.

    ``token_hash`` stores a SHA-256 of a one-time acceptance code.  The code is
    returned exactly once, when the invitation is created, so an invitee whose
    Google address differs from the invited address can still accept it.  The
    plaintext is never stored.
    """

    __tablename__ = "invitations"
    __table_args__ = (
        CheckConstraint(
            "role IN ('OWNER','ADMIN','TEACHER','REVIEWER','VIEWER')", name="role"
        ),
        CheckConstraint(
            "status IN ('PENDING','ACCEPTED','REVOKED')", name="status"
        ),
        UniqueConstraint("token_hash", name="uq_invitation_token"),
        Index("ix_invitation_email_status", "email", "status"),
        Index("ix_invitation_tenant_status", "tenant_id", "status"),
    )

    email: Mapped[str] = mapped_column(String(320), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="PENDING")
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    invited_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    accepted_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoke_reason: Mapped[str | None] = mapped_column(String(300))
    note: Mapped[str | None] = mapped_column(String(300))


class SchoolClass(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    """A teaching group inside one workspace.

    Classes are workspace-owned records, not Google Classroom mirrors: the
    Classroom integration lists courses and does not import rosters into these
    rows, so nothing here claims a synced course.  A class name is unique within
    its workspace only.
    """

    __tablename__ = "classes"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_classes_tenant_name"),
    )

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    year_group: Mapped[str | None] = mapped_column(String(40))


class ClassroomClass(UUIDPrimaryKey, TimestampMixin, Base):
    """A Google Classroom course known to the platform.

    This is a platform-level inventory, not a workspace-owned class.  A course
    enters it either through an operator's explicit record or a connected
    workspace's successful Google Classroom course sync.  Only the sync path
    writes ``VERIFIED`` and ``synced_at``; an operator-recorded row remains
    ``UNVERIFIED`` until Google actually lists it.
    """

    __tablename__ = "classroom_classes"
    __table_args__ = (
        UniqueConstraint("course_id", name="uq_classroom_classes_course"),
        CheckConstraint(
            "course_state IN ('ACTIVE','ARCHIVED','DELETED')", name="course_state"
        ),
        CheckConstraint(
            "verification IN ('UNVERIFIED','VERIFIED')", name="verification"
        ),
    )

    course_id: Mapped[str] = mapped_column(String(200), nullable=False)
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    section: Mapped[str | None] = mapped_column(String(200))
    course_state: Mapped[str] = mapped_column(String(20), nullable=False, default="ACTIVE")
    verification: Mapped[str] = mapped_column(
        String(20), nullable=False, default="UNVERIFIED"
    )
    source: Mapped[str] = mapped_column(
        String(40), nullable=False, default="operator_recorded"
    )
    owner_email: Mapped[str | None] = mapped_column(String(320))
    #: The classroom teacher Google reports for the course, when it does.
    teacher_name: Mapped[str | None] = mapped_column(String(300))
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by_subject: Mapped[str] = mapped_column(String(200), nullable=False)


class ClassroomAllocation(UUIDPrimaryKey, TimestampMixin, Base):
    """One workspace's ownership of one Classroom course, with its history.

    A release does not delete the row: the released allocation remains as the
    audit trail, and a reassignment creates a new row pointing at the one it
    replaced.  The partial unique index on ``classroom_class_id`` for ACTIVE rows
    is the database's guarantee that one course has at most one owner, even if
    two operators allocate it at the same moment.
    """

    __tablename__ = "classroom_allocations"
    __table_args__ = (
        CheckConstraint("status IN ('ACTIVE','RELEASED')", name="status"),
        CheckConstraint("origin IN ('ALLOCATE','REASSIGN')", name="origin"),
        CheckConstraint(
            "(status = 'ACTIVE' AND released_at IS NULL) OR "
            "(status = 'RELEASED' AND released_at IS NOT NULL)",
            name="released_state",
        ),
        Index(
            "uq_classroom_allocations_active_class",
            "classroom_class_id",
            unique=True,
            postgresql_where=text("status = 'ACTIVE'"),
        ),
        Index(
            "ix_classroom_allocations_workspace_status",
            "workspace_id",
            "status",
        ),
        Index(
            "ix_classroom_allocations_class_allocated",
            "classroom_class_id",
            "allocated_at",
        ),
    )

    classroom_class_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("classroom_classes.id", ondelete="RESTRICT"), nullable=False
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False
    )
    #: Snapshots keep the history readable after a rename or workspace removal.
    course_id: Mapped[str] = mapped_column(String(200), nullable=False)
    class_name: Mapped[str] = mapped_column(String(300), nullable=False)
    workspace_name: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="ACTIVE")
    origin: Mapped[str] = mapped_column(String(20), nullable=False, default="ALLOCATE")
    allocated_by_subject: Mapped[str] = mapped_column(String(200), nullable=False)
    allocated_by_label: Mapped[str | None] = mapped_column(String(320))
    allocated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    released_by_subject: Mapped[str | None] = mapped_column(String(200))
    released_by_label: Mapped[str | None] = mapped_column(String(320))
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    release_reason: Mapped[str | None] = mapped_column(String(500))
    reason: Mapped[str | None] = mapped_column(String(500))
    previous_allocation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("classroom_allocations.id", ondelete="SET NULL"), nullable=True
    )


class ClassroomClassAssignment(UUIDPrimaryKey, TimestampMixin, Base):
    """A person explicitly assigned to one allocated Classroom course.

    Workspace membership is not class access.  A TEACHER or REVIEWER sees a
    course only while an assignment row points at the allocation that is still
    ACTIVE for their workspace.  OWNER, ADMIN and PLATFORM_OWNER manage the
    workspace without needing a row, and a VIEWER is not assignable.

    The row is deleted when the assignment is withdrawn; the audit event keeps
    the history.  A release of the underlying allocation revokes access
    immediately because every read joins the ACTIVE allocation.
    """

    __tablename__ = "classroom_class_assignments"
    __table_args__ = (
        UniqueConstraint(
            "allocation_id", "user_id", name="uq_classroom_assignment_allocation_user"
        ),
        Index("ix_classroom_assignment_workspace_user", "workspace_id", "user_id"),
        Index("ix_classroom_assignment_allocation", "allocation_id"),
    )

    allocation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("classroom_allocations.id", ondelete="CASCADE"), nullable=False
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    assigned_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    assigned_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class ClassroomConnection(UUIDPrimaryKey, TimestampMixin, Base):
    """The platform's single Google Classroom authorisation.

    There is exactly one connection, owned by platform administration: the
    central Google account performs every Classroom read and write, so no
    teacher authorises a personal account.  ``connection_key`` is the
    singleton discriminator (``platform``); existing workspace-scoped rows from
    the earlier per-tenant design are retained as history with a NULL key and
    their tokens discarded.

    Both tokens are encrypted with the configured Fernet key; no API response,
    log or model representation returns them.  ``RECONNECT_REQUIRED`` is a real
    state: Google revoked or invalidated the grant, the ciphertext was discarded,
    and an administrator must authorize again.  A transient Google failure does
    not revoke the connection.
    """

    __tablename__ = "classroom_connections"
    __table_args__ = (
        UniqueConstraint(
            "connection_key", name="uq_classroom_connections_connection_key"
        ),
        Index("ix_classroom_connections_tenant_id", "tenant_id"),
        CheckConstraint(
            "status IN ('CONNECTED','RECONNECT_REQUIRED')", name="status"
        ),
        CheckConstraint(
            "last_sync_status IS NULL OR "
            "last_sync_status IN ('SUCCEEDED','FAILED')",
            name="last_sync_status",
        ),
    )

    #: ``platform`` for the central connection; NULL on retained history rows.
    connection_key: Mapped[str | None] = mapped_column(String(40))
    #: NULL for the platform connection; kept on legacy workspace rows so their
    #: audit trail still says which workspace previously held the grant.
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tenants.id", ondelete="SET NULL"), nullable=True
    )
    encrypted_access_token: Mapped[str | None] = mapped_column(Text)
    encrypted_refresh_token: Mapped[str | None] = mapped_column(Text)
    access_token_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    scopes: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    #: The scopes the integration currently needs.  Kept beside the granted set
    #: so a deployment that widens its requirement asks for consent again
    #: instead of silently failing a course-work read.
    requested_scopes: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list
    )
    #: Fail closed: a row inserted without an explicit status must not look
    #: usable, so the default is the state that demands a new authorisation.
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="RECONNECT_REQUIRED"
    )
    connected_by_subject: Mapped[str] = mapped_column(String(200), nullable=False)
    connected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    #: Google's own identity for the central account, read from userinfo with
    #: the ``openid`` scope.  Never a token, never a guess.
    connected_account_email: Mapped[str | None] = mapped_column(String(320))
    connected_account_name: Mapped[str | None] = mapped_column(String(200))
    last_refresh_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_sync_status: Mapped[str | None] = mapped_column(String(30))
    last_sync_counts: Mapped[dict[str, int]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    last_error_code: Mapped[str | None] = mapped_column(String(80))
    last_error_message: Mapped[str | None] = mapped_column(String(500))


class Student(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    """A roster entry belonging to one workspace.

    ``student_ref`` is the teacher's own identifier (admission number, class
    list position) and is unique per workspace.  ``class_id`` is nullable so a
    student survives their class being deleted rather than disappearing with it.
    """

    __tablename__ = "students"
    __table_args__ = (
        UniqueConstraint("tenant_id", "student_ref", name="uq_students_tenant_ref"),
        Index("ix_students_tenant_class", "tenant_id", "class_id"),
    )

    class_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("classes.id", ondelete="SET NULL"), nullable=True
    )
    student_ref: Mapped[str] = mapped_column(String(120), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(200))


# -- Google Cloud quota synchronisation ------------------------------------
#
# These tables are platform infrastructure, not tenant data: a project's quota
# belongs to the fleet, and no workspace may read another workspace's provider
# accounts.  ``project_id`` is the operator-declared identifier, preserved
# verbatim; Google's own identity response is stored beside it, never used to
# rewrite it.  Snapshots hold only current observations, so a quota Google no
# longer exposes disappears on the next successful sync instead of lingering as
# a fabricated limit.


GOOGLE_PROJECT_STATUSES = (
    "'VERIFIED','NOT_FOUND','PERMISSION_DENIED','ERROR','UNVERIFIABLE','UNVERIFIED'"
)


class GoogleCloudProject(TimestampMixin, Base):
    __tablename__ = "google_cloud_projects"
    __table_args__ = (
        CheckConstraint(
            f"verification_status IN ({GOOGLE_PROJECT_STATUSES})",
            name="verification_status",
        ),
    )

    project_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    #: Google's project number and display name, read from Resource Manager.
    project_number: Mapped[str | None] = mapped_column(String(32))
    display_name: Mapped[str | None] = mapped_column(String(200))
    lifecycle_state: Mapped[str | None] = mapped_column(String(40))
    verification_status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="UNVERIFIED"
    )
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: Last sync that read Cloud Quotas.  Verification alone does not set this.
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[str | None] = mapped_column(String(80))
    last_error_message: Mapped[str | None] = mapped_column(String(500))
    quota_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: Service Usage reports which required APIs are enabled, when readable.
    #: ``None`` means "not checked", never "none enabled".
    enabled_services: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    services_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class GoogleCloudQuotaSnapshot(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "google_cloud_quota_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "quota_id",
            "dimensions_key",
            name="uq_google_quota_snapshot",
        ),
        Index("ix_google_quota_snapshot_project", "project_id"),
        CheckConstraint(
            "limit_source IN ('CLOUD_QUOTAS','CLOUD_MONITORING','UNAVAILABLE')",
            name="limit_source",
        ),
        CheckConstraint(
            "usage_source IN ('CLOUD_MONITORING','NOT_EXPOSED')",
            name="usage_source",
        ),
    )

    project_id: Mapped[str] = mapped_column(
        ForeignKey("google_cloud_projects.project_id", ondelete="CASCADE"),
        nullable=False,
    )
    quota_id: Mapped[str] = mapped_column(String(200), nullable=False)
    metric: Mapped[str] = mapped_column(String(300), nullable=False)
    service: Mapped[str] = mapped_column(String(200), nullable=False)
    metric_display_name: Mapped[str | None] = mapped_column(String(300))
    quota_display_name: Mapped[str | None] = mapped_column(String(300))
    unit: Mapped[str | None] = mapped_column(String(80))
    refresh_interval: Mapped[str | None] = mapped_column(String(80))
    #: Only what Google returned; Aetrix never infers a reset instant.
    reset_time: Mapped[str | None] = mapped_column(String(80))
    container_type: Mapped[str | None] = mapped_column(String(40))
    is_precise: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    #: Dimension names Google declares (for example ``model``) and the values
    #: this row describes.  ``-1`` limits are Google's "unlimited" sentinel.
    dimensions: Mapped[dict[str, str]] = mapped_column(JSON, nullable=False, default=dict)
    dimensions_key: Mapped[str] = mapped_column(String(32), nullable=False)
    limit_value: Mapped[Decimal | None] = mapped_column(Numeric(30, 4), nullable=True)
    limit_source: Mapped[str] = mapped_column(
        String(30), nullable=False, default="UNAVAILABLE"
    )
    usage_value: Mapped[Decimal | None] = mapped_column(Numeric(30, 4), nullable=True)
    usage_metric: Mapped[str | None] = mapped_column(String(300))
    usage_source: Mapped[str] = mapped_column(
        String(30), nullable=False, default="NOT_EXPOSED"
    )
    usage_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    exceeded_value: Mapped[Decimal | None] = mapped_column(Numeric(30, 4), nullable=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class GoogleCloudSyncRun(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "google_cloud_sync_runs"
    __table_args__ = (
        CheckConstraint("trigger IN ('MANUAL','SCHEDULED')", name="trigger"),
        CheckConstraint(
            "status IN ('SUCCEEDED','PARTIAL','FAILED')", name="status"
        ),
        Index("ix_google_quota_run_project", "project_id", "started_at"),
    )

    project_id: Mapped[str] = mapped_column(
        ForeignKey("google_cloud_projects.project_id", ondelete="CASCADE"),
        nullable=False,
    )
    trigger: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    quota_infos: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    snapshots_written: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    api_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_code: Mapped[str | None] = mapped_column(String(80))
    error_message: Mapped[str | None] = mapped_column(String(500))


# -- Google Classroom integration -------------------------------------------
#
# The platform holds one central Google authorisation.  These tables connect
# that external world to Aetrix's own nouns without ever letting an external
# identifier stand in for tenant authorization: every row below carries its
# workspace, and every query filters on it.  External IDs are unique per
# workspace, never globally trusted, and no row is deleted when a course is
# reassigned -- the history stays with the workspace that produced it.


class ClassroomRosterEntry(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    """One Google Classroom student as seen in one allocated course.

    ``google_user_id`` is the stable external identifier and the only basis for
    matching.  A display name is never used to decide identity, so two students
    called the same thing stay two students.  ``match_source`` records how the
    Aetrix student was chosen: ``EXTERNAL_ID`` (a student whose ``student_ref``
    is the Google id), ``CREATED`` (Aetrix created a student for this person),
    or ``MANUAL`` (a teacher resolved the identity explicitly).
    """

    __tablename__ = "classroom_roster_entries"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "course_id", "google_user_id", name="uq_roster_entry_google"
        ),
        UniqueConstraint(
            "tenant_id", "course_id", "student_id", name="uq_roster_entry_student"
        ),
        CheckConstraint("status IN ('ACTIVE','REMOVED')", name="status"),
        CheckConstraint(
            "match_source IN ('EXTERNAL_ID','CREATED','MANUAL')", name="match_source"
        ),
        Index("ix_roster_entry_course_status", "course_id", "status"),
        Index("ix_roster_entry_student", "student_id"),
    )

    course_id: Mapped[str] = mapped_column(String(200), nullable=False)
    google_user_id: Mapped[str] = mapped_column(String(200), nullable=False)
    student_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), nullable=False
    )
    full_name: Mapped[str | None] = mapped_column(String(300))
    #: Google only exposes an address when the profile-email scope was granted.
    email: Mapped[str | None] = mapped_column(String(320))
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="ACTIVE")
    match_source: Mapped[str] = mapped_column(String(20), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class ClassroomCourseworkLink(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    """An Aetrix assignment and its Google Classroom coursework representation.

    They are deliberately separate things.  The Aetrix assignment owns the
    marking configuration; this row records whether that assignment has an
    external counterpart, its ``coursework_id``, and every publication attempt.
    ``state`` moves ``DRAFT -> PUBLISHING -> PUBLISHED`` or ``FAILED``; a
    published row is never republished, so a retried request cannot create a
    second Classroom assignment.
    """

    __tablename__ = "classroom_coursework_links"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "assignment_id", name="uq_coursework_link_assignment"
        ),
        UniqueConstraint(
            "tenant_id", "coursework_id", name="uq_coursework_link_coursework"
        ),
        CheckConstraint(
            "state IN ('DRAFT','PUBLISHING','PUBLISHED','FAILED')", name="state"
        ),
        Index("ix_coursework_link_course", "tenant_id", "course_id"),
        Index("ix_coursework_link_class", "classroom_class_id"),
    )

    assignment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False
    )
    classroom_class_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("classroom_classes.id", ondelete="RESTRICT"), nullable=False
    )
    course_id: Mapped[str] = mapped_column(String(200), nullable=False)
    coursework_id: Mapped[str | None] = mapped_column(String(200))
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="DRAFT")
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    max_points: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    publish_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published_by_subject: Mapped[str | None] = mapped_column(String(200))
    last_error_code: Mapped[str | None] = mapped_column(String(80))
    last_error_message: Mapped[str | None] = mapped_column(String(500))


class ClassroomSubmissionLink(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    """One Google Classroom student submission and what Aetrix did with it.

    ``google_submission_id`` is unique per workspace, so re-running a
    synchronization cannot ingest the same work twice.  ``submission_id`` and
    ``document_id`` stay NULL until ingestion succeeds; a failure keeps the row
    with ``state = INGEST_FAILED`` and an actionable message rather than
    dropping the student's work.
    """

    __tablename__ = "classroom_submission_links"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "google_submission_id",
            name="uq_submission_link_google",
        ),
        UniqueConstraint(
            "tenant_id",
            "coursework_link_id",
            "google_user_id",
            name="uq_submission_link_student",
        ),
        CheckConstraint(
            "state IN ('DISCOVERED','INGESTED','INGEST_FAILED','CORRECTING',"
            "'CORRECTED','WITHDRAWN')",
            name="state",
        ),
        Index("ix_submission_link_coursework", "coursework_link_id", "state"),
        Index("ix_submission_link_submission", "submission_id"),
    )

    coursework_link_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("classroom_coursework_links.id", ondelete="CASCADE"),
        nullable=False,
    )
    assignment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False
    )
    submission_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("submissions.id", ondelete="SET NULL")
    )
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("documents.id", ondelete="SET NULL")
    )
    course_id: Mapped[str] = mapped_column(String(200), nullable=False)
    coursework_id: Mapped[str] = mapped_column(String(200), nullable=False)
    google_submission_id: Mapped[str] = mapped_column(String(200), nullable=False)
    google_user_id: Mapped[str] = mapped_column(String(200), nullable=False)
    student_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("students.id", ondelete="RESTRICT"), nullable=False
    )
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="DISCOVERED")
    submission_state: Mapped[str | None] = mapped_column(String(40))
    late: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    #: Attachment metadata from Google, never the bytes: id, title, type, URL.
    attachments: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    content_hash: Mapped[str | None] = mapped_column(String(64))
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ingest_error: Mapped[str | None] = mapped_column(String(500))
    #: The correction job this external submission was marked by, if any.
    #: A re-mark creates a new job; this points at the current one.
    correction_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("correction_jobs.id", ondelete="SET NULL")
    )
    #: The approved final result.  Grade publication is impossible
    #: without all of these, so a provisional or uncertain mark can
    #: never reach Google.
    approved_total: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    approved_max: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    approved_by_subject: Mapped[str | None] = mapped_column(String(200))
    approved_by_role: Mapped[str | None] = mapped_column(String(20))
    approved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )


class ClassroomGradePublication(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    """A grade publication attempt, kept even when it fails.

    Publishing writes ``assignedGrade`` on the student submission.  Only an
    approved Aetrix result is eligible, the actor who authorised it is recorded,
    and an attempt whose outcome Google did not confirm stays ``UNKNOWN`` so a
    retry reconciles before it writes again.
    """

    __tablename__ = "classroom_grade_publications"
    __table_args__ = (
        CheckConstraint(
            "state IN ('SUCCEEDED','FAILED','UNKNOWN','CONFLICT')", name="state"
        ),
        Index(
            "ix_grade_publication_link_attempt",
            "submission_link_id",
            "created_at",
        ),
        Index("ix_grade_publication_tenant_state", "tenant_id", "state"),
    )

    submission_link_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("classroom_submission_links.id", ondelete="CASCADE"),
        nullable=False,
    )
    coursework_link_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("classroom_coursework_links.id", ondelete="CASCADE"),
        nullable=False,
    )
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    draft_grade: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    assigned_grade: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    #: The teacher or reviewer who approved the result in Aetrix.
    approved_by_subject: Mapped[str] = mapped_column(String(200), nullable=False)
    approved_by_role: Mapped[str] = mapped_column(String(20), nullable=False)
    #: The person who pressed publish; equal to the approver when they are the same.
    authorized_by_subject: Mapped[str] = mapped_column(String(200), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(500))
    external_grade_before: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    response_detail: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    error_code: Mapped[str | None] = mapped_column(String(80))
    error_message: Mapped[str | None] = mapped_column(String(500))
    attempted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ClassroomSyncRun(UUIDPrimaryKey, TimestampMixin, Base):
    """Synchronization history for course discovery, rosters and submissions.

    ``tenant_id`` is NULL for a platform-level course discovery and set for a
    workspace roster or submission run.  A run records what it attempted and
    what it achieved, including partial failure, so the interface can show the
    truth instead of a green tick.
    """

    __tablename__ = "classroom_sync_runs"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('COURSES','ROSTER','SUBMISSIONS')", name="kind"
        ),
        CheckConstraint(
            "status IN ('RUNNING','SUCCEEDED','PARTIAL','FAILED')", name="status"
        ),
        Index("ix_sync_run_tenant_kind", "tenant_id", "kind", "created_at"),
        Index("ix_sync_run_course", "course_id"),
    )

    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True, index=True
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="RUNNING")
    course_id: Mapped[str | None] = mapped_column(String(200))
    coursework_link_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("classroom_coursework_links.id", ondelete="SET NULL")
    )
    actor_subject: Mapped[str] = mapped_column(String(200), nullable=False)
    counts: Mapped[dict[str, int]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    error_code: Mapped[str | None] = mapped_column(String(80))
    error_message: Mapped[str | None] = mapped_column(String(500))
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# -- Classroom submission monitoring --------------------------------------
#
# Monitoring is deliberately a separate layer from the manual Classroom sync in
# ``services.classroom_submissions``: it keeps its own configuration, its own
# submission-version history and its own inspection results, and it writes the
# shared ``classroom_submission_links`` row only as a summary so existing
# review, approval and grade publication keep working unchanged.


class ClassroomMonitorConfig(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    """Whether one published coursework is polled, and how it is behaving.

    A row exists only for a coursework the platform has published.  Monitoring
    is off until a teacher enables it, so a deployment never starts spending
    Google or provider capacity on its own.  ``next_poll_at`` and
    ``backoff_until`` make the scheduler restart-safe: a worker that dies
    mid-cycle leaves a due time behind, not a lost submission.
    """

    __tablename__ = "classroom_monitor_configs"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "coursework_link_id", name="uq_monitor_config_coursework"
        ),
        CheckConstraint(
            "relevance_policy IN ('STRUCTURAL_ALLOW','TEXT_REQUIRED')",
            name="relevance_policy",
        ),
        Index("ix_monitor_config_due", "enabled", "paused", "next_poll_at"),
        Index("ix_monitor_config_tenant", "tenant_id"),
    )

    coursework_link_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("classroom_coursework_links.id", ondelete="CASCADE"),
        nullable=False,
    )
    assignment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    paused: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    auto_queue: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=300)
    #: Whether a readable submission with no extractable text may be marked on
    #: structural evidence alone (page count, ink coverage) or must wait for a
    #: teacher.  Handwritten work is normally scanned, so the default allows it
    #: and records that the text comparison was impossible.
    relevance_policy: Mapped[str] = mapped_column(
        String(24), nullable=False, default="STRUCTURAL_ALLOW"
    )
    next_poll_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_poll_status: Mapped[str | None] = mapped_column(String(20))
    last_poll_error: Mapped[str | None] = mapped_column(String(500))
    last_error_code: Mapped[str | None] = mapped_column(String(80))
    consecutive_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    backoff_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_counts: Mapped[dict[str, int]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    monitoring_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: The person whose enabling of monitoring authorises the automatic jobs.
    #: Every job they cause is audited against this user, and removing the user
    #: stops automatic queueing rather than acting anonymously.
    enabled_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    enabled_by_subject: Mapped[str | None] = mapped_column(String(200))


class ClassroomSubmissionVersion(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    """One immutable version of a student's Classroom work.

    A resubmission is a new row with a new ``version``.  Nothing about an
    earlier version is rewritten, so the report produced for it keeps pointing
    at the exact attachment hashes it was marked from.

    The two state machines are separate on purpose: ``state`` describes the
    submission pipeline (detected, downloaded, inspected, ready...), and
    ``correction_state`` describes the marking job.  A submission can be
    ``READY`` with a correction that is ``FAILED``; conflating them would make a
    provider outage look like unreadable work.
    """

    __tablename__ = "classroom_submission_versions"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "submission_link_id",
            "version",
            name="uq_submission_version_number",
        ),
        UniqueConstraint(
            "tenant_id",
            "submission_link_id",
            "content_hash",
            name="uq_submission_version_content",
        ),
        CheckConstraint(
            "state IN ('DETECTED','DOWNLOADING','INSPECTING','READY','IGNORED',"
            "'NEEDS_TEACHER','SUPERSEDED','FAILED')",
            name="submission_state",
        ),
        CheckConstraint(
            "correction_state IN ('NOT_QUEUED','QUEUED','PROCESSING',"
            "'REVIEW_REQUIRED','COMPLETED','FAILED')",
            name="correction_state",
        ),
        CheckConstraint(
            "eligibility IN ('PENDING','ELIGIBLE','NEEDS_TEACHER','BLOCKED')",
            name="eligibility",
        ),
        CheckConstraint(
            "relevance IN ('UNASSESSED','LIKELY_RELEVANT','POSSIBLY_UNRELATED',"
            "'INSUFFICIENT_EVIDENCE','CANNOT_DETERMINE')",
            name="relevance",
        ),
        Index("ix_submission_version_link", "submission_link_id", "version"),
        Index("ix_submission_version_state", "tenant_id", "state"),
        Index("ix_submission_version_job", "correction_job_id"),
    )

    submission_link_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("classroom_submission_links.id", ondelete="CASCADE"),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    google_update_time: Mapped[str | None] = mapped_column(String(100))
    google_state: Mapped[str | None] = mapped_column(String(40))
    #: A digest of the Google metadata that identifies this version.  Unchanged
    #: metadata is what prevents a repeated poll from downloading again.
    source_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    #: A digest of the inspected bytes, in attachment order.  This is the job's
    #: idempotency basis and the inspection-cache key.
    content_hash: Mapped[str | None] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="DETECTED")
    correction_state: Mapped[str] = mapped_column(
        String(20), nullable=False, default="NOT_QUEUED"
    )
    eligibility: Mapped[str] = mapped_column(
        String(20), nullable=False, default="PENDING"
    )
    relevance: Mapped[str] = mapped_column(
        String(24), nullable=False, default="UNASSESSED"
    )
    decision_reasons: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    inspection_summary: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    aetrix_submission_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("submissions.id", ondelete="SET NULL")
    )
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("documents.id", ondelete="SET NULL")
    )
    correction_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("correction_jobs.id", ondelete="SET NULL")
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error_code: Mapped[str | None] = mapped_column(String(80))
    last_error: Mapped[str | None] = mapped_column(String(500))
    inspected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_by_subject: Mapped[str | None] = mapped_column(String(200))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolution_note: Mapped[str | None] = mapped_column(String(500))


class ClassroomSubmissionAttachment(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    """One attachment of one submission version, in Google's order.

    External links are recorded and never fetched.  A Drive file is recorded
    with the digest of what was actually downloaded, so the mark can always be
    traced to exact bytes.
    """

    __tablename__ = "classroom_submission_attachments"
    __table_args__ = (
        UniqueConstraint("version_id", "position", name="uq_attachment_position"),
        CheckConstraint(
            "kind IN ('DRIVE_FILE','LINK','YOUTUBE_VIDEO','FORM','UNKNOWN')",
            name="attachment_kind",
        ),
        CheckConstraint(
            "status IN ('PENDING','DOWNLOADED','CONVERTED','IGNORED',"
            "'UNSUPPORTED','FAILED','REJECTED')",
            name="attachment_status",
        ),
        Index("ix_attachment_version", "version_id", "position"),
    )

    version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("classroom_submission_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    google_file_id: Mapped[str | None] = mapped_column(String(300))
    title: Mapped[str | None] = mapped_column(String(300))
    declared_mime: Mapped[str | None] = mapped_column(String(200))
    detected_mime: Mapped[str | None] = mapped_column(String(120))
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="PENDING")
    sha256: Mapped[str | None] = mapped_column(String(64))
    page_count: Mapped[int | None] = mapped_column(Integer)
    storage_key: Mapped[str | None] = mapped_column(String(500))
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("documents.id", ondelete="SET NULL")
    )
    inspection: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    reason: Mapped[str | None] = mapped_column(String(500))


class ClassroomInspectionCache(UUIDPrimaryKey, TenantScoped, Base):
    """Deterministic inspection findings, keyed by the bytes' digest.

    The cache is tenant-scoped so one workspace's content never becomes
    readable to another.  It stores the same excerpt the page rows already
    store, never the file itself.
    """

    __tablename__ = "classroom_inspection_cache"
    __table_args__ = (
        UniqueConstraint("tenant_id", "content_sha256", name="uq_inspection_sha"),
    )

    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(120), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    page_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    readable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    findings: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class ClassroomMonitorRun(UUIDPrimaryKey, TenantScoped, Base):
    """One polling cycle for one assignment, successful or not.

    Its own table rather than a ``classroom_sync_runs`` row: monitoring and the
    teacher's manual sync have different triggers, different counts and
    different retry semantics, and folding them together would make the sync
    history lie about what ran.
    """

    __tablename__ = "classroom_monitor_runs"
    __table_args__ = (
        CheckConstraint("trigger IN ('SCHEDULE','MANUAL')", name="trigger"),
        CheckConstraint(
            "status IN ('RUNNING','SUCCEEDED','PARTIAL','FAILED','SKIPPED')",
            name="status",
        ),
        Index("ix_monitor_run_tenant", "tenant_id", "started_at"),
        Index("ix_monitor_run_coursework", "coursework_link_id", "started_at"),
    )

    coursework_link_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("classroom_coursework_links.id", ondelete="CASCADE")
    )
    trigger: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="RUNNING")
    counts: Mapped[dict[str, int]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    error_code: Mapped[str | None] = mapped_column(String(80))
    error_message: Mapped[str | None] = mapped_column(String(500))
    actor_subject: Mapped[str] = mapped_column(String(200), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Conversation(UUIDPrimaryKey, TenantScoped, TimestampMixin, Base):
    """One direct thread or one workspace channel.

    ``WORKSPACE`` channels are visible to every member of the tenant that owns
    them. ``DIRECT`` threads are visible only through ``conversation_members``.
    The two unique keys are partial by construction because PostgreSQL permits
    repeated NULLs in a unique constraint.
    """

    __tablename__ = "conversations"
    __table_args__ = (
        CheckConstraint("kind IN ('DIRECT','CHANNEL')", name="kind"),
        CheckConstraint(
            "(kind = 'DIRECT' AND direct_key IS NOT NULL AND channel_key IS NULL) "
            "OR (kind = 'CHANNEL' AND channel_key IS NOT NULL AND direct_key IS NULL)",
            name="identity",
        ),
        CheckConstraint(
            "post_policy IN ('EVERYONE','MANAGERS')", name="post_policy"
        ),
        UniqueConstraint("tenant_id", "direct_key", name="uq_conversation_direct"),
        UniqueConstraint("tenant_id", "channel_key", name="uq_conversation_channel"),
        Index("ix_conversation_tenant_last", "tenant_id", "last_message_at"),
        Index("ix_conversation_tenant_archived", "tenant_id", "archived_at"),
    )

    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    direct_key: Mapped[str | None] = mapped_column(String(80))
    channel_key: Mapped[str | None] = mapped_column(String(80))
    title: Mapped[str | None] = mapped_column(String(120))
    topic: Mapped[str | None] = mapped_column(String(500))
    post_policy: Mapped[str] = mapped_column(
        String(16), nullable=False, default="EVERYONE"
    )
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: An archived channel keeps its history but is hidden from non-managers
    #: and rejects new messages until a manager restores it.
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ConversationMember(UUIDPrimaryKey, TenantScoped, Base):
    """Private-thread membership and per-conversation read state.

    Workspace channels are reachable by tenant membership, so a row here is
    only the reader's watermark in a channel and is created on first read.
    """

    __tablename__ = "conversation_members"
    __table_args__ = (
        UniqueConstraint(
            "conversation_id", "user_id", name="uq_conversation_member"
        ),
        Index("ix_conversation_member_user", "tenant_id", "user_id"),
    )

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    last_read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    muted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    joined_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class Message(UUIDPrimaryKey, TenantScoped, Base):
    """A stored message. Deletion is a tombstone, never a silent rewrite."""

    __tablename__ = "messages"
    __table_args__ = (
        CheckConstraint("char_length(body) <= 4000", name="body_length"),
        UniqueConstraint(
            "sender_id", "client_id", name="uq_message_sender_client"
        ),
        Index("ix_message_conversation_time", "conversation_id", "created_at", "id"),
        Index("ix_message_tenant_time", "tenant_id", "created_at"),
    )

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    sender_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: Browser-generated retry key. A repeated send returns the stored row.
    client_id: Mapped[str | None] = mapped_column(String(64))
    reply_to_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("messages.id", ondelete="SET NULL")
    )
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pinned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pinned_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class MessageNotification(UUIDPrimaryKey, TenantScoped, Base):
    """One addressable message event, created once per recipient."""

    __tablename__ = "message_notifications"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('DIRECT','MENTION','REPLY','ANNOUNCEMENT')", name="kind"
        ),
        UniqueConstraint("user_id", "message_id", name="uq_message_notification"),
        Index("ix_message_notification_user", "tenant_id", "user_id", "read_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("messages.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
