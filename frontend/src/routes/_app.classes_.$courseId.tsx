import { useMemo, useState } from 'react'
import { createFileRoute, Link } from '@tanstack/react-router'
import { DataState } from '../components/app/DataState'
import { Panel } from '../components/app/PageBlocks'
import { StatePanel, StatusChip } from '../components/app/StatePanel'
import {
  AssignmentStatusChip,
  Breadcrumbs,
  MetricGrid,
  count,
  formatDay,
  formatMoment,
} from '../components/assignment/AssignmentBits'
import { useEngineSession } from '../lib/api/session'
import { useResource } from '../lib/api/useResource'
import {
  classroomRoster,
  workspaceCourses,
  type RosterEntry,
  type TeacherCourse,
} from '../lib/api/classroom'
import type {
  AssignmentListPage,
  AssignmentSummary,
  AuditEvent,
  AuditEventPage,
  Blueprint,
  Exam,
  SchemeVersion,
} from '../lib/api/types'
import {
  assignmentControlService,
  assignmentService,
  examService,
  workspaceService,
} from '../lib/services'

export const Route = createFileRoute('/_app/classes_/$courseId')({
  component: ClassPage,
})

type Tab = 'overview' | 'assignments' | 'students' | 'activity'

const TABS: readonly { id: Tab; label: string }[] = [
  { id: 'overview', label: 'Overview' },
  { id: 'assignments', label: 'Assignments' },
  { id: 'students', label: 'Students' },
  { id: 'activity', label: 'Activity' },
]

type ListFilter = 'all' | 'PUBLISHED' | 'DRAFT' | 'CLOSED' | 'ARCHIVED' | 'processing' | 'completed'

const FILTERS: readonly { id: ListFilter; label: string }[] = [
  { id: 'all', label: 'All' },
  { id: 'PUBLISHED', label: 'Published' },
  { id: 'DRAFT', label: 'Drafts' },
  { id: 'CLOSED', label: 'Closed' },
  { id: 'ARCHIVED', label: 'Archived' },
  { id: 'processing', label: 'Processing' },
  { id: 'completed', label: 'Completed' },
]

function matches(summary: AssignmentSummary, filter: ListFilter): boolean {
  if (filter === 'all') return true
  if (filter === 'processing') return summary.metrics.processing > 0
  if (filter === 'completed') {
    return (
      summary.metrics.submitted > 0 &&
      summary.metrics.corrected + summary.metrics.awaiting_review >= summary.metrics.submitted
    )
  }
  return summary.assignment.status === filter
}

function ClassPage() {
  const { courseId } = Route.useParams()
  const session = useEngineSession()
  const tenantId = session.tenantId
  const token = session.token
  const [tab, setTab] = useState<Tab>('overview')
  const [filter, setFilter] = useState<ListFilter>('all')

  const [courses] = useResource<TeacherCourse[]>(
    `assignment-classes:${tenantId ?? 'none'}:${token ?? 'anonymous'}`,
    token && tenantId
      ? (signal) => workspaceCourses(tenantId, { token, signal })
      : null,
  )
  const course =
    courses.state === 'ok'
      ? courses.data.find((row) => row.course_id === courseId)
      : undefined

  const [assignments, reloadAssignments] = useResource<AssignmentListPage>(
    `class-assignments:${tenantId ?? 'none'}:${courseId}:${token ?? 'anonymous'}`,
    token && tenantId
      ? (signal) =>
          assignmentControlService.list(
            tenantId,
            { course_id: courseId, limit: 100 },
            { token, signal },
          )
      : null,
  )

  const [roster] = useResource<RosterEntry[]>(
    `class-roster:${tenantId ?? 'none'}:${courseId}:${token ?? 'anonymous'}`,
    token && tenantId
      ? (signal) => classroomRoster(tenantId, courseId, { token, signal })
      : null,
  )

  const [activity] = useResource<AuditEventPage>(
    `class-activity:${tenantId ?? 'none'}:${courseId}:${token ?? 'anonymous'}:${assignments.state === 'ok' ? assignments.data.items.length : 0}`,
    token && tenantId
      ? (signal) =>
          workspaceService.audit(
            tenantId,
            { entity_type: 'assignment', limit: 100 },
            { token, signal },
          )
      : null,
  )

  const items = assignments.state === 'ok' ? assignments.data.items : []
  const visible = useMemo(() => items.filter((row) => matches(row, filter)), [items, filter])
  // Counts by lifecycle are read from the assignments themselves; a class with no
  // assigned work shows zeros here because the list really is empty.
  const live = items.filter((row) => row.assignment.status === 'PUBLISHED')
  const totalSubmitted = live.reduce((sum, row) => sum + row.metrics.submitted, 0)
  const totalCorrected = live.reduce((sum, row) => sum + row.metrics.corrected, 0)
  const totalReview = live.reduce((sum, row) => sum + row.metrics.awaiting_review, 0)
  const totalFailed = live.reduce((sum, row) => sum + row.metrics.failed, 0)
  const canManage = session.capabilities.includes('manage_exams')

  const assignmentIds = useMemo(() => new Set(items.map((row) => row.assignment.id)), [items])
  const assignmentName = useMemo(() => {
    const map = new Map(items.map((row) => [row.assignment.id, row.assignment.name]))
    return (id: string) => map.get(id) ?? id.slice(0, 8)
  }, [items])

  return (
    <div className="app-stack">
      <Breadcrumbs
        items={[
          { label: 'Classes', to: '/classes' },
          { label: course ? course.name : courseId },
        ]}
      />

      <section className="record-head" aria-label="Class">
        <div>
          <p className="record-head__kicker mono">Class</p>
          <p className="record-head__id">{course ? course.name : courseId}</p>
          {course?.section ? <p className="app-hint">{course.section}</p> : null}
        </div>
        <div className="record-head__meta">
          {course ? (
            <StatusChip tone={course.course_state === 'ACTIVE' ? 'ok' : 'attention'}>
              {course.course_state.toLowerCase()}
            </StatusChip>
          ) : null}
          <Link className="btn btn--small btn--outline" to="/assignments">
            All assignments
          </Link>
        </div>
      </section>

      {courses.state === 'error' ? (
        <StatePanel tone="error" title={courses.reason} capability="GET /api/v1/workspaces/{id}/classroom/courses">
          <p>The class could not be loaded, so nothing on this page is assumed.</p>
        </StatePanel>
      ) : null}

      {courses.state === 'ok' && !course ? (
        <StatePanel tone="empty" title="This class is not allocated to your workspace" capability="GET /api/v1/workspaces/{id}/classroom/courses">
          <p>
            The engine reports no allocation for this course. A class that is not allocated is
            indistinguishable from one that does not exist, which is deliberate.
          </p>
        </StatePanel>
      ) : null}

      <div className="app-tabs" role="tablist" aria-label="Class sections">
        {TABS.map((entry) => (
          <button
            key={entry.id}
            type="button"
            role="tab"
            aria-selected={tab === entry.id}
            className={tab === entry.id ? 'app-tab is-active' : 'app-tab'}
            onClick={() => setTab(entry.id)}
          >
            {entry.label}
          </button>
        ))}
      </div>

      {tab === 'overview' ? (
        <DataState state={assignments} capability="GET /api/v1/workspaces/{id}/assignments/overview">
          <Panel title="Class at a glance" note="Counted from stored rows">
            <MetricGrid
              items={[
                {
                  label: 'Students on the roster',
                  value: count(course?.students ?? (roster.state === 'ok' ? roster.data.filter((r) => r.status === 'ACTIVE').length : null)),
                },
                { label: 'Assignments', value: String(items.length) },
                { label: 'Published', value: String(live.length) },
                { label: 'Submissions', value: String(totalSubmitted) },
                { label: 'Corrected', value: String(totalCorrected) },
                { label: 'Awaiting review', value: String(totalReview) },
                { label: 'Failed', value: String(totalFailed) },
              ]}
            />
            <div className="app-inline-actions">
              <button
                type="button"
                className="btn btn--small btn--outline"
                onClick={() => setTab('assignments')}
              >
                Open assignments
              </button>
              <Link className="btn btn--small btn--outline" to="/queue">
                Correction queue
              </Link>
            </div>
          </Panel>
        </DataState>
      ) : null}

      {tab === 'assignments' ? (
        <div className="app-stack">
          <DataState state={assignments} capability="GET /api/v1/workspaces/{id}/assignments/overview">
            <Panel title="Assignments" note={`${visible.length} of ${items.length}`}>
              <div className="app-filterbar" role="group" aria-label="Filter assignments">
                {FILTERS.map((entry) => (
                  <button
                    key={entry.id}
                    type="button"
                    className={filter === entry.id ? 'app-filter is-active' : 'app-filter'}
                    aria-pressed={filter === entry.id}
                    onClick={() => setFilter(entry.id)}
                  >
                    {entry.label}
                  </button>
                ))}
              </div>
              {filter === 'processing' || filter === 'completed' ? (
                <p className="app-hint">
                  This filter reads the assignment list of this class; a submission’s progress is
                  counted from its stored correction job.
                </p>
              ) : null}

              <div className="table-scroll">
                <table className="data-table">
                  <caption className="visually-hidden">Assignments in this class</caption>
                  <thead>
                    <tr>
                      <th scope="col">Assignment</th>
                      <th scope="col">Status</th>
                      <th scope="col">Due</th>
                      <th scope="col">Students</th>
                      <th scope="col">Submitted</th>
                      <th scope="col">Corrected</th>
                      <th scope="col">Review</th>
                      <th scope="col">Scheme</th>
                      <th scope="col">Automation</th>
                      <th scope="col">Open</th>
                    </tr>
                  </thead>
                  <tbody>
                    {visible.length > 0 ? (
                      visible.map((row) => (
                        <tr key={row.assignment.id}>
                          <td>
                            <Link
                              className="data-table__strong"
                              to="/assignments/$assignmentId"
                              params={{ assignmentId: row.assignment.id }}
                            >
                              {row.assignment.name}
                            </Link>
                            {row.warnings.length ? (
                              <span className="app-hint app-hint--block">
                                {row.warnings.length} warning(s)
                              </span>
                            ) : null}
                          </td>
                          <td>
                            <AssignmentStatusChip status={row.assignment.status} />
                          </td>
                          <td className="mono">{formatDay(row.assignment.due_date)}</td>
                          <td className="mono">{count(row.metrics.roster_students)}</td>
                          <td className="mono">{row.metrics.submitted}</td>
                          <td className="mono">{row.metrics.corrected}</td>
                          <td className="mono">{row.metrics.awaiting_review}</td>
                          <td>
                            <StatusChip tone={row.mark_scheme.ready ? 'ok' : 'attention'}>
                              {row.mark_scheme.ready
                                ? `v${row.mark_scheme.version ?? '—'} ready`
                                : 'Not ready'}
                            </StatusChip>
                          </td>
                          <td>
                            <StatusChip tone={row.automation.enabled ? 'ok' : 'neutral'}>
                              {row.automation.enabled ? 'On' : row.automation.configured ? 'Paused' : 'Off'}
                            </StatusChip>
                          </td>
                          <td>
                            <Link
                              className="btn btn--small btn--outline"
                              to="/assignments/$assignmentId"
                              params={{ assignmentId: row.assignment.id }}
                            >
                              Open
                            </Link>
                          </td>
                        </tr>
                      ))
                    ) : (
                      <tr>
                        <td colSpan={10} className="data-table__empty">
                          No assignment matches this filter.
                        </td>
                      </tr>
                    )}
                  </tbody>
                </table>
              </div>
            </Panel>
          </DataState>

          {canManage ? (
            <CreateAssignmentPanel
              courseId={courseId}
              token={token}
              onCreated={reloadAssignments}
            />
          ) : (
            <Panel title="Creating assignments" note="Set by the engine">
              <p className="panel-copy">
                Creating an assignment needs a teacher or administrator role. You can still open
                every assignment in this class and work through its reviews.
              </p>
            </Panel>
          )}
        </div>
      ) : null}

      {tab === 'students' ? (
        <DataState state={roster} capability="GET /api/v1/workspaces/{id}/classroom/courses/{course}/roster">
          <Panel title="Roster" note={`${roster.state === 'ok' ? roster.data.length : 0} student(s)`}>
            <div className="table-scroll">
              <table className="data-table">
                <caption className="visually-hidden">Students in this class</caption>
                <thead>
                  <tr>
                    <th scope="col">Student</th>
                    <th scope="col">Reference</th>
                    <th scope="col">Email</th>
                    <th scope="col">Matched by</th>
                    <th scope="col">State</th>
                  </tr>
                </thead>
                <tbody>
                  {roster.state === 'ok' && roster.data.length > 0 ? (
                    roster.data.map((entry) => (
                      <tr key={entry.google_user_id}>
                        <td>{entry.display_name ?? entry.google_name ?? '—'}</td>
                        <td className="mono">{entry.student_ref}</td>
                        <td>{entry.email ?? '—'}</td>
                        <td className="mono">{entry.match_source}</td>
                        <td>
                          <StatusChip tone={entry.status === 'ACTIVE' ? 'ok' : 'attention'}>
                            {entry.status.toLowerCase()}
                          </StatusChip>
                        </td>
                      </tr>
                    ))
                  ) : (
                    <tr>
                      <td colSpan={5} className="data-table__empty">
                        This class has no synced roster. A platform administrator can sync it from
                        Google Classroom.
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          </Panel>
        </DataState>
      ) : null}

      {tab === 'activity' ? (
        <DataState state={activity} capability="GET /api/v1/workspaces/{id}/audit">
          <Panel title="Recent activity" note="Assignment events for this class">
            {activity.state === 'ok' ? (
              <ActivityList
                events={activity.data.items.filter((event) =>
                  assignmentIds.has(event.entity_id),
                )}
                label={assignmentName}
              />
            ) : null}
          </Panel>
        </DataState>
      ) : null}
    </div>
  )
}

function ActivityList({
  events,
  label,
}: {
  events: AuditEvent[]
  label: (id: string) => string
}) {
  if (!events.length) {
    return <p className="app-hint">No assignment activity has been recorded for this class yet.</p>
  }
  return (
    <ul className="app-timeline">
      {events.map((event) => (
        <li key={event.id} className="app-timeline__row">
          <span className="app-timeline__action mono">{event.action}</span>
          <span className="app-timeline__subject">{label(event.entity_id)}</span>
          <span className="app-timeline__meta mono">
            {event.actor_type.toLowerCase()} · {formatMoment(event.created_at)}
          </span>
        </li>
      ))}
    </ul>
  )
}

/**
 * Create an assignment in this class.
 *
 * The paper must already be ready: an approved blueprint and an approved mark
 * scheme with reviewed criteria.  That is the engine's own gate, repeated here so
 * the reason a button is unavailable is visible before the request.
 */
function CreateAssignmentPanel({
  courseId,
  token,
  onCreated,
}: {
  courseId: string
  token: string | null
  onCreated: () => void
}) {
  const [open, setOpen] = useState(false)
  const [name, setName] = useState('')
  const [examId, setExamId] = useState('')
  const [asDraft, setAsDraft] = useState(false)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState<string | null>(null)
  const [created, setCreated] = useState<{ id: string; name: string } | null>(null)

  const [exams] = useResource<Exam[]>(
    `exams:${token ?? 'anonymous'}`,
    token ? (signal) => examService.list({ token, signal }) : null,
  )
  const [blueprint] = useResource<Blueprint>(
    `blueprint:${examId}`,
    examId && token
      ? (signal) => examService.blueprint(examId, { token, signal })
      : null,
  )
  const [schemes] = useResource<SchemeVersion[]>(
    `schemes:${examId}`,
    examId && token
      ? (signal) => examService.schemeVersions(examId, { token, signal })
      : null,
  )
  const approvedScheme =
    schemes.state === 'ok' ? schemes.data.find((version) => version.status === 'APPROVED') : undefined
  const approvedBlueprint = blueprint.state === 'ok' && blueprint.data.status === 'APPROVED'

  async function create(event: React.FormEvent) {
    event.preventDefault()
    if (!token || !examId || !name.trim()) return
    if (!approvedBlueprint || !approvedScheme) {
      setMessage('This paper needs an approved blueprint and an approved mark scheme first.')
      return
    }
    setBusy(true)
    setMessage(null)
    const result = await assignmentService.create(
      {
        exam_id: examId,
        blueprint_version_id: blueprint.state === 'ok' ? blueprint.data.id : '',
        scheme_version_id: approvedScheme.id,
        name: name.trim(),
        course_id: courseId,
        status: asDraft ? 'DRAFT' : 'PUBLISHED',
      },
      { token },
    )
    setBusy(false)
    if (result.status === 'ok') {
      setCreated({ id: result.data.id, name: result.data.name })
      setName('')
      setMessage(
        asDraft
          ? 'Draft created. It accepts no correction jobs until it is published.'
          : 'Assignment created and published.',
      )
      onCreated()
    } else {
      setMessage(result.reason)
    }
  }

  if (!open) {
    return (
      <Panel title="Create an assignment" note="In this class">
        <p className="app-card__body">
          An assignment needs a paper that is ready to mark: an approved blueprint and an approved
          mark scheme with reviewed criteria.
        </p>
        <div className="app-inline-actions">
          <button type="button" className="btn btn--small btn--primary" onClick={() => setOpen(true)}>
            Create assignment
          </button>
        </div>
      </Panel>
    )
  }

  return (
    <Panel title="Create an assignment" note="In this class">
      <form className="app-form" onSubmit={create}>
        <div className="app-form__row">
          <label className="app-form__label" htmlFor="new-assignment-name">
            Assignment title
          </label>
          <input
            id="new-assignment-name"
            className="app-input"
            value={name}
            onChange={(event) => setName(event.target.value)}
            maxLength={300}
            required
          />
        </div>
        <div className="app-form__row">
          <label className="app-form__label" htmlFor="new-assignment-exam">
            Paper
          </label>
          <select
            id="new-assignment-exam"
            className="app-input"
            value={examId}
            onChange={(event) => setExamId(event.target.value)}
            required
          >
            <option value="">Select a paper…</option>
            {exams.state === 'ok'
              ? exams.data.map((exam) => (
                  <option key={exam.id} value={exam.id}>
                    {exam.title}
                  </option>
                ))
              : null}
          </select>
          {exams.state === 'ok' && exams.data.length === 0 ? (
            <p className="app-hint">
              No paper exists yet. Nothing is invented here: create the paper, upload its mark
              scheme and approve its blueprint first.
            </p>
          ) : null}
        </div>
        {examId ? (
          <p className="app-hint mono">
            Blueprint:{' '}
            {blueprint.state === 'ok'
              ? `${blueprint.data.status} v${blueprint.data.version}`
              : 'not extracted'}{' '}
            · Scheme:{' '}
            {schemes.state === 'ok'
              ? approvedScheme
                ? `approved v${approvedScheme.version}`
                : 'none approved'
              : 'not loaded'}
          </p>
        ) : null}
        <label className="app-check">
          <input
            type="checkbox"
            checked={asDraft}
            onChange={(event) => setAsDraft(event.target.checked)}
          />
          <span>Keep it as a draft for now</span>
        </label>
        {message ? <p className="app-form__error">{message}</p> : null}
        <div className="app-inline-actions">
          <button
            type="submit"
            className="btn btn--small btn--primary"
            disabled={busy || !name.trim() || !examId || !approvedBlueprint || !approvedScheme}
          >
            {busy ? 'Creating…' : 'Create assignment'}
          </button>
          <button type="button" className="btn btn--small btn--outline" onClick={() => setOpen(false)}>
            Close
          </button>
          {created ? (
            <Link
              className="btn btn--small btn--outline"
              to="/assignments/$assignmentId"
              params={{ assignmentId: created.id }}
            >
              Open {created.name}
            </Link>
          ) : null}
        </div>
      </form>
    </Panel>
  )
}
