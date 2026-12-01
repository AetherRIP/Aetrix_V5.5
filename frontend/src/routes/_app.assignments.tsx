import { useMemo, useState } from 'react'
import { createFileRoute, Link } from '@tanstack/react-router'
import { DataState } from '../components/app/DataState'
import { Panel } from '../components/app/PageBlocks'
import { StatePanel, StatusChip } from '../components/app/StatePanel'
import {
  AssignmentStatusChip,
  Breadcrumbs,
  count,
  formatDay,
} from '../components/assignment/AssignmentBits'
import { useEngineSession } from '../lib/api/session'
import { useResource } from '../lib/api/useResource'
import { workspaceCourses, type TeacherCourse } from '../lib/api/classroom'
import type { AssignmentListPage } from '../lib/api/types'
import { assignmentControlService } from '../lib/services'

export const Route = createFileRoute('/_app/assignments')({
  component: AllAssignments,
})

const PAGE = 25

const STATUSES = [
  { id: '', label: 'Any status' },
  { id: 'DRAFT', label: 'Draft' },
  { id: 'PUBLISHED', label: 'Published' },
  { id: 'CLOSED', label: 'Closed' },
  { id: 'ARCHIVED', label: 'Archived' },
] as const

type Focus = 'all' | 'review' | 'failed' | 'not_queued' | 'automated'

const FOCUS: readonly { id: Focus; label: string }[] = [
  { id: 'all', label: 'Everything' },
  { id: 'review', label: 'Review required' },
  { id: 'failed', label: 'Failed' },
  { id: 'not_queued', label: 'Not queued' },
  { id: 'automated', label: 'Automation on' },
]

/**
 * Every assignment this account may see.
 *
 * The engine answers with the assignments of the caller's own classes: a class
 * an account is not assigned to is absent from the response, not hidden by this
 * table.  The extra filters read the same response, so no additional request is
 * made for them.
 */
function AllAssignments() {
  const session = useEngineSession()
  const tenantId = session.tenantId
  const token = session.token
  const [courseId, setCourseId] = useState('')
  const [status, setStatus] = useState('')
  const [focus, setFocus] = useState<Focus>('all')
  const [limit, setLimit] = useState(PAGE)

  const [courses] = useResource<TeacherCourse[]>(
    `assignment-classes:${tenantId ?? 'none'}:${token ?? 'anonymous'}`,
    token && tenantId
      ? (signal) => workspaceCourses(tenantId, { token, signal })
      : null,
  )

  const [list, reload] = useResource<AssignmentListPage>(
    `all-assignments:${tenantId ?? 'none'}:${courseId}:${status}:${limit}:${token ?? 'anonymous'}`,
    token && tenantId
      ? (signal) =>
          assignmentControlService.list(
            tenantId,
            {
              course_id: courseId || undefined,
              status: status || undefined,
              limit,
            },
            { token, signal },
          )
      : null,
  )

  const items = list.state === 'ok' ? list.data.items : []
  const visible = useMemo(() => {
    if (focus === 'all') return items
    if (focus === 'review') return items.filter((row) => row.metrics.awaiting_review > 0)
    if (focus === 'failed') return items.filter((row) => row.metrics.failed > 0)
    if (focus === 'not_queued') return items.filter((row) => row.metrics.not_queued > 0)
    return items.filter((row) => row.automation.enabled)
  }, [items, focus])

  return (
    <div className="app-stack">
      <Breadcrumbs items={[{ label: 'Assignments' }]} />

      <Panel title="All assignments" note="Across the classes you may access">
        <p className="app-card__body">
          This list is a convenience, not the place work is managed: open an assignment to reach
          its control centre, or start from its class. Assignments in classes you are not assigned
          to are not returned by the engine.
        </p>
        <div className="app-filterbar" role="group" aria-label="Assignment filters">
          <label className="app-filter__field">
            <span className="app-form__label">Class</span>
            <select
              className="app-input"
              value={courseId}
              onChange={(event) => {
                setCourseId(event.target.value)
                setLimit(PAGE)
              }}
            >
              <option value="">Any class</option>
              {courses.state === 'ok'
                ? courses.data.map((course) => (
                    <option key={course.course_id} value={course.course_id}>
                      {course.name}
                      {course.section ? ` · ${course.section}` : ''}
                    </option>
                  ))
                : null}
            </select>
          </label>
          <label className="app-filter__field">
            <span className="app-form__label">Status</span>
            <select
              className="app-input"
              value={status}
              onChange={(event) => {
                setStatus(event.target.value)
                setLimit(PAGE)
              }}
            >
              {STATUSES.map((entry) => (
                <option key={entry.id} value={entry.id}>
                  {entry.label}
                </option>
              ))}
            </select>
          </label>
          <div className="app-filterbar__chips">
            {FOCUS.map((entry) => (
              <button
                key={entry.id}
                type="button"
                className={focus === entry.id ? 'app-filter is-active' : 'app-filter'}
                aria-pressed={focus === entry.id}
                onClick={() => setFocus(entry.id)}
              >
                {entry.label}
              </button>
            ))}
          </div>
        </div>
        <div className="app-inline-actions">
          <Link className="btn btn--small btn--outline" to="/classes">
            Browse classes
          </Link>
          <button type="button" className="btn btn--small btn--outline" onClick={reload}>
            Refresh
          </button>
        </div>
      </Panel>

      {session.status !== 'ready' ? (
        <StatePanel
          tone={session.status === 'loading' ? 'wip' : 'error'}
          title={
            session.status === 'loading'
              ? 'Reading your workspace access'
              : 'The engine did not return this account’s access'
          }
          capability="GET /api/v1/me"
        >
          <p>{session.reason ?? 'Assignments are listed only after the engine confirms the account.'}</p>
        </StatePanel>
      ) : (
        <DataState state={list} capability="GET /api/v1/workspaces/{id}/assignments/overview">
          <Panel title="Assignments" note={`${visible.length} shown`}>
            <div className="table-scroll">
              <table className="data-table">
                <caption className="visually-hidden">Assignments you may access</caption>
                <thead>
                  <tr>
                    <th scope="col">Assignment</th>
                    <th scope="col">Class</th>
                    <th scope="col">Status</th>
                    <th scope="col">Due</th>
                    <th scope="col">Students</th>
                    <th scope="col">Submitted</th>
                    <th scope="col">Corrected</th>
                    <th scope="col">Review</th>
                    <th scope="col">Failed</th>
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
                              {row.warnings[0]}
                            </span>
                          ) : null}
                        </td>
                        <td>
                          {row.assignment.course_id ? (
                            <Link
                              to="/classes/$courseId"
                              params={{ courseId: row.assignment.course_id }}
                            >
                              {row.assignment.class_name ?? row.assignment.course_id}
                            </Link>
                          ) : (
                            <span className="app-hint">No class</span>
                          )}
                        </td>
                        <td>
                          <AssignmentStatusChip status={row.assignment.status} />
                        </td>
                        <td className="mono">{formatDay(row.assignment.due_date)}</td>
                        <td className="mono">{count(row.metrics.roster_students)}</td>
                        <td className="mono">{row.metrics.submitted}</td>
                        <td className="mono">{row.metrics.corrected}</td>
                        <td className="mono">{row.metrics.awaiting_review}</td>
                        <td className="mono">{row.metrics.failed}</td>
                        <td>
                          <StatusChip tone={row.mark_scheme.ready ? 'ok' : 'attention'}>
                            {row.mark_scheme.ready ? 'Ready' : 'Not ready'}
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
                      <td colSpan={12} className="data-table__empty">
                        No assignment matches these filters.
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
            {list.state === 'ok' && list.data.has_more ? (
              <div className="app-inline-actions">
                <button
                  type="button"
                  className="btn btn--small btn--outline"
                  onClick={() => setLimit((value) => value + PAGE)}
                >
                  Load more
                </button>
              </div>
            ) : null}
          </Panel>
        </DataState>
      )}
    </div>
  )
}
