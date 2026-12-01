"""The assignment control centre.

One assignment is managed here: its lifecycle, its configuration, the mark
scheme it marks against, its automation policy, its submissions, its results and
its activity.  Every read is scoped by ``require_assignment_access``, so an
assignment identifier from another class reads as missing rather than as another
class's work.

Two rules shape this module:

* **No invented numbers.**  A count is a ``COUNT`` over stored rows, and a fact
  the database cannot answer (the roster of an assignment with no Classroom
  class) is returned as ``None``.  The screen says "not available" instead of
  drawing a zero.
* **A run is identified by its inputs.**  The identity of a correction run is the
  submission's content hash together with the blueprint and scheme versions in
  use.  Reconciliation queues a submission only when no run exists for the inputs
  it would use, so repeated checks and duplicate events cannot spend the same
  requests twice, while a revised file or a newly attached scheme is a different
  run.  Whether such a run starts without a person asking is the assignment's own
  ``remark_policy``: a scheme change never silently re-marks a class.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from ..audit.service import AuditService
from ..core.config import Settings, get_settings
from ..core.errors import AppError, ErrorCode
from ..core.ids import utcnow
from ..core.logging import get_logger
from ..core.security import Principal, ensure_exam_manager
from ..correction import decision
from ..db.models import (
    Assignment,
    AssignmentAutomation,
    AuditEvent,
    ClassroomRosterEntry,
    CorrectionJob,
    ExamBlueprintVersion,
    MarkingCriterion,
    MarkScheme,
    MarkSchemeVersion,
    QuestionResult,
    ReviewDecision,
    Submission,
)
from ..db.repositories import AssignmentRepository, JobRepository, SubmissionRepository
from ..jobs.service import JobService
from ..jobs.states import RUNNABLE_STATES
from ..schemas.api import AssignmentRead, CorrectionCreate
from ..schemas.assignment_control import (
    AssignmentActivityEvent,
    AssignmentActivityPage,
    AssignmentMetrics,
    AssignmentOverview,
    AssignmentPermissions,
    AssignmentResults,
    AssignmentReviewItem,
    AssignmentReviewPage,
    AssignmentStatus,
    AssignmentSummary,
    AutomationState,
    MarkSchemeState,
    ReconcileReport,
    ResultRow,
    SubmissionRow,
)
from .classroom_access import allowed_course_ids
from .classroom_job_access import require_assignment_access
from .scheme_criteria import readiness_for, readiness_of_assignment

log = get_logger("aetrix.assignment_control")

#: The intervals the worker and the screen both offer, in minutes.  A closed set
#: means the two cannot disagree about what a schedule is.
SCHEDULE_CHOICES: tuple[int, ...] = (0, 15, 30, 60, 360, 1440)

#: States in which the worker has not stopped executing.  ``REVIEW_REQUIRED`` and
#: ``RETRY_SUSPENDED`` are added because both need a person before anything else
#: happens to the paper.
_PROCESSING_STATES = {state.value for state in RUNNABLE_STATES} | {"RETRY_SUSPENDED"}
_AWAITING_STATES = {"REVIEW_REQUIRED"}
_FAILED_STATES = {"FAILED"}
_COMPLETED_STATES = {"COMPLETED"}

#: An assignment in one of these states admits no new correction job at all.
CLOSED_TO_CORRECTION = frozenset({"DRAFT", "ARCHIVED"})

#: A hard bound on the rows one assignment read will scan.  A Classroom course is
#: capped well below this; the bound exists so a corrupt roster cannot make the
#: screen read without limit.
MAX_SUBMISSIONS_SCANNED = 5000

#: Human wording for the automation policies, so a skip reason names the setting
#: the teacher would have to change rather than the stored code.
_POLICY_LABELS = {
    "NEW_ONLY": "new submissions only",
    "CHANGED": "changed files only",
    "ALL_ELIGIBLE": "all eligible",
}


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _result_state(
    job_state: str, *, questions: int, decided: int, review: int
) -> str:
    """The one label a stored run earns, from its own decided/undecided split.

    ``AWAITING_REVIEW`` and ``NOT_SCORED`` are deliberately not ``FULLY_MARKED``
    with zero marks: a run that has decided nothing has not scored the paper.
    """

    if job_state in _FAILED_STATES:
        return "FAILED"
    if questions == 0:
        return "NOT_SCORED"
    if decided == 0:
        return "AWAITING_REVIEW" if review else "NOT_SCORED"
    if decided < questions:
        return "PARTIALLY_MARKED"
    return "FULLY_MARKED"


class AssignmentControlService:
    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()
        self.assignments = AssignmentRepository(session)
        self.submissions = SubmissionRepository(session)
        self.jobs = JobRepository(session)
        self.audit = AuditService(session)

    # ------------------------------------------------------------------ reads

    def _load(self, principal: Principal, assignment_id: uuid.UUID) -> Assignment:
        assignment = self.assignments.get(principal.tenant_id, assignment_id)
        if assignment is None:
            raise AppError(ErrorCode.NOT_FOUND, "Assignment not found.")
        require_assignment_access(self.session, principal, assignment.id)
        return assignment

    def _latest_jobs(
        self, tenant_id: uuid.UUID, submission_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, CorrectionJob]:
        """The newest job per submission, in one query.

        A submission's state is its latest job, not its first: a retry or a
        recovery is a new attempt, and reporting the older one would show a
        failed run as the submission's result.
        """

        if not submission_ids:
            return {}
        rows = self.session.scalars(
            select(CorrectionJob)
            .where(
                CorrectionJob.tenant_id == tenant_id,
                CorrectionJob.submission_id.in_(submission_ids),
            )
            .order_by(CorrectionJob.created_at.desc(), CorrectionJob.id.desc())
        ).all()
        latest: dict[uuid.UUID, CorrectionJob] = {}
        for row in rows:
            latest.setdefault(row.submission_id, row)
        return latest

    def _job_totals(
        self, tenant_id: uuid.UUID, job_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, dict[str, int]]:
        """Decided and undecided marks per run, from the stored rows only.

        A question carries a decision when its own state says so *and* nothing
        still asks for a person: ``MARKED`` / ``CONFIRMED_ZERO`` with
        ``review_required`` false.  A row written before ``processing_state``
        existed is resolved through the same status mapping the engine and the
        backfill use, so a historical row cannot be counted inconsistently.
        Withheld marks are never added to ``awarded`` and never contribute to
        ``decided_max``; they are counted as undecided.
        """

        if not job_ids:
            return {}
        state = func.coalesce(
            QuestionResult.processing_state,
            case(
                (QuestionResult.review_required.is_(True), "NEEDS_REVIEW"),
                (QuestionResult.status == "ZERO", "CONFIRMED_ZERO"),
                (QuestionResult.status == "AWARDED", "MARKED"),
                else_="NEEDS_REVIEW",
            ),
        )
        decided = QuestionResult.review_required.is_(False) & state.in_(
            ("MARKED", "CONFIRMED_ZERO")
        )
        rows = self.session.execute(
            select(
                QuestionResult.job_id,
                func.coalesce(
                    func.sum(case((decided, QuestionResult.awarded_marks), else_=0)),
                    0,
                ),
                func.coalesce(
                    func.sum(case((decided, QuestionResult.max_marks), else_=0)), 0
                ),
                func.coalesce(func.sum(QuestionResult.max_marks), 0),
                func.coalesce(func.sum(case((decided, 1), else_=0)), 0),
                func.count(),
                func.coalesce(
                    func.sum(
                        case((QuestionResult.review_required.is_(True), 1), else_=0)
                    ),
                    0,
                ),
            )
            .where(
                QuestionResult.tenant_id == tenant_id,
                QuestionResult.job_id.in_(job_ids),
            )
            .group_by(QuestionResult.job_id)
        ).all()
        return {
            row[0]: {
                "awarded": int(row[1]),
                "decided_max": int(row[2]),
                "max": int(row[3]),
                "decided": int(row[4]),
                "questions": int(row[5]),
                "review": int(row[6]),
            }
            for row in rows
        }

    def _reviewed_counts(
        self, tenant_id: uuid.UUID, job_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, int]:
        if not job_ids:
            return {}
        rows = self.session.execute(
            select(ReviewDecision.job_id, func.count())
            .where(
                ReviewDecision.tenant_id == tenant_id,
                ReviewDecision.job_id.in_(job_ids),
                ReviewDecision.outcome.is_not(None),
            )
            .group_by(ReviewDecision.job_id)
        ).all()
        return {job_id: int(count) for job_id, count in rows}

    def _roster_counts(
        self, tenant_id: uuid.UUID, course_ids: list[str]
    ) -> dict[str, int]:
        wanted = [course_id for course_id in {c for c in course_ids if c}]
        if not wanted:
            return {}
        rows = self.session.execute(
            select(ClassroomRosterEntry.course_id, func.count())
            .where(
                ClassroomRosterEntry.tenant_id == tenant_id,
                ClassroomRosterEntry.course_id.in_(wanted),
                ClassroomRosterEntry.status == "ACTIVE",
            )
            .group_by(ClassroomRosterEntry.course_id)
        ).all()
        return {course_id: int(count) for course_id, count in rows}

    def _mark_scheme_state(self, assignment: Assignment) -> MarkSchemeState:
        version: MarkSchemeVersion | None = None
        if assignment.scheme_version_id is not None:
            candidate = self.session.get(MarkSchemeVersion, assignment.scheme_version_id)
            if candidate is not None and candidate.tenant_id == assignment.tenant_id:
                version = candidate
        readiness = readiness_of_assignment(
            self.session,
            tenant_id=assignment.tenant_id,
            blueprint_version_id=assignment.blueprint_version_id,
            scheme_version_id=assignment.scheme_version_id,
        )
        return MarkSchemeState(
            scheme_version_id=version.id if version is not None else None,
            version=version.version if version is not None else None,
            status=version.status if version is not None else None,
            criteria_approved_at=(
                version.criteria_approved_at if version is not None else None
            ),
            ready=readiness.ready,
            reason=None if readiness.ready else readiness.reason,
            problems=[] if readiness.ready else list(readiness.problems)[:10],
        )

    def _mark_scheme_states(
        self, tenant_id: uuid.UUID, assignments: list[Assignment]
    ) -> dict[uuid.UUID, MarkSchemeState]:
        """Scheme readiness for a page of assignments, in three queries.

        ``_mark_scheme_state`` reads its version, blueprint and criteria one
        assignment at a time, which is four round trips per row and was the
        measured cause of a slow overview over a remote pooler.  This reads the
        same rows for the whole page and asks the identical gate, so the answer
        is unchanged and the round trips do not grow with the page.
        """

        scheme_ids = {
            assignment.scheme_version_id
            for assignment in assignments
            if assignment.scheme_version_id is not None
        }
        blueprint_ids = {
            assignment.blueprint_version_id
            for assignment in assignments
            if assignment.blueprint_version_id is not None
        }
        versions: dict[uuid.UUID, MarkSchemeVersion] = {}
        if scheme_ids:
            versions = {
                version.id: version
                for version in self.session.scalars(
                    select(MarkSchemeVersion).where(
                        MarkSchemeVersion.tenant_id == tenant_id,
                        MarkSchemeVersion.id.in_(scheme_ids),
                    )
                )
            }
        blueprints: dict[uuid.UUID, ExamBlueprintVersion] = {}
        if blueprint_ids:
            blueprints = {
                blueprint.id: blueprint
                for blueprint in self.session.scalars(
                    select(ExamBlueprintVersion).where(
                        ExamBlueprintVersion.tenant_id == tenant_id,
                        ExamBlueprintVersion.id.in_(blueprint_ids),
                    )
                )
            }
        criteria: dict[uuid.UUID, list[MarkingCriterion]] = {}
        if scheme_ids:
            for criterion in self.session.scalars(
                select(MarkingCriterion)
                .where(
                    MarkingCriterion.tenant_id == tenant_id,
                    MarkingCriterion.scheme_version_id.in_(scheme_ids),
                )
                .order_by(MarkingCriterion.question_id, MarkingCriterion.ordinal)
            ):
                criteria.setdefault(criterion.scheme_version_id, []).append(criterion)

        states: dict[uuid.UUID, MarkSchemeState] = {}
        for assignment in assignments:
            version = versions.get(assignment.scheme_version_id)
            blueprint = blueprints.get(assignment.blueprint_version_id)
            if version is None or blueprint is None:
                # A row the page could not load is answered by the single-row
                # path, which phrases the missing-configuration reason itself.
                states[assignment.id] = self._mark_scheme_state(assignment)
                continue
            readiness = readiness_for(criteria.get(version.id, []), blueprint, version)
            states[assignment.id] = MarkSchemeState(
                scheme_version_id=version.id,
                version=version.version,
                status=version.status,
                criteria_approved_at=version.criteria_approved_at,
                ready=readiness.ready,
                reason=None if readiness.ready else readiness.reason,
                problems=[] if readiness.ready else list(readiness.problems)[:10],
            )
        return states

    def _automation_row(
        self, assignment_id: uuid.UUID, *, create: bool
    ) -> AssignmentAutomation | None:
        row = self.session.scalar(
            select(AssignmentAutomation).where(
                AssignmentAutomation.assignment_id == assignment_id
            )
        )
        if row is None and create:
            row = AssignmentAutomation(
                tenant_id=self.session.scalar(
                    select(Assignment.tenant_id).where(Assignment.id == assignment_id)
                ),
                assignment_id=assignment_id,
                event_driven=False,
                schedule_minutes=0,
                last_check_detail={},
            )
            self.session.add(row)
            self.session.flush()
        return row

    def _automation_state(
        self,
        assignment: Assignment,
        scheme: MarkSchemeState,
        row: AssignmentAutomation | None,
        *,
        now: datetime | None = None,
    ) -> AutomationState:
        moment = now or utcnow()
        if row is None:
            return AutomationState(
                configured=False,
                remark_policy="NEW_ONLY",
                ready=scheme.ready and assignment.status not in CLOSED_TO_CORRECTION,
            )
        paused = row.paused_at is not None
        enabled = (row.event_driven or row.schedule_minutes > 0) and not paused
        next_check: datetime | None = None
        due_now = False
        if row.schedule_minutes > 0 and not paused:
            if row.last_check_at is None:
                due_now = True
            else:
                next_check = _aware(row.last_check_at) + timedelta(
                    minutes=row.schedule_minutes
                )
                due_now = next_check <= _aware(moment)
        return AutomationState(
            configured=True,
            event_driven=row.event_driven,
            schedule_minutes=row.schedule_minutes,
            remark_policy=row.remark_policy or "NEW_ONLY",
            paused_at=row.paused_at,
            paused_by=row.paused_by,
            enabled=enabled,
            ready=bool(scheme.ready) and assignment.status not in CLOSED_TO_CORRECTION,
            next_check_at=next_check,
            due_now=due_now and enabled,
            last_check_at=row.last_check_at,
            last_check_trigger=row.last_check_trigger,
            last_check_outcome=row.last_check_outcome,
            last_check_eligible=row.last_check_eligible,
            last_check_queued=row.last_check_queued,
            last_check_existing=row.last_check_existing,
        )

    def _metrics(
        self,
        submissions: list[Submission],
        latest: dict[uuid.UUID, CorrectionJob],
        roster: int | None,
    ) -> AssignmentMetrics:
        submitted = len(submissions)
        corrected = processing = awaiting = failed = not_queued = 0
        for submission in submissions:
            job = latest.get(submission.id)
            if job is None:
                not_queued += 1
                continue
            if job.state in _COMPLETED_STATES:
                corrected += 1
            elif job.state in _AWAITING_STATES:
                awaiting += 1
            elif job.state in _FAILED_STATES:
                failed += 1
            elif job.state in _PROCESSING_STATES:
                processing += 1
            else:
                # A cancelled run will never finish on its own; the submission is
                # work waiting for a decision, not work in progress.
                not_queued += 1
        return AssignmentMetrics(
            roster_students=roster,
            submitted=submitted,
            missing=None if roster is None else max(0, roster - submitted),
            corrected=corrected,
            processing=processing,
            awaiting_review=awaiting,
            failed=failed,
            not_queued=not_queued,
        )

    def _warnings(
        self,
        assignment: Assignment,
        metrics: AssignmentMetrics,
        scheme: MarkSchemeState,
        automation: AutomationState,
    ) -> list[str]:
        warnings: list[str] = []
        if not assignment.course_id:
            warnings.append(
                "This assignment has no class, so no roster is available and the "
                "missing count cannot be calculated."
            )
        if assignment.status == "DRAFT":
            warnings.append(
                "This assignment is a draft. Correction jobs are refused until it "
                "is published."
            )
        if assignment.status == "ARCHIVED":
            warnings.append(
                "This assignment is archived. Its history is readable, but no new "
                "correction runs start automatically."
            )
        if not scheme.ready:
            warnings.append(
                "Marking is blocked: "
                + (scheme.reason or "the mark scheme is not ready.")
            )
        if automation.enabled and not scheme.ready:
            warnings.append(
                "Automation is enabled but cannot queue work until the mark scheme "
                "is approved."
            )
        if automation.enabled and assignment.status in CLOSED_TO_CORRECTION:
            warnings.append(
                f"Automation is enabled, but a {assignment.status} assignment is "
                "not processed until it is published."
            )
        if metrics.failed:
            warnings.append(
                f"{metrics.failed} submission(s) failed and need an explicit retry."
            )
        if metrics.awaiting_review:
            warnings.append(
                f"{metrics.awaiting_review} submission(s) await human review."
            )
        if (
            assignment.due_date is not None
            and assignment.status == "PUBLISHED"
            and _aware(assignment.due_date) < utcnow()
        ):
            warnings.append("The due date has passed; new submissions are late.")
        return warnings

    def permissions(self, principal: Principal) -> AssignmentPermissions:
        return AssignmentPermissions(
            can_manage=principal.can_manage_exams,
            can_review=principal.is_reviewer,
            can_release_grades=principal.can_manage_exams,
        )

    def overview(self, principal: Principal, assignment_id: uuid.UUID) -> AssignmentOverview:
        assignment = self._load(principal, assignment_id)
        submissions = list(
            self.submissions.list_for_assignment(
                principal.tenant_id, assignment.id, limit=MAX_SUBMISSIONS_SCANNED
            )
        )
        latest = self._latest_jobs(principal.tenant_id, [s.id for s in submissions])
        rosters = self._roster_counts(
            principal.tenant_id, [assignment.course_id or ""]
        )
        roster = rosters.get(assignment.course_id) if assignment.course_id else None
        metrics = self._metrics(submissions, latest, roster)
        scheme = self._mark_scheme_state(assignment)
        automation = self._automation_state(
            assignment, scheme, self._automation_row(assignment.id, create=False)
        )
        activity = self.activity(principal, assignment.id, limit=5, offset=0)
        return AssignmentOverview(
            assignment=AssignmentRead.model_validate(assignment),
            metrics=metrics,
            mark_scheme=scheme,
            automation=automation,
            permissions=self.permissions(principal),
            warnings=self._warnings(assignment, metrics, scheme, automation),
            latest_activity=activity.items,
        )

    def list_overview(
        self,
        principal: Principal,
        workspace_id: uuid.UUID,
        *,
        course_id: str | None = None,
        status: AssignmentStatus | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[AssignmentSummary], bool]:
        if workspace_id != principal.tenant_id:
            raise AppError(ErrorCode.NOT_FOUND, "Workspace not found.")
        allowed = allowed_course_ids(self.session, principal)
        if course_id is not None and allowed is not None and course_id not in allowed:
            raise AppError(ErrorCode.NOT_FOUND, "Class not found.")
        statement = select(Assignment).where(Assignment.tenant_id == principal.tenant_id)
        if course_id is not None:
            statement = statement.where(Assignment.course_id == course_id)
        if status is not None:
            statement = statement.where(Assignment.status == status)
        if allowed is not None:
            # A class-scoped account asks for its own classes in the query, not
            # after pagination: filtering a page afterwards would return short
            # pages and a false "more" while other classes' rows were skipped.
            if not allowed:
                return [], False
            statement = statement.where(Assignment.course_id.in_(allowed))
        statement = statement.order_by(
            Assignment.created_at.desc(), Assignment.id.desc()
        )
        rows = list(self.session.scalars(statement.offset(offset).limit(limit + 1)).all())
        has_more = len(rows) > limit
        rows = rows[:limit]
        if not rows:
            return [], has_more

        assignment_ids = [row.id for row in rows]
        submissions = list(
            self.session.scalars(
                select(Submission)
                .where(
                    Submission.tenant_id == principal.tenant_id,
                    Submission.assignment_id.in_(assignment_ids),
                )
                .order_by(Submission.student_ref)
                .limit(MAX_SUBMISSIONS_SCANNED)
            ).all()
        )
        latest = self._latest_jobs(
            principal.tenant_id, [submission.id for submission in submissions]
        )
        rosters = self._roster_counts(
            principal.tenant_id, [row.course_id or "" for row in rows]
        )
        automation_rows = {
            row.assignment_id: row
            for row in self.session.scalars(
                select(AssignmentAutomation).where(
                    AssignmentAutomation.assignment_id.in_(assignment_ids)
                )
            ).all()
        }
        by_assignment: dict[uuid.UUID, list[Submission]] = {}
        for submission in submissions:
            by_assignment.setdefault(submission.assignment_id, []).append(submission)

        schemes = self._mark_scheme_states(principal.tenant_id, list(rows))
        summaries: list[AssignmentSummary] = []
        for row in rows:
            own = by_assignment.get(row.id, [])
            roster = rosters.get(row.course_id) if row.course_id else None
            metrics = self._metrics(own, latest, roster)
            scheme = schemes[row.id]
            automation = self._automation_state(
                row, scheme, automation_rows.get(row.id)
            )
            summaries.append(
                AssignmentSummary(
                    assignment=AssignmentRead.model_validate(row),
                    metrics=metrics,
                    mark_scheme=scheme,
                    automation=automation,
                    warnings=self._warnings(row, metrics, scheme, automation),
                )
            )
        return summaries, has_more

    def automation_state_for(
        self, principal: Principal, assignment_id: uuid.UUID
    ) -> AutomationState:
        assignment = self._load(principal, assignment_id)
        scheme = self._mark_scheme_state(assignment)
        return self._automation_state(
            assignment, scheme, self._automation_row(assignment.id, create=False)
        )

    def submissions_page(
        self,
        principal: Principal,
        assignment_id: uuid.UUID,
        *,
        state: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[SubmissionRow], bool, datetime | None]:
        assignment = self._load(principal, assignment_id)
        submissions = list(
            self.submissions.list_for_assignment(
                principal.tenant_id, assignment.id, limit=MAX_SUBMISSIONS_SCANNED
            )
        )
        latest = self._latest_jobs(principal.tenant_id, [s.id for s in submissions])
        totals = self._job_totals(
            principal.tenant_id,
            # A run withheld for review owns stored rows too: its decided figures
            # are zero and its review count is real, so it belongs in the same
            # read as a completed run.
            [
                job.id
                for job in latest.values()
                if job.state in _COMPLETED_STATES | _AWAITING_STATES
            ],
        )
        rows: list[SubmissionRow] = []
        for submission in submissions:
            job = latest.get(submission.id)
            total = totals.get(job.id) if job is not None else None
            row = SubmissionRow(
                submission_id=submission.id,
                student_ref=submission.student_ref,
                submitted_at=submission.created_at,
                status=submission.status,
                late=(
                    _aware(submission.created_at) > _aware(assignment.due_date)
                    if assignment.due_date is not None
                    else None
                ),
                job_id=job.id if job is not None else None,
                job_state=job.state if job is not None else None,
                job_attempts=job.attempts if job is not None else 0,
                last_attempt_at=(
                    job.finished_at or job.started_at or job.updated_at
                    if job is not None
                    else None
                ),
                # The decided figures, so a submission whose awards are all
                # withheld reads as "no decided marks" and not as a zero.
                total_awarded=(
                    total["awarded"]
                    if total is not None and total["decided"]
                    else None
                ),
                total_max=total["decided_max"] if total is not None else None,
                awaiting_review=total["review"] if total is not None else 0,
                failure=job.error_message if job is not None else None,
            )
            rows.append(row)

        wanted = (state or "all").lower()
        if wanted == "submitted":
            rows = [row for row in rows]
        elif wanted == "missing":
            # Missing students exist only when a roster exists.  The roster count
            # does not name them here: this endpoint lists stored submissions, and
            # inventing placeholder rows would be fabricated data.
            rows = []
        elif wanted == "late":
            rows = [row for row in rows if row.late]
        elif wanted == "processing":
            rows = [row for row in rows if row.job_state in _PROCESSING_STATES]
        elif wanted == "completed":
            rows = [row for row in rows if row.job_state in _COMPLETED_STATES]
        elif wanted == "review":
            rows = [row for row in rows if row.job_state in _AWAITING_STATES]
        elif wanted == "failed":
            rows = [row for row in rows if row.job_state in _FAILED_STATES]
        elif wanted == "not_queued":
            rows = [row for row in rows if row.job_id is None]

        page = rows[offset : offset + limit]
        return page, offset + limit < len(rows), assignment.due_date

    def results_page(
        self,
        principal: Principal,
        assignment_id: uuid.UUID,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> AssignmentResults:
        assignment = self._load(principal, assignment_id)
        submissions = list(
            self.submissions.list_for_assignment(
                principal.tenant_id, assignment.id, limit=MAX_SUBMISSIONS_SCANNED
            )
        )
        latest = self._latest_jobs(principal.tenant_id, [s.id for s in submissions])
        graded = {
            submission.id: latest[submission.id]
            for submission in submissions
            if submission.id in latest
            and latest[submission.id].state in _COMPLETED_STATES | _AWAITING_STATES
        }
        job_ids = [job.id for job in graded.values()]
        totals = self._job_totals(principal.tenant_id, job_ids)
        reviewed = self._reviewed_counts(principal.tenant_id, job_ids)

        rows: list[ResultRow] = []
        awaiting = 0
        failed = 0
        for submission in submissions:
            job = latest.get(submission.id)
            if job is None:
                continue
            if job.state in _FAILED_STATES:
                # A run that failed produced no decision.  It is listed as a
                # failure so the state is visible, and it carries no score at
                # all rather than a zero.
                failed += 1
                rows.append(
                    ResultRow(
                        submission_id=submission.id,
                        student_ref=submission.student_ref,
                        job_id=job.id,
                        job_state=job.state,
                        state="FAILED",
                    )
                )
                continue
            if job.state in _AWAITING_STATES:
                awaiting += 1
            if submission.id not in graded:
                continue
            total = totals.get(job.id)
            if total is None:
                # The run settled but stored no question rows: nothing has been
                # scored, which is a state and not a score of zero.
                rows.append(
                    ResultRow(
                        submission_id=submission.id,
                        student_ref=submission.student_ref,
                        job_id=job.id,
                        job_state=job.state,
                        state="NOT_SCORED",
                    )
                )
                continue
            decided = total["decided"]
            undecided = max(0, total["questions"] - decided)
            percentage = (
                round(total["awarded"] / total["decided_max"] * 100, 1)
                if decided and total["decided_max"] > 0
                else None
            )
            rows.append(
                ResultRow(
                    submission_id=submission.id,
                    student_ref=submission.student_ref,
                    job_id=job.id,
                    job_state=job.state,
                    # No decision means no award: the marks the engine proposed
                    # are withheld, and withholding is not awarding.
                    total_awarded=total["awarded"] if decided else None,
                    total_max=total["max"],
                    decided_max=total["decided_max"],
                    percentage=percentage,
                    decided=decided,
                    undecided=undecided,
                    awaiting_review=total["review"],
                    reviewed=reviewed.get(job.id, 0),
                    questions=total["questions"],
                    state=_result_state(
                        job.state,
                        questions=total["questions"],
                        decided=decided,
                        review=total["review"],
                    ),
                )
            )
        rows.sort(key=lambda row: row.student_ref.lower())
        return AssignmentResults(
            items=rows[offset : offset + limit],
            limit=limit,
            offset=offset,
            has_more=offset + limit < len(rows),
            released_at=assignment.results_released_at,
            awaiting_review=awaiting,
            failed=failed,
        )

    def review_page(
        self, principal: Principal, assignment_id: uuid.UUID
    ) -> AssignmentReviewPage:
        """Every stored decision that still needs a person, for this assignment.

        This is a read of the engine's own review queue: it does not create a
        decision, change a mark or relax the confidence policy.  The decision is
        made through the existing submission workspace the rows link to.
        """

        assignment = self._load(principal, assignment_id)
        submissions = list(
            self.submissions.list_for_assignment(
                principal.tenant_id, assignment.id, limit=MAX_SUBMISSIONS_SCANNED
            )
        )
        latest = self._latest_jobs(principal.tenant_id, [s.id for s in submissions])
        submission_by_job: dict[uuid.UUID, Submission] = {}
        for submission in submissions:
            job = latest.get(submission.id)
            if job is not None:
                submission_by_job.setdefault(job.id, submission)
        job_ids = list(submission_by_job)
        if not job_ids:
            return AssignmentReviewPage(items=[], total=0)
        rows = list(
            self.session.scalars(
                select(QuestionResult)
                .where(
                    QuestionResult.tenant_id == principal.tenant_id,
                    QuestionResult.job_id.in_(job_ids),
                    QuestionResult.review_required.is_(True),
                )
                .order_by(QuestionResult.job_id, QuestionResult.question_id)
            ).all()
        )
        # Only rows the engine still flags reach this query, so the queue is the
        # unresolved decisions rather than every question on the paper.  Each
        # item carries its own reason and classification: a technical failure and
        # a disputed mark are different work, and neither is a paper verdict.
        floor = self.settings.marking.min_confidence
        items = []
        for row in rows:
            outcome = decision.classify(row, floor=floor)
            items.append(
                AssignmentReviewItem(
                    submission_id=submission_by_job[row.job_id].id,
                    student_ref=submission_by_job[row.job_id].student_ref,
                    job_id=row.job_id,
                    question_id=row.question_id,
                    max_marks=row.max_marks,
                    awarded_marks=row.awarded_marks,
                    confidence=row.confidence,
                    review_required=row.review_required,
                    student_answer=row.student_answer,
                    working_summary=row.working_summary,
                    reasons=list(outcome.get("reasons") or [])[:10],
                    classification=outcome.get("classification"),
                    provisional_awarded_marks=row.awarded_marks,
                )
            )
        return AssignmentReviewPage(items=items, total=len(items))

    def activity(
        self,
        principal: Principal,
        assignment_id: uuid.UUID,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> AssignmentActivityPage:
        """The assignment's ledger, newest first.

        Three sources are merged because three kinds of row carry the same story:
        the assignment's own events, the events of its correction jobs, and the
        events of the scheme versions attached to its exam.  ``entity_id`` is a
        string column, so the query is a set membership rather than a JSON scan.
        """

        assignment = self._load(principal, assignment_id)
        job_ids = [
            str(job_id)
            for job_id in self.session.scalars(
                select(CorrectionJob.id)
                .where(
                    CorrectionJob.tenant_id == principal.tenant_id,
                    CorrectionJob.assignment_id == assignment.id,
                )
                .order_by(CorrectionJob.created_at.desc())
                .limit(500)
            ).all()
        ]
        submission_ids = [
            str(submission_id)
            for submission_id in self.session.scalars(
                select(Submission.id)
                .where(
                    Submission.tenant_id == principal.tenant_id,
                    Submission.assignment_id == assignment.id,
                )
                .order_by(Submission.created_at.desc())
                .limit(500)
            ).all()
        ]
        scheme_ids = [
            str(version_id)
            for version_id in self.session.scalars(
                select(MarkSchemeVersion.id)
                .join(MarkScheme, MarkScheme.id == MarkSchemeVersion.mark_scheme_id)
                .where(
                    MarkSchemeVersion.tenant_id == principal.tenant_id,
                    MarkScheme.exam_id == assignment.exam_id,
                )
            ).all()
        ]
        conditions = [
            (AuditEvent.entity_type == "assignment")
            & (AuditEvent.entity_id == str(assignment.id))
        ]
        if job_ids:
            conditions.append(
                (AuditEvent.entity_type == "correction_job")
                & (AuditEvent.entity_id.in_(job_ids))
            )
        if submission_ids:
            conditions.append(
                (AuditEvent.entity_type == "submission")
                & (AuditEvent.entity_id.in_(submission_ids))
            )
        if scheme_ids:
            conditions.append(
                (AuditEvent.entity_type == "mark_scheme_version")
                & (AuditEvent.entity_id.in_(scheme_ids))
            )
        statement = (
            select(AuditEvent)
            .where(
                AuditEvent.tenant_id == principal.tenant_id,
                or_(*conditions),
            )
            .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
            .offset(offset)
            .limit(limit + 1)
        )
        rows = list(self.session.scalars(statement).all())
        has_more = len(rows) > limit
        return AssignmentActivityPage(
            items=[
                AssignmentActivityEvent(
                    id=row.id,
                    created_at=row.created_at,
                    action=row.action,
                    entity_type=row.entity_type,
                    entity_id=row.entity_id,
                    actor_type=row.actor_type,
                    actor_label=row.actor_label,
                    detail=row.detail or {},
                )
                for row in rows[:limit]
            ],
            limit=limit,
            offset=offset,
            has_more=has_more,
        )

    # ------------------------------------------------------------- mutations

    def update_configuration(
        self, principal: Principal, assignment_id: uuid.UUID, payload: Any
    ) -> Assignment:
        ensure_exam_manager(principal)
        assignment = self._load(principal, assignment_id)
        if assignment.status == "ARCHIVED":
            raise AppError(
                ErrorCode.CONFLICT,
                "An archived assignment is read-only. Unarchive it first.",
            )
        fields = payload.model_fields_set
        before: dict[str, Any] = {}
        after: dict[str, Any] = {}
        if "name" in fields and payload.name is not None:
            name = payload.name.strip()
            if not name:
                raise AppError(
                    ErrorCode.VALIDATION_ERROR, "An assignment needs a title."
                )
            before["name"] = assignment.name
            assignment.name = name
            after["name"] = name
        if "instructions" in fields:
            before["instructions"] = assignment.instructions
            assignment.instructions = payload.instructions
            after["instructions"] = payload.instructions
        if "due_date" in fields:
            if payload.due_date is not None and payload.due_date.tzinfo is None:
                raise AppError(
                    ErrorCode.VALIDATION_ERROR,
                    "A due date must carry a time zone.",
                )
            before["due_date"] = (
                assignment.due_date.isoformat() if assignment.due_date else None
            )
            assignment.due_date = payload.due_date
            after["due_date"] = (
                payload.due_date.isoformat() if payload.due_date else None
            )
        if "review_mode" in fields and payload.review_mode is not None:
            before["review_mode"] = assignment.review_mode
            assignment.review_mode = payload.review_mode
            after["review_mode"] = payload.review_mode
        if "completion_threshold" in fields and payload.completion_threshold is not None:
            before["completion_threshold"] = assignment.completion_threshold
            assignment.completion_threshold = payload.completion_threshold
            after["completion_threshold"] = payload.completion_threshold
        if after:
            self.audit.record(
                tenant_id=principal.tenant_id,
                action="assignment.configuration_updated",
                entity_type="assignment",
                entity_id=assignment.id,
                actor_type="USER",
                actor_id=principal.user_id,
                detail={"fields": sorted(after)},
                before=before,
                after=after,
            )
            self.session.commit()
        return assignment

    def lifecycle(
        self, principal: Principal, assignment_id: uuid.UUID, payload: Any
    ) -> Assignment:
        ensure_exam_manager(principal)
        assignment = self._load(principal, assignment_id)
        action = payload.action
        before = assignment.status
        now = utcnow()
        audit_action: str | None = None

        if action == "PUBLISH":
            if assignment.status == "PUBLISHED":
                return assignment
            if assignment.status == "ARCHIVED":
                raise AppError(
                    ErrorCode.CONFLICT,
                    "An archived assignment must be unarchived before it is published.",
                )
            scheme = self._mark_scheme_state(assignment)
            if not scheme.ready:
                raise AppError(
                    ErrorCode.ASSIGNMENT_NOT_READY,
                    "This assignment cannot be published: "
                    + (scheme.reason or "the mark scheme is not ready."),
                    details={"problems": scheme.problems},
                )
            assignment.status = "PUBLISHED"
            assignment.closed_at = None
            if assignment.published_at is None:
                assignment.published_at = now
            audit_action = "assignment.published"
        elif action == "CLOSE":
            if assignment.status != "PUBLISHED":
                raise AppError(
                    ErrorCode.CONFLICT,
                    "Only a published assignment can be closed.",
                    details={"status": assignment.status},
                )
            assignment.status = "CLOSED"
            assignment.closed_at = now
            audit_action = "assignment.closed"
        elif action == "REOPEN":
            if assignment.status != "CLOSED":
                raise AppError(
                    ErrorCode.CONFLICT,
                    "Only a closed assignment can be reopened.",
                    details={"status": assignment.status},
                )
            assignment.status = "PUBLISHED"
            assignment.closed_at = None
            audit_action = "assignment.reopened"
        elif action == "ARCHIVE":
            if assignment.status == "ARCHIVED":
                return assignment
            assignment.status = "ARCHIVED"
            assignment.archived_at = now
            row = self._automation_row(assignment.id, create=False)
            if row is not None:
                row.event_driven = False
                row.schedule_minutes = 0
                row.paused_at = now
                row.paused_by = principal.user_id
            audit_action = "assignment.archived"
        else:  # UNARCHIVE
            if assignment.status != "ARCHIVED":
                raise AppError(
                    ErrorCode.CONFLICT,
                    "Only an archived assignment can be unarchived.",
                    details={"status": assignment.status},
                )
            assignment.status = "PUBLISHED" if assignment.published_at else "DRAFT"
            assignment.archived_at = None
            audit_action = "assignment.unarchived"

        self.audit.record(
            tenant_id=principal.tenant_id,
            action=audit_action,
            entity_type="assignment",
            entity_id=assignment.id,
            actor_type="USER",
            actor_id=principal.user_id,
            detail={
                "from": before,
                "to": assignment.status,
                "reason": (payload.reason or "").strip() or None,
            },
        )
        self.session.commit()
        return assignment

    def update_automation(
        self, principal: Principal, assignment_id: uuid.UUID, payload: Any
    ) -> AutomationState:
        ensure_exam_manager(principal)
        assignment = self._load(principal, assignment_id)
        if assignment.status == "ARCHIVED":
            raise AppError(
                ErrorCode.CONFLICT,
                "An archived assignment admits no automation. Unarchive it first.",
            )
        row = self._automation_row(assignment.id, create=True)
        assert row is not None
        event_driven = (
            payload.event_driven if payload.event_driven is not None else row.event_driven
        )
        schedule = (
            payload.schedule_minutes
            if payload.schedule_minutes is not None
            else row.schedule_minutes
        )
        if schedule not in SCHEDULE_CHOICES:
            raise AppError(
                ErrorCode.VALIDATION_ERROR,
                "Choose one of the offered reconciliation intervals.",
                details={"choices": list(SCHEDULE_CHOICES)},
            )
        wants_work = bool(event_driven) or schedule > 0
        was_enabled = (row.event_driven or row.schedule_minutes > 0) and (
            row.paused_at is None
        )
        if wants_work:
            scheme = self._mark_scheme_state(assignment)
            if not scheme.ready:
                raise AppError(
                    ErrorCode.ASSIGNMENT_NOT_READY,
                    "Automation cannot be enabled until the mark scheme is ready: "
                    + (scheme.reason or "the mark scheme is not ready."),
                    details={"problems": scheme.problems},
                )
        policy = getattr(payload, "remark_policy", None) or row.remark_policy
        row.event_driven = bool(event_driven)
        row.schedule_minutes = int(schedule)
        row.remark_policy = policy
        if wants_work:
            row.paused_at = None
            row.paused_by = None
        else:
            row.paused_at = utcnow()
            row.paused_by = principal.user_id
        action = (
            "automation.paused"
            if not wants_work
            else ("automation.enabled" if not was_enabled else "automation.updated")
        )
        self.audit.record(
            tenant_id=principal.tenant_id,
            action=action,
            entity_type="assignment",
            entity_id=assignment.id,
            actor_type="USER",
            actor_id=principal.user_id,
            detail={
                "event_driven": row.event_driven,
                "schedule_minutes": row.schedule_minutes,
                "remark_policy": row.remark_policy,
            },
        )
        self.session.commit()
        return self._automation_state(
            assignment, self._mark_scheme_state(assignment), row
        )

    def attach_scheme(
        self, principal: Principal, assignment_id: uuid.UUID, scheme_version_id: uuid.UUID
    ) -> Assignment:
        """Point the assignment at an approved mark-scheme version.

        The assignment pins the version its jobs mark against, so this is the only
        way a newly approved version reaches marking.  It is explicit and audited,
        and it never touches a job already created: those keep the version they
        were started with, which is what keeps historical results explainable.
        """

        ensure_exam_manager(principal)
        assignment = self._load(principal, assignment_id)
        if assignment.status == "ARCHIVED":
            raise AppError(
                ErrorCode.CONFLICT,
                "An archived assignment cannot adopt a new mark scheme. "
                "Unarchive it first.",
            )
        scheme = self.session.scalar(
            select(MarkSchemeVersion).where(
                MarkSchemeVersion.id == scheme_version_id,
                MarkSchemeVersion.tenant_id == principal.tenant_id,
            )
        )
        if scheme is None:
            raise AppError(ErrorCode.NOT_FOUND, "Mark scheme version not found.")
        if scheme.status != "APPROVED" or scheme.criteria_approved_at is None:
            raise AppError(
                ErrorCode.CONFLICT,
                "Only a version whose criteria have been approved can mark work.",
                details={"status": scheme.status},
            )
        owner = self.session.get(MarkScheme, scheme.mark_scheme_id)
        if owner is None or owner.tenant_id != principal.tenant_id:
            raise AppError(ErrorCode.NOT_FOUND, "Mark scheme not found.")
        if owner.exam_id != assignment.exam_id:
            raise AppError(
                ErrorCode.CONFLICT,
                "That mark scheme belongs to a different exam than this assignment.",
            )
        #: The version records which blueprint its criteria were written against;
        #: the rows are the fallback for a version written before that column.
        blueprint_id = scheme.criteria_blueprint_version_id
        if blueprint_id is None:
            blueprint_id = self.session.scalar(
                select(MarkingCriterion.blueprint_version_id)
                .where(
                    MarkingCriterion.tenant_id == principal.tenant_id,
                    MarkingCriterion.scheme_version_id == scheme.id,
                )
                .limit(1)
            )
        if blueprint_id is None:
            raise AppError(
                ErrorCode.CONFLICT,
                "This version has no marking criteria, so it cannot mark work.",
            )
        blueprint = self.session.get(ExamBlueprintVersion, blueprint_id)
        if blueprint is None or blueprint.tenant_id != principal.tenant_id:
            raise AppError(
                ErrorCode.NOT_FOUND,
                "The blueprint these criteria were written against is missing.",
            )
        if blueprint.status != "APPROVED":
            raise AppError(
                ErrorCode.CONFLICT,
                "The blueprint version these criteria belong to is not approved.",
                details={"blueprint_status": blueprint.status},
            )

        before = {
            "scheme_version_id": (
                str(assignment.scheme_version_id) if assignment.scheme_version_id else None
            ),
            "blueprint_version_id": (
                str(assignment.blueprint_version_id)
                if assignment.blueprint_version_id
                else None
            ),
        }
        assignment.scheme_version_id = scheme.id
        assignment.blueprint_version_id = blueprint.id
        readiness = readiness_of_assignment(
            self.session,
            tenant_id=principal.tenant_id,
            blueprint_version_id=assignment.blueprint_version_id,
            scheme_version_id=assignment.scheme_version_id,
        )
        self.audit.record(
            tenant_id=principal.tenant_id,
            action="assignment.scheme_attached",
            entity_type="assignment",
            entity_id=assignment.id,
            actor_type="USER",
            actor_id=principal.user_id,
            detail={
                "from": before,
                "scheme_version_id": str(scheme.id),
                "scheme_version": scheme.version,
                "blueprint_version_id": str(blueprint.id),
                "ready": readiness.ready,
            },
        )
        self.session.commit()
        return assignment

    def release_results(
        self, principal: Principal, assignment_id: uuid.UUID, payload: Any
    ) -> Assignment:
        ensure_exam_manager(principal)
        assignment = self._load(principal, assignment_id)
        if payload.released:
            # A paper held as a whole is not a corrected result, even when every
            # one of its questions was accepted: its own pages could not be
            # trusted, so releasing it would publish marks about a script the
            # system could not establish.  It is named rather than counted.
            held = self.session.scalar(
                select(func.count())
                .select_from(CorrectionJob)
                .where(
                    CorrectionJob.tenant_id == principal.tenant_id,
                    CorrectionJob.assignment_id == assignment.id,
                    CorrectionJob.state.in_(_COMPLETED_STATES | _AWAITING_STATES),
                    CorrectionJob.paper_hold.is_not(None),
                )
            )
            if held:
                raise AppError(
                    ErrorCode.CONFLICT,
                    f"{held} correction(s) on this assignment are held as a whole "
                    "paper, so their results cannot be released. Correct the "
                    "submission's pages and mark the paper again first.",
                    details={"held": int(held)},
                )
            completed = self.session.scalar(
                select(func.count())
                .select_from(CorrectionJob)
                .where(
                    CorrectionJob.tenant_id == principal.tenant_id,
                    CorrectionJob.assignment_id == assignment.id,
                    CorrectionJob.state.in_(_COMPLETED_STATES | _AWAITING_STATES),
                    CorrectionJob.paper_hold.is_(None),
                )
            )
            if not completed:
                raise AppError(
                    ErrorCode.CONFLICT,
                    "There is no corrected result to release yet.",
                )
        assignment.results_released_at = utcnow() if payload.released else None
        self.audit.record(
            tenant_id=principal.tenant_id,
            action=(
                "assignment.results_released"
                if payload.released
                else "assignment.results_withheld"
            ),
            entity_type="assignment",
            entity_id=assignment.id,
            actor_type="USER",
            actor_id=principal.user_id,
            detail={"reason": (payload.reason or "").strip() or None},
        )
        self.session.commit()
        return assignment

    # ------------------------------------------------------------ automation

    def run_check(
        self, principal: Principal, assignment_id: uuid.UUID
    ) -> ReconcileReport:
        ensure_exam_manager(principal)
        assignment = self._load(principal, assignment_id)
        return self.reconcile(assignment, trigger="MANUAL", actor=principal)

    def _record_check(
        self,
        assignment: Assignment,
        *,
        trigger: str,
        outcome: str,
        reason: str | None,
        eligible: int,
        queued: int,
        existing: int,
        detail: list[dict[str, str]],
        moment: datetime,
    ) -> None:
        row = self._automation_row(assignment.id, create=True)
        assert row is not None
        row.last_check_at = moment
        row.last_check_trigger = trigger
        row.last_check_outcome = outcome
        row.last_check_eligible = eligible
        row.last_check_queued = queued
        row.last_check_existing = existing
        row.last_check_detail = {
            "reason": reason,
            "blocked": detail[:20],
        }
        self.audit.record(
            tenant_id=assignment.tenant_id,
            action=(
                "automation.check_skipped"
                if outcome == "SKIPPED"
                else "automation.check_completed"
            ),
            entity_type="assignment",
            entity_id=assignment.id,
            actor_type="SYSTEM",
            actor_id=None,
            detail={
                "trigger": trigger,
                "outcome": outcome,
                "reason": reason,
                "eligible": eligible,
                "queued": queued,
                "existing": existing,
                "blocked": len(detail),
            },
        )
        self.session.commit()

    @staticmethod
    def _run_matches_current(
        job: CorrectionJob, submission: Submission, assignment: Assignment
    ) -> bool:
        """Whether a stored run used exactly the inputs a new run would use.

        A run created before inputs were recorded carries no content hash; it is
        treated as matching the current content so history is never re-marked on a
        guess.  Its scheme and blueprint are always recorded, so a scheme change is
        still detected for older runs.
        """

        if job.input_content_hash not in (None, submission.content_hash):
            return False
        return (
            job.scheme_version_id == assignment.scheme_version_id
            and job.blueprint_version_id == assignment.blueprint_version_id
        )

    def _jobs_by_submission(
        self, tenant_id: uuid.UUID, submission_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, list[CorrectionJob]]:
        """Every run per submission, newest first.

        Eligibility is decided from the full history because the question is which
        *inputs* have been marked, not whether any row exists for the student.
        """

        grouped: dict[uuid.UUID, list[CorrectionJob]] = {}
        if not submission_ids:
            return grouped
        rows = self.session.scalars(
            select(CorrectionJob)
            .where(
                CorrectionJob.tenant_id == tenant_id,
                CorrectionJob.submission_id.in_(submission_ids),
            )
            .order_by(CorrectionJob.created_at.desc(), CorrectionJob.id.desc())
        ).all()
        for row in rows:
            grouped.setdefault(row.submission_id, []).append(row)
        return grouped

    def reconcile(
        self,
        assignment: Assignment,
        *,
        trigger: str,
        actor: Principal | None,
    ) -> ReconcileReport:
        moment = utcnow()
        scheme = self._mark_scheme_state(assignment)
        submissions = list(
            self.submissions.list_for_assignment(
                assignment.tenant_id, assignment.id, limit=MAX_SUBMISSIONS_SCANNED
            )
        )
        row = self._automation_row(assignment.id, create=False)

        def skip(reason: str) -> ReconcileReport:
            self._record_check(
                assignment,
                trigger=trigger,
                outcome="SKIPPED",
                reason=reason,
                eligible=0,
                queued=0,
                existing=0,
                detail=[],
                moment=moment,
            )
            return ReconcileReport(outcome="SKIPPED", reason=reason, checked_at=moment)

        if assignment.status in CLOSED_TO_CORRECTION:
            return skip(
                f"A {assignment.status} assignment does not accept correction runs."
            )
        if not scheme.ready:
            return skip(
                "The mark scheme is not ready: "
                + (scheme.reason or "approval is missing.")
            )
        if trigger == "SCHEDULED" and (
            row is None
            or row.paused_at is not None
            or not (row.event_driven or row.schedule_minutes > 0)
        ):
            return skip("Automation is not enabled for this assignment.")

        policy = (row.remark_policy if row is not None else None) or "NEW_ONLY"
        history = self._jobs_by_submission(
            assignment.tenant_id, [submission.id for submission in submissions]
        )

        queueable: list[Submission] = []
        blocked: list[dict[str, str]] = []
        already = 0
        for submission in submissions:
            runs = history.get(submission.id, [])
            if any(
                self._run_matches_current(job, submission, assignment) for job in runs
            ):
                # These exact inputs have a run already, in whatever state.  Queuing
                # again would spend the same requests twice and bury the earlier
                # result; a retry of a failed run is an explicit action.
                already += 1
                continue
            if not runs:
                queueable.append(submission)
                continue
            content_changed = submission.content_hash not in {
                job.input_content_hash for job in runs if job.input_content_hash
            }
            scheme_changed = assignment.scheme_version_id not in {
                job.scheme_version_id for job in runs
            }
            if policy == "ALL_ELIGIBLE" or (policy == "CHANGED" and content_changed):
                queueable.append(submission)
                continue
            if content_changed:
                because = "the submitted file changed since the last run"
            elif scheme_changed:
                because = "the mark scheme in use changed since the last run"
            else:
                because = "this submission was already corrected"
            blocked.append(
                {
                    "submission_id": str(submission.id),
                    "student_ref": submission.student_ref,
                    "reason": (
                        f"{because}; automation is set to "
                        f"{_POLICY_LABELS.get(policy, policy)}, so a new run must be "
                        "requested explicitly"
                    ),
                }
            )

        queued = 0
        existing = already
        queued_ids: list[uuid.UUID] = []
        job_service = JobService(self.session, self.settings)
        automation_principal = actor or Principal.automation(assignment.tenant_id)
        for submission in queueable:
            # The key is derived from the exact inputs a run would use: this
            # submission, this file version, this blueprint and scheme version.
            # Two overlapping checks, a double click and a retried sweep all
            # produce the same key, and the unique constraint plus the engine's own
            # idempotency lookup mean only one job can exist for it.
            key = (
                f"auto:{assignment.id}:{submission.id}:"
                f"{submission.content_hash[:24]}:"
                f"{assignment.scheme_version_id}:{assignment.blueprint_version_id}"
            )
            try:
                creation = job_service.create(
                    automation_principal,
                    CorrectionCreate(
                        assignment_id=assignment.id,
                        submission_id=submission.id,
                        idempotency_key=key,
                    ),
                    actor_type="SYSTEM" if actor is None else "USER",
                )
            except AppError as error:
                blocked.append(
                    {
                        "submission_id": str(submission.id),
                        "student_ref": submission.student_ref,
                        "reason": error.message,
                    }
                )
                continue
            if creation.created:
                queued += 1
                queued_ids.append(creation.job.id)
            else:
                existing += 1

        self._record_check(
            assignment,
            trigger=trigger,
            outcome="OK",
            reason=None,
            eligible=len(queueable),
            queued=queued,
            existing=existing,
            detail=blocked,
            moment=moment,
        )
        return ReconcileReport(
            outcome="OK",
            checked_at=moment,
            eligible=len(queueable),
            queued=queued,
            existing=existing,
            blocked=blocked,
            queued_job_ids=queued_ids,
        )


def due_automation_rows(
    session: Session, *, now: datetime | None = None
) -> list[AssignmentAutomation]:
    """Policies whose next sweep is due.

    The interval is per row, so the comparison is made in Python over the small
    set of configured policies rather than in a query that cannot express a
    per-row interval without a database-specific expression.
    """

    moment = now or utcnow()
    rows = list(
        session.scalars(
            select(AssignmentAutomation)
            .where(
                AssignmentAutomation.schedule_minutes > 0,
                AssignmentAutomation.paused_at.is_(None),
            )
            .order_by(
                AssignmentAutomation.last_check_at.asc().nulls_first(),
                AssignmentAutomation.created_at.asc(),
            )
        ).all()
    )
    due: list[AssignmentAutomation] = []
    for row in rows:
        if row.last_check_at is None:
            due.append(row)
            continue
        if _aware(row.last_check_at) + timedelta(
            minutes=row.schedule_minutes
        ) <= _aware(moment):
            due.append(row)
    return due


def reconcile_due_assignments(
    session: Session, settings: Settings, *, now: datetime | None = None
) -> dict[str, int]:
    """One worker sweep: reconcile every assignment whose schedule is due.

    Each assignment is reconciled in its own transaction.  A failure on one
    assignment is recorded on its own policy row and does not stop the sweep.
    """

    report = {"checked": 0, "queued": 0, "skipped": 0, "failed": 0}
    service = AssignmentControlService(session, settings)
    for row in due_automation_rows(session, now=now):
        assignment = session.get(Assignment, row.assignment_id)
        if assignment is None:
            continue
        report["checked"] += 1
        try:
            outcome = service.reconcile(assignment, trigger="SCHEDULED", actor=None)
        except Exception:
            session.rollback()
            report["failed"] += 1
            log.warning(
                "scheduled reconciliation failed for an assignment",
                exc_info=True,
                extra={"extra_fields": {"assignment_id": str(row.assignment_id)}},
            )
            try:
                failed = session.get(AssignmentAutomation, row.id)
                target = session.get(Assignment, row.assignment_id)
                if failed is not None and target is not None:
                    failed.last_check_at = utcnow()
                    failed.last_check_trigger = "SCHEDULED"
                    failed.last_check_outcome = "FAILED"
                    failed.last_check_detail = {"reason": "the sweep raised"}
                    service.audit.record(
                        tenant_id=target.tenant_id,
                        action="automation.check_failed",
                        entity_type="assignment",
                        entity_id=target.id,
                        actor_type="WORKER",
                        actor_id=None,
                        detail={"trigger": "SCHEDULED"},
                    )
                    session.commit()
            except Exception:
                session.rollback()
            continue
        if outcome.outcome == "OK":
            report["queued"] += outcome.queued
        else:
            report["skipped"] += 1
    return report


def queue_event_driven_correction(
    session: Session,
    settings: Settings,
    *,
    tenant_id: uuid.UUID,
    assignment_id: uuid.UUID,
) -> ReconcileReport | None:
    """Queue the new submission's correction when the assignment asks for it.

    Called after a student document is stored.  It returns ``None`` when the
    assignment has not opted in, so the upload path costs nothing for the default
    configuration.  It never raises into the upload: the file is already stored,
    and failing the upload because automation could not run would lose a script.
    """

    row = session.scalar(
        select(AssignmentAutomation).where(
            AssignmentAutomation.tenant_id == tenant_id,
            AssignmentAutomation.assignment_id == assignment_id,
        )
    )
    if row is None or not row.event_driven or row.paused_at is not None:
        return None
    assignment = session.get(Assignment, assignment_id)
    if (
        assignment is None
        or assignment.tenant_id != tenant_id
        or assignment.status in CLOSED_TO_CORRECTION
    ):
        return None
    try:
        return AssignmentControlService(session, settings).reconcile(
            assignment, trigger="EVENT", actor=None
        )
    except Exception:
        session.rollback()
        log.warning(
            "event-driven correction could not be queued",
            exc_info=True,
            extra={"extra_fields": {"assignment_id": str(assignment_id)}},
        )
        return None
