import { useEffect, useState } from 'react'
import { createFileRoute, Link } from '@tanstack/react-router'
import { DataState } from '../components/app/DataState'
import { Panel } from '../components/app/PageBlocks'
import { StatusChip } from '../components/app/StatePanel'
import {
  AssignmentStatusChip,
  Breadcrumbs,
  MetricGrid,
  ProgressBar,
  Warnings,
  count,
  formatDay,
  formatMoment,
  jobLabel,
  jobTone,
  resultStateLabel,
  resultStateTone,
} from '../components/assignment/AssignmentBits'
import { useEngineSession } from '../lib/api/session'
import { useResource } from '../lib/api/useResource'
import { useCapability } from '../lib/capabilities'
import type {
  AssignmentActivityPage,
  AssignmentOverview,
  AssignmentResults,
  AssignmentReviewPage,
  AssignmentSubmissionPage,
  AssignmentSubmissionRow,
  Blueprint,
  BlueprintReview,
  ExtractionJobBatch,
  ExtractionJobDetail,
  SchemeCriterion,
  SchemeVersion,
} from '../lib/api/types'
import {
  assignmentControlService,
  examService,
  queueService,
  sha256File,
  submissionService,
} from '../lib/services'

// The trailing underscore keeps this route out of `_app.assignments.tsx`, which
// renders no outlet.
export const Route = createFileRoute('/_app/assignments_/$assignmentId')({
  component: AssignmentControlCentre,
})

type Tab =
  | 'overview'
  | 'configuration'
  | 'scheme'
  | 'automation'
  | 'submissions'
  | 'results'
  | 'activity'

const TABS: readonly { id: Tab; label: string }[] = [
  { id: 'overview', label: 'Overview' },
  { id: 'configuration', label: 'Configuration' },
  { id: 'scheme', label: 'Mark Scheme' },
  { id: 'automation', label: 'Automation' },
  { id: 'submissions', label: 'Submissions' },
  { id: 'results', label: 'Results' },
  { id: 'activity', label: 'Activity' },
]

const ACTIVE_EXTRACTION_STATES = new Set([
  'QUEUED',
  'VALIDATING',
  'PLANNING',
  'RUNNING',
  'MERGING',
  'VALIDATING_RESULT',
  'RETRY_WAIT',
])

const SCHEDULE_CHOICES = [
  { value: 0, label: 'Disabled' },
  { value: 15, label: 'Every 15 minutes' },
  { value: 30, label: 'Every 30 minutes' },
  { value: 60, label: 'Every hour' },
  { value: 360, label: 'Every 6 hours' },
  { value: 1440, label: 'Once daily' },
]

function AssignmentControlCentre() {
  const { assignmentId } = Route.useParams()
  const session = useEngineSession()
  const [tab, setTab] = useState<Tab>('overview')
  const [nonce, setNonce] = useState(0)
  const [notice, setNotice] = useState<string | null>(null)

  const [overviewState, reloadOverview] = useResource<AssignmentOverview>(
    `assignment-overview:${assignmentId}:${nonce}:${session.token ?? 'anonymous'}`,
    session.token
      ? (signal) => assignmentControlService.overview(assignmentId, { token: session.token, signal })
      : null,
  )
  const overview = overviewState.state === 'ok' ? overviewState.data : null
  const assignment = overview?.assignment ?? null

  function refresh(message?: string) {
    if (message) setNotice(message)
    setNonce((value) => value + 1)
    reloadOverview()
  }

  return (
    <div className="app-stack">
      <Breadcrumbs
        items={[
          { label: 'Classes', to: '/classes' },
          assignment?.course_id
            ? {
                label: assignment.class_name ?? assignment.course_id,
                to: '/classes/$courseId' as const,
                params: { courseId: assignment.course_id },
              }
            : { label: 'Assignments', to: '/assignments' as const },
          { label: assignment?.name ?? assignmentId },
        ]}
      />

      <section className="record-head" aria-label="Assignment">
        <div>
          <p className="record-head__kicker mono">Assignment</p>
          <p className="record-head__id">{assignment?.name ?? assignmentId}</p>
          <p className="app-hint">
            {assignment?.class_name ??
              (assignment ? 'No class attached' : 'Loading the assignment record…')}
            {' · '}
            <span className="mono">{assignmentId}</span>
          </p>
        </div>
        <div className="record-head__meta">
          {assignment ? <AssignmentStatusChip status={assignment.status} /> : null}
          {assignment?.results_released_at ? (
            <StatusChip tone="ok">Grades released</StatusChip>
          ) : (
            <StatusChip tone="neutral">Grades private</StatusChip>
          )}
          <Link className="btn btn--small btn--outline" to="/assignments">
            All assignments
          </Link>
        </div>
      </section>

      {notice ? (
        <p className="app-message" role="status">
          {notice}
        </p>
      ) : null}

      <div className="app-tabs" role="tablist" aria-label="Assignment sections">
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

      <DataState state={overviewState} capability="GET /api/v1/assignments/{id}/overview">
        {overview ? (
          <>
            {tab === 'overview' ? (
              <OverviewTab
                overview={overview}
                token={session.token}
                onTab={setTab}
                refresh={refresh}
              />
            ) : null}
            {tab === 'configuration' ? (
              <ConfigurationTab overview={overview} token={session.token} refresh={refresh} />
            ) : null}
            {tab === 'scheme' ? (
              <MarkSchemeTab overview={overview} token={session.token} refresh={refresh} />
            ) : null}
            {tab === 'automation' ? (
              <AutomationTab overview={overview} token={session.token} refresh={refresh} />
            ) : null}
            {tab === 'submissions' ? (
              <SubmissionsTab overview={overview} token={session.token} refresh={refresh} />
            ) : null}
            {tab === 'results' ? (
              <ResultsTab overview={overview} token={session.token} refresh={refresh} />
            ) : null}
            {tab === 'activity' ? (
              <ActivityTab assignmentId={assignmentId} token={session.token} />
            ) : null}
          </>
        ) : null}
      </DataState>
    </div>
  )
}

// ---------------------------------------------------------------- overview

function OverviewTab({
  overview,
  token,
  onTab,
  refresh,
}: {
  overview: AssignmentOverview
  token: string | null
  onTab: (tab: Tab) => void
  refresh: (message?: string) => void
}) {
  const { assignment, metrics, mark_scheme: scheme, automation, permissions, warnings } = overview
  const [busy, setBusy] = useState(false)
  const [report, setReport] = useState<string | null>(null)

  async function runNow() {
    if (!token) return
    setBusy(true)
    setReport(null)
    const result = await assignmentControlService.runCheck(assignment.id, { token })
    setBusy(false)
    if (result.status !== 'ok') {
      setReport(result.reason)
      return
    }
    setReport(
      result.data.outcome === 'SKIPPED'
        ? `No work was queued: ${result.data.reason ?? 'the check was skipped.'}`
        : `Check finished: ${result.data.eligible} eligible, ${result.data.queued} queued, ${result.data.existing} already had a job.`,
    )
    refresh()
  }

  async function toggleAutomation() {
    if (!token) return
    setBusy(true)
    const result = await assignmentControlService.updateAutomation(
      assignment.id,
      { event_driven: !automation.event_driven },
      { token },
    )
    setBusy(false)
    refresh(result.status === 'ok' ? 'Automation updated.' : result.reason)
  }

  const known = metrics.submitted

  return (
    <div className="app-stack">
      <Warnings items={warnings} />

      <Panel title="Progress" note="Counted from stored submissions and jobs">
        <MetricGrid
          items={[
            { label: 'Students', value: count(metrics.roster_students), note: 'Class roster' },
            { label: 'Submitted', value: String(metrics.submitted) },
            { label: 'Missing', value: count(metrics.missing), note: metrics.missing === null ? 'No roster' : undefined },
            { label: 'Corrected', value: String(metrics.corrected) },
            { label: 'Processing', value: String(metrics.processing) },
            { label: 'Awaiting review', value: String(metrics.awaiting_review) },
            { label: 'Failed', value: String(metrics.failed) },
            { label: 'Not queued', value: String(metrics.not_queued) },
          ]}
        />
        <div className="app-split app-split--tight">
          <div>
            <p className="app-form__label">Correction progress</p>
            <ProgressBar
              value={metrics.corrected}
              max={Math.max(known, 1)}
              label="Corrected submissions"
            />
          </div>
          <div>
            <p className="app-form__label">Human review</p>
            <ProgressBar
              value={metrics.corrected - metrics.awaiting_review < 0 ? 0 : metrics.corrected - metrics.awaiting_review}
              max={Math.max(known, 1)}
              label="Reviewed submissions"
            />
          </div>
        </div>
      </Panel>

      <div className="app-split">
        <Panel title="Mark scheme" note={scheme.ready ? 'Ready to mark' : 'Blocking marking'}>
          <dl className="app-definitions">
            <div>
              <dt>Version in use</dt>
              <dd className="mono">
                {scheme.version ? `v${scheme.version} · ${scheme.status}` : 'None attached'}
              </dd>
            </div>
            <div>
              <dt>Criteria approved</dt>
              <dd className="mono">{formatMoment(scheme.criteria_approved_at)}</dd>
            </div>
            <div>
              <dt>State</dt>
              <dd>
                <StatusChip tone={scheme.ready ? 'ok' : 'attention'}>
                  {scheme.ready ? 'Ready' : 'Not ready'}
                </StatusChip>
              </dd>
            </div>
          </dl>
          {scheme.reason ? <p className="app-hint">{scheme.reason}</p> : null}
          <div className="app-inline-actions">
            <button type="button" className="btn btn--small btn--outline" onClick={() => onTab('scheme')}>
              Open mark scheme
            </button>
          </div>
        </Panel>

        <Panel title="Automation" note={automation.enabled ? 'Running' : 'Paused'}>
          <dl className="app-definitions">
            <div>
              <dt>New submissions</dt>
              <dd>{automation.event_driven ? 'Queued automatically' : 'Wait for a check'}</dd>
            </div>
            <div>
              <dt>Reconciliation</dt>
              <dd className="mono">
                {automation.schedule_minutes > 0
                  ? `Every ${automation.schedule_minutes} min`
                  : 'Disabled'}
              </dd>
            </div>
            <div>
              <dt>Last check</dt>
              <dd className="mono">
                {formatMoment(automation.last_check_at)} · {automation.last_check_outcome ?? '—'}
              </dd>
            </div>
            <div>
              <dt>Next check</dt>
              <dd className="mono">
                {automation.next_check_at
                  ? formatMoment(automation.next_check_at)
                  : automation.due_now
                    ? 'Due now'
                    : '—'}
              </dd>
            </div>
          </dl>
          {report ? <p className="app-hint">{report}</p> : null}
          <div className="app-inline-actions">
            <button
              type="button"
              className="btn btn--small btn--primary"
              disabled={busy || !permissions.can_manage}
              onClick={() => void runNow()}
            >
              {busy ? 'Checking…' : 'Run correction now'}
            </button>
            <button
              type="button"
              className="btn btn--small btn--outline"
              disabled={busy || !permissions.can_manage}
              onClick={() => void toggleAutomation()}
            >
              {automation.event_driven ? 'Pause new submissions' : 'Queue new submissions'}
            </button>
            <button type="button" className="btn btn--small btn--outline" onClick={() => onTab('automation')}>
              Automation settings
            </button>
          </div>
        </Panel>
      </div>

      <div className="app-split">
        <Panel title="Assignment" note="What this work is">
          <dl className="app-definitions">
            <div>
              <dt>Class</dt>
              <dd>
                {assignment.course_id ? (
                  <Link to="/classes/$courseId" params={{ courseId: assignment.course_id }}>
                    {assignment.class_name ?? assignment.course_id}
                  </Link>
                ) : (
                  <span className="app-hint">No class attached</span>
                )}
              </dd>
            </div>
            <div>
              <dt>Due</dt>
              <dd className="mono">{formatMoment(assignment.due_date)}</dd>
            </div>
            <div>
              <dt>Published</dt>
              <dd className="mono">
                {assignment.published_at ? formatMoment(assignment.published_at) : 'Not recorded'}
              </dd>
            </div>
            <div>
              <dt>Review mode</dt>
              <dd className="mono">{assignment.review_mode}</dd>
            </div>
            <div>
              <dt>Completion threshold</dt>
              <dd className="mono">{Math.round(assignment.completion_threshold * 100)}%</dd>
            </div>
          </dl>
          <div className="app-inline-actions">
            <button
              type="button"
              className="btn btn--small btn--outline"
              onClick={() => onTab('configuration')}
            >
              Edit assignment
            </button>
            <button
              type="button"
              className="btn btn--small btn--outline"
              onClick={() => onTab('results')}
            >
              View results
            </button>
          </div>
        </Panel>

        <Panel title="Latest activity" note="Newest first">
          {overview.latest_activity.length ? (
            <ul className="app-timeline">
              {overview.latest_activity.map((event) => (
                <li key={event.id} className="app-timeline__row">
                  <span className="app-timeline__action mono">{event.action}</span>
                  <span className="app-timeline__meta mono">
                    {event.actor_type.toLowerCase()} · {formatMoment(event.created_at)}
                  </span>
                </li>
              ))}
            </ul>
          ) : (
            <p className="app-hint">No activity has been recorded for this assignment yet.</p>
          )}
          <div className="app-inline-actions">
            <button type="button" className="btn btn--small btn--outline" onClick={() => onTab('activity')}>
              Full history
            </button>
          </div>
        </Panel>
      </div>
    </div>
  )
}

// ----------------------------------------------------------- configuration

function ConfigurationTab({
  overview,
  token,
  refresh,
}: {
  overview: AssignmentOverview
  token: string | null
  refresh: (message?: string) => void
}) {
  const { assignment, permissions, mark_scheme: scheme, metrics } = overview
  const [name, setName] = useState(assignment.name)
  const [instructions, setInstructions] = useState(assignment.instructions ?? '')
  const [dueDate, setDueDate] = useState(toLocalInput(assignment.due_date))
  const [reviewMode, setReviewMode] = useState(assignment.review_mode)
  const [threshold, setThreshold] = useState(String(assignment.completion_threshold))
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState<string | null>(null)

  useEffect(() => {
    setName(assignment.name)
    setInstructions(assignment.instructions ?? '')
    setDueDate(toLocalInput(assignment.due_date))
    setReviewMode(assignment.review_mode)
    setThreshold(String(assignment.completion_threshold))
  }, [assignment])

  async function save(event: React.FormEvent) {
    event.preventDefault()
    if (!token) return
    const thresholdValue = Number.parseFloat(threshold)
    if (!Number.isFinite(thresholdValue) || thresholdValue < 0 || thresholdValue > 1) {
      setMessage('The completion threshold must be between 0 and 1.')
      return
    }
    setBusy(true)
    setMessage(null)
    const result = await assignmentControlService.updateConfiguration(
      assignment.id,
      {
        name: name.trim(),
        instructions: instructions.trim() ? instructions : null,
        due_date: dueDate ? new Date(dueDate).toISOString() : null,
        review_mode: reviewMode,
        completion_threshold: thresholdValue,
      },
      { token },
    )
    setBusy(false)
    if (result.status !== 'ok') {
      setMessage(result.reason)
      return
    }
    setMessage('Configuration saved.')
    refresh('Configuration saved.')
  }

  async function lifecycle(action: 'PUBLISH' | 'CLOSE' | 'REOPEN' | 'ARCHIVE' | 'UNARCHIVE') {
    if (!token) return
    const confirmation =
      action === 'ARCHIVE'
        ? 'Archive this assignment? Its submissions, results and history are kept, and automation stops.'
        : action === 'CLOSE'
          ? 'Close this assignment? Existing work can continue processing; new submissions follow the late rules.'
          : null
    if (confirmation && !window.confirm(confirmation)) return
    setBusy(true)
    setMessage(null)
    const result = await assignmentControlService.lifecycle(
      assignment.id,
      { action, reason: action === 'ARCHIVE' ? 'archived from the control centre' : undefined },
      { token },
    )
    setBusy(false)
    if (result.status !== 'ok') {
      setMessage(result.reason)
      return
    }
    refresh(`Assignment ${result.data.status.toLowerCase()}.`)
  }

  return (
    <div className="app-stack">
      <Panel title="Configuration" note="Saved to the engine, not this tab">
        <form className="app-form" onSubmit={save}>
          <div className="app-form__row">
            <label className="app-form__label" htmlFor="config-name">
              Title
            </label>
            <input
              id="config-name"
              className="app-input"
              value={name}
              onChange={(event) => setName(event.target.value)}
              maxLength={300}
              required
              disabled={!permissions.can_manage || assignment.status === 'ARCHIVED'}
            />
          </div>
          <div className="app-form__row">
            <label className="app-form__label" htmlFor="config-instructions">
              Instructions for students
            </label>
            <textarea
              id="config-instructions"
              className="app-input app-input--area"
              value={instructions}
              onChange={(event) => setInstructions(event.target.value)}
              rows={5}
              maxLength={20000}
              disabled={!permissions.can_manage || assignment.status === 'ARCHIVED'}
            />
          </div>
          <div className="app-form__row">
            <label className="app-form__label" htmlFor="config-due">
              Due date
            </label>
            <input
              id="config-due"
              className="app-input"
              type="datetime-local"
              value={dueDate}
              onChange={(event) => setDueDate(event.target.value)}
              disabled={!permissions.can_manage || assignment.status === 'ARCHIVED'}
            />
            <p className="app-hint">
              Stored with a time zone. A submission after this moment is reported as late.
            </p>
          </div>
          <div className="app-form__row">
            <label className="app-form__label" htmlFor="config-mode">
              Review mode
            </label>
            <select
              id="config-mode"
              className="app-input"
              value={reviewMode}
              onChange={(event) => setReviewMode(event.target.value as typeof reviewMode)}
              disabled={!permissions.can_manage || assignment.status === 'ARCHIVED'}
            >
              <option value="ECONOMY">Economy</option>
              <option value="BALANCED">Balanced</option>
              <option value="ACCURACY">Accuracy</option>
            </select>
            <p className="app-hint">
              This chooses how much independent checking a future run performs. It cannot lower the
              platform’s confidence policy: a decision at or below 0.90 still needs a person.
            </p>
          </div>
          <div className="app-form__row">
            <label className="app-form__label" htmlFor="config-threshold">
              Completion threshold (0–1)
            </label>
            <input
              id="config-threshold"
              className="app-input"
              type="number"
              min={0}
              max={1}
              step={0.05}
              value={threshold}
              onChange={(event) => setThreshold(event.target.value)}
              disabled={!permissions.can_manage || assignment.status === 'ARCHIVED'}
            />
          </div>
          {message ? <p className="app-form__error">{message}</p> : null}
          <div className="app-inline-actions">
            <button
              type="submit"
              className="btn btn--small btn--primary"
              disabled={busy || !permissions.can_manage || assignment.status === 'ARCHIVED'}
            >
              {busy ? 'Saving…' : 'Save changes'}
            </button>
            <button
              type="button"
              className="btn btn--small btn--outline"
              onClick={() => setMessage('Nothing is saved until you choose Save changes.')}
            >
              Check fields
            </button>
          </div>
        </form>
      </Panel>

      <Panel title="Marking contract" note="Read-only by design">
        <p className="app-card__body">
          The paper, blueprint and mark scheme are not editable here. {metrics.submitted > 0
            ? `${metrics.submitted} submission(s) already exist, and changing the marking contract under them would silently change what past results mean. `
            : ''}
          Replace the mark scheme by uploading a new version in the Mark Scheme tab; a new version
          is transcribed and approved on its own, and earlier results keep the version they used.
        </p>
        <dl className="app-definitions">
          <div>
            <dt>Mark scheme</dt>
            <dd className="mono">
              {scheme.version ? `v${scheme.version} · ${scheme.status}` : 'None attached'}
            </dd>
          </div>
          <div>
            <dt>Class</dt>
            <dd>{assignment.class_name ?? 'No class attached'}</dd>
          </div>
        </dl>
      </Panel>

      <Panel title="Lifecycle" note={`Currently ${assignment.status.toLowerCase()}`}>
        <p className="app-card__body">
          A draft accepts no correction jobs. A published assignment is open for work; closing it
          keeps existing work processable while new submissions follow the late rules. Archiving
          removes it from active lists and stops automation, and keeps every submission, result,
          mark scheme and event.
        </p>
        <div className="app-inline-actions">
          {assignment.status === 'DRAFT' || assignment.status === 'CLOSED' ? (
            <button
              type="button"
              className="btn btn--small btn--primary"
              disabled={busy || !permissions.can_manage}
              onClick={() => void lifecycle(assignment.status === 'CLOSED' ? 'REOPEN' : 'PUBLISH')}
            >
              {assignment.status === 'CLOSED' ? 'Reopen' : 'Publish'}
            </button>
          ) : null}
          {assignment.status === 'PUBLISHED' ? (
            <button
              type="button"
              className="btn btn--small btn--outline"
              disabled={busy || !permissions.can_manage}
              onClick={() => void lifecycle('CLOSE')}
            >
              Close assignment
            </button>
          ) : null}
          {assignment.status !== 'ARCHIVED' ? (
            <button
              type="button"
              className="btn btn--small btn--outline"
              disabled={busy || !permissions.can_manage}
              onClick={() => void lifecycle('ARCHIVE')}
            >
              Archive
            </button>
          ) : (
            <button
              type="button"
              className="btn btn--small btn--outline"
              disabled={busy || !permissions.can_manage}
              onClick={() => void lifecycle('UNARCHIVE')}
            >
              Unarchive
            </button>
          )}
        </div>
      </Panel>
    </div>
  )
}

function toLocalInput(value: string | null): string {
  if (!value) return ''
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  const pad = (part: number) => String(part).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`
}

// -------------------------------------------------------------- mark scheme

function MarkSchemeTab({
  overview,
  token,
  refresh,
}: {
  overview: AssignmentOverview
  token: string | null
  refresh: (message?: string) => void
}) {
  const { assignment, mark_scheme: state, permissions } = overview
  const examId = assignment.exam_id
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState<string | null>(null)
  const [schemeTitle, setSchemeTitle] = useState('')
  const [schemeFile, setSchemeFile] = useState<File | null>(null)
  const [approvalReason, setApprovalReason] = useState('')
  const [blueprintJob, setBlueprintJob] = useState<ExtractionJobDetail | null>(null)
  const [criteriaJob, setCriteriaJob] = useState<ExtractionJobDetail | null>(null)
  const [review, setReview] = useState<BlueprintReview | null>(null)

  const [schemesState, reloadSchemes] = useResource<SchemeVersion[]>(
    `assignment-schemes:${examId}:${overview.assignment.scheme_version_id ?? 'none'}`,
    token ? (signal) => examService.schemeVersions(examId, { token, signal }) : null,
  )
  const [blueprintState, reloadBlueprint] = useResource<Blueprint>(
    `assignment-blueprint:${examId}`,
    token ? (signal) => examService.blueprint(examId, { token, signal }) : null,
  )
  const reviewScheme =
    schemesState.state === 'ok'
      ? (schemesState.data.find((version) => version.status === 'DRAFT') ??
        schemesState.data.find((version) => version.id === assignment.scheme_version_id) ??
        schemesState.data.find((version) => version.status === 'APPROVED'))
      : undefined
  const [criteriaState, reloadCriteria] = useResource<SchemeCriterion[]>(
    `assignment-criteria:${reviewScheme?.id ?? 'none'}`,
    reviewScheme && token
      ? (signal) => examService.schemeCriteria(reviewScheme.id, { token, signal })
      : null,
  )
  const criteriaRows = criteriaState.state === 'ok' ? criteriaState.data : []
  const blueprint = blueprintState.state === 'ok' ? blueprintState.data : null
  const authoring = useCapability('scheme_criteria_authoring')
  const canAuthor = Boolean(
    permissions.can_manage && authoring && reviewScheme && blueprint?.status === 'APPROVED' && !reviewScheme.criteria_approved_at,
  )
  //: The scoreable leaves of the approved blueprint. A question with
  //: subquestions is marked through its children, never the parent.
  const criterionLeaves: { id: string; max: number }[] = []
  for (const question of blueprint?.structure.questions ?? []) {
    const leaves = question.subquestions.length ? question.subquestions : [question]
    for (const leaf of leaves) {
      if (!leaf.excluded) criterionLeaves.push({ id: leaf.question_id, max: leaf.max_marks })
    }
  }
  const [criterionQuestion, setCriterionQuestion] = useState('')
  const [criterionCode, setCriterionCode] = useState('M1')
  const [criterionMarks, setCriterionMarks] = useState('1')
  const [criterionText, setCriterionText] = useState('')
  const [criterionAnswer, setCriterionAnswer] = useState('')
  const [editingCriterion, setEditingCriterion] = useState<string | null>(null)

  async function saveCriterion(event: React.FormEvent) {
    event.preventDefault()
    if (!token || !reviewScheme || !blueprint) return
    const question = criterionQuestion || criterionLeaves[0]?.id
    const marks = Number.parseInt(criterionMarks, 10)
    if (!question || !Number.isFinite(marks) || marks < 1 || !criterionText.trim()) {
      setMessage('Enter a question, a positive mark value and the criterion text.')
      return
    }
    setBusy(true)
    setMessage(null)
    if (editingCriterion) {
      const result = await examService.updateSchemeCriterion(
        reviewScheme.id,
        editingCriterion,
        {
          blueprint_version_id: blueprint.id,
          marks,
          description: criterionText.trim(),
          expected_answer: criterionAnswer.trim() || null,
        },
        { token },
      )
      setBusy(false)
      if (result.status !== 'ok') {
        setMessage(result.reason)
        return
      }
      setMessage('Criterion updated. Approve the criteria when the set is complete.')
    } else {
      const code = criterionCode.trim().toUpperCase() || 'M1'
      const ordinal = criteriaRows.filter(
        (criterion) =>
          criterion.question_id === question && criterion.code.toUpperCase() === code,
      ).length
      const result = await examService.createSchemeCriterion(
        reviewScheme.id,
        {
          blueprint_version_id: blueprint.id,
          question_id: question,
          code,
          marks,
          ordinal,
          description: criterionText.trim(),
          expected_answer: criterionAnswer.trim() || null,
        },
        { token },
      )
      setBusy(false)
      if (result.status !== 'ok') {
        setMessage(result.reason)
        return
      }
      setMessage(`Criterion ${code} added for question ${question}.`)
    }
    setEditingCriterion(null)
    setCriterionText('')
    setCriterionAnswer('')
    setCriterionMarks('1')
    reloadCriteria()
    reloadSchemes()
  }

  function startEditCriterion(criterion: SchemeCriterion) {
    setEditingCriterion(criterion.id)
    setCriterionQuestion(criterion.question_id)
    setCriterionCode(criterion.code)
    setCriterionMarks(String(criterion.marks))
    setCriterionText(criterion.description)
    setCriterionAnswer(criterion.expected_answer ?? '')
    setMessage(null)
  }

  async function removeCriterion(criterionId: string) {
    if (!token || !reviewScheme) return
    if (!window.confirm('Remove this mark point? It is not stored until you approve again.')) return
    setBusy(true)
    const result = await examService.deleteSchemeCriterion(reviewScheme.id, criterionId, {
      token,
    })
    setBusy(false)
    if (result.status === 'ok') {
      if (editingCriterion === criterionId) setEditingCriterion(null)
      setMessage('Criterion removed.')
      reloadCriteria()
    } else {
      setMessage(result.reason)
    }
  }

  useEffect(() => {
    if (!token) return
    let alive = true
    void examService.latestExtraction(examId, 'BLUEPRINT', { token }).then((result) => {
      if (alive && result.status === 'ok' && result.data) setBlueprintJob(result.data)
    })
    void examService.latestExtraction(examId, 'CRITERIA', { token }).then((result) => {
      if (alive && result.status === 'ok' && result.data) setCriteriaJob(result.data)
    })
    void examService.blueprintReview(examId, { token }).then((result) => {
      if (alive && result.status === 'ok') setReview(result.data)
    })
    return () => {
      alive = false
    }
  }, [examId, token])

  useEffect(() => {
    if (!token) return
    const active = [blueprintJob, criteriaJob].find(
      (job): job is ExtractionJobDetail => Boolean(job) && ACTIVE_EXTRACTION_STATES.has(job!.state),
    )
    if (!active) return
    const timer = window.setInterval(() => {
      void examService.extractionJob(active.id, { token }).then((result) => {
        if (result.status !== 'ok') return
        if (result.data.extraction_type === 'CRITERIA') {
          setCriteriaJob(result.data)
          if (result.data.state === 'SUCCEEDED') {
            reloadCriteria()
            reloadSchemes()
          }
          return
        }
        setBlueprintJob(result.data)
        if (result.data.state === 'SUCCEEDED') {
          reloadBlueprint()
          void examService.blueprintReview(examId, { token }).then((next) => {
            if (next.status === 'ok') setReview(next.data)
          })
        }
      })
    }, 3000)
    return () => window.clearInterval(timer)
  }, [blueprintJob, criteriaJob, examId, token, reloadBlueprint, reloadCriteria, reloadSchemes])

  const extractionJob =
    blueprintJob && criteriaJob
      ? new Date(criteriaJob.updated_at ?? criteriaJob.created_at) >
        new Date(blueprintJob.updated_at ?? blueprintJob.created_at)
        ? criteriaJob
        : blueprintJob
      : (criteriaJob ?? blueprintJob)
  const extractionActive = Boolean(extractionJob && ACTIVE_EXTRACTION_STATES.has(extractionJob.state))

  async function uploadScheme(event: React.FormEvent) {
    event.preventDefault()
    if (!token || !schemeFile) return
    setBusy(true)
    setMessage(null)
    const result = await examService.uploadScheme(
      examId,
      schemeTitle.trim() || schemeFile.name,
      schemeFile,
      { token },
    )
    setBusy(false)
    if (result.status !== 'ok') {
      setMessage(result.reason)
      return
    }
    setSchemeFile(null)
    setSchemeTitle('')
    setMessage('Scheme stored as a new draft version. Review it, then approve it.')
    reloadSchemes()
    refresh()
  }

  async function useVersion(version: SchemeVersion) {
    if (!token) return
    if (
      !window.confirm(
        `Mark new runs against v${version.version}? Runs already created keep the version ` +
          'they used, so earlier results are not rewritten.',
      )
    ) {
      return
    }
    setBusy(true)
    setMessage(null)
    const result = await assignmentControlService.attachScheme(assignment.id, version.id, {
      token,
    })
    setBusy(false)
    if (result.status !== 'ok') {
      setMessage(result.reason)
      return
    }
    setMessage(`v${version.version} now marks new runs. Existing jobs are unchanged.`)
    reloadSchemes()
    refresh()
  }

  async function approveScheme(versionId: string) {
    if (!token || !approvalReason.trim()) return
    setBusy(true)
    const result = await examService.approveScheme(versionId, approvalReason.trim(), { token })
    setBusy(false)
    setMessage(result.status === 'ok' ? 'Scheme version approved.' : result.reason)
    reloadSchemes()
    refresh()
  }

  async function extractBlueprint() {
    if (!token || !reviewScheme) return
    setBusy(true)
    const result = await examService.extract(examId, reviewScheme.id, { token })
    setBusy(false)
    if (result.status === 'ok') {
      setBlueprintJob({ ...result.data.job, batches: [], events: [] })
      setMessage('Blueprint extraction queued. It runs on the engine, not in this tab.')
    } else {
      setMessage(result.reason)
    }
  }

  async function approveDraft() {
    if (!token || !review?.draft || !approvalReason.trim()) return
    setBusy(true)
    const result = await examService.approveBlueprintVersion(
      examId,
      review.draft.id,
      approvalReason.trim(),
      { token },
    )
    setBusy(false)
    if (result.status !== 'ok') {
      setMessage(result.reason)
      return
    }
    setMessage(`Blueprint v${result.data.version} approved.`)
    reloadBlueprint()
    refresh()
  }

  async function extractCriteria() {
    if (!token || !reviewScheme || !blueprint) return
    setBusy(true)
    const result = await examService.extractSchemeCriteria(reviewScheme.id, blueprint.id, { token })
    setBusy(false)
    if (result.status === 'ok') {
      setCriteriaJob({ ...result.data.job, batches: [], events: [] })
      setMessage('Criteria transcription queued. It is reused by every submission of this paper.')
    } else {
      setMessage(result.reason)
    }
  }

  async function approveCriteria() {
    if (!token || !reviewScheme || !blueprint || !approvalReason.trim()) return
    setBusy(true)
    const result = await examService.approveSchemeCriteria(
      reviewScheme.id,
      blueprint.id,
      approvalReason.trim(),
      { token },
    )
    setBusy(false)
    setMessage(result.status === 'ok' ? 'Criteria approved against this blueprint.' : result.reason)
    reloadSchemes()
    reloadCriteria()
    refresh()
  }

  async function revise() {
    if (!token || !reviewScheme) return
    setBusy(true)
    const result = await examService.reviseSchemeVersion(reviewScheme.id, { token })
    setBusy(false)
    setMessage(
      result.status === 'ok'
        ? `Created v${result.data.version}. Approved criteria are immutable; this copy starts unapproved.`
        : result.reason,
    )
    reloadSchemes()
  }

  async function retryExtraction() {
    if (!token || !extractionJob) return
    setBusy(true)
    const result = await examService.retryExtraction(extractionJob.id, { token })
    setBusy(false)
    if (result.status !== 'ok') {
      setMessage(result.reason)
      return
    }
    if (result.data.extraction_type === 'CRITERIA') setCriteriaJob(result.data)
    else setBlueprintJob(result.data)
    setMessage('Retry queued. Batches that already succeeded are reused, not paid for again.')
  }

  return (
    <div className="app-stack">
      <Panel title="Mark scheme" note={state.ready ? 'Approved and reusable' : 'Not ready'}>
        <p className="app-card__body">
          A mark scheme is transcribed once per version and reused by every submission of this
          paper. The approved version is pinned on each correction job, so replacing the scheme
          creates a new version instead of changing what an earlier result was marked against.
        </p>
        <dl className="app-definitions">
          <div>
            <dt>Version attached</dt>
            <dd className="mono">{state.version ? `v${state.version} · ${state.status}` : 'None'}</dd>
          </div>
          <div>
            <dt>Criteria approved</dt>
            <dd className="mono">{formatMoment(state.criteria_approved_at)}</dd>
          </div>
          <div>
            <dt>State</dt>
            <dd>
              <StatusChip tone={state.ready ? 'ok' : 'attention'}>
                {state.ready ? 'Ready' : 'Blocked'}
              </StatusChip>
            </dd>
          </div>
        </dl>
        {state.problems.length ? (
          <ul className="app-warnings__list">
            {state.problems.map((problem) => (
              <li key={problem}>{problem}</li>
            ))}
          </ul>
        ) : null}
        {message ? <p className="app-hint">{message}</p> : null}
      </Panel>

      <div className="app-split">
        <Panel title="Upload a version" note="Original file, stored by the engine">
          <form className="app-form" onSubmit={uploadScheme}>
            <div className="app-form__row">
              <label className="app-form__label" htmlFor="scheme-title">
                Title
              </label>
              <input
                id="scheme-title"
                className="app-input"
                value={schemeTitle}
                onChange={(event) => setSchemeTitle(event.target.value)}
                maxLength={300}
              />
            </div>
            <div className="app-form__row">
              <label className="app-form__label" htmlFor="scheme-file">
                PDF or image
              </label>
              <input
                id="scheme-file"
                className="app-input"
                type="file"
                accept="application/pdf,image/png,image/jpeg"
                onChange={(event) => setSchemeFile(event.target.files?.[0] ?? null)}
                disabled={!permissions.can_manage}
              />
            </div>
            <button
              type="submit"
              className="btn btn--small btn--primary"
              disabled={busy || !schemeFile || !permissions.can_manage}
            >
              {busy ? 'Uploading…' : 'Upload as a new version'}
            </button>
          </form>
        </Panel>

        <Panel title="Approval" note="A reason is required">
          <div className="app-form__row">
            <label className="app-form__label" htmlFor="approval-reason">
              Approval reason
            </label>
            <input
              id="approval-reason"
              className="app-input"
              value={approvalReason}
              onChange={(event) => setApprovalReason(event.target.value)}
              maxLength={2000}
            />
          </div>
          <div className="app-inline-actions">
            <button
              type="button"
              className="btn btn--small btn--outline"
              disabled={busy || !reviewScheme || !approvalReason.trim() || !permissions.can_manage}
              onClick={() => reviewScheme && void approveScheme(reviewScheme.id)}
            >
              Approve scheme version
            </button>
            <button
              type="button"
              className="btn btn--small btn--outline"
              disabled={busy || !review?.draft || !approvalReason.trim() || !permissions.can_manage}
              onClick={() => void approveDraft()}
            >
              Approve blueprint draft{review?.draft ? ` v${review.draft.version}` : ''}
            </button>
            <button
              type="button"
              className="btn btn--small btn--outline"
              disabled={busy || !reviewScheme || blueprint?.status !== 'APPROVED' || !approvalReason.trim() || !permissions.can_manage || Boolean(reviewScheme?.criteria_approved_at)}
              onClick={() => void approveCriteria()}
            >
              Approve criteria
            </button>
          </div>
        </Panel>
      </div>

      <Panel title="Versions" note="Every version is kept">
        <div className="table-scroll">
          <table className="data-table">
            <caption className="visually-hidden">Mark-scheme versions for this paper</caption>
            <thead>
              <tr>
                <th scope="col">Version</th>
                <th scope="col">Status</th>
                <th scope="col">Source</th>
                <th scope="col">Criteria approved</th>
                <th scope="col">Created</th>
                <th scope="col">In use</th>
              </tr>
            </thead>
            <tbody>
              {schemesState.state === 'ok' && schemesState.data.length > 0 ? (
                schemesState.data.map((version) => (
                  <tr key={version.id}>
                    <td className="mono">v{version.version}</td>
                    <td>
                      <StatusChip tone={version.status === 'APPROVED' ? 'ok' : 'attention'}>
                        {version.status}
                      </StatusChip>
                    </td>
                    <td className="mono">{version.source}</td>
                    <td className="mono">{formatMoment(version.criteria_approved_at)}</td>
                    <td className="mono">{formatMoment(version.created_at)}</td>
                    <td>
                      {version.id === assignment.scheme_version_id ? (
                        <StatusChip tone="ok">Attached</StatusChip>
                      ) : version.status === 'APPROVED' && version.criteria_approved_at ? (
                        <button
                          type="button"
                          className="btn btn--small btn--outline"
                          disabled={busy || !permissions.can_manage}
                          onClick={() => void useVersion(version)}
                        >
                          Use for marking
                        </button>
                      ) : (
                        <span className="app-hint">Approve its criteria first</span>
                      )}
                    </td>
                  </tr>
                ))
              ) : (
                <tr>
                  <td colSpan={6} className="data-table__empty">
                    No scheme version has been uploaded for this paper.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
        <div className="app-inline-actions">
          <button
            type="button"
            className="btn btn--small btn--outline"
            disabled={busy || !reviewScheme || !permissions.can_manage}
            onClick={() => void extractBlueprint()}
          >
            Extract blueprint
          </button>
          <button
            type="button"
            className="btn btn--small btn--outline"
            disabled={busy || !reviewScheme || blueprint?.status !== 'APPROVED' || !permissions.can_manage}
            onClick={() => void extractCriteria()}
          >
            Extract criteria
          </button>
          {reviewScheme?.criteria_approved_at ? (
            <button
              type="button"
              className="btn btn--small btn--outline"
              disabled={busy || !authoring || !permissions.can_manage}
              onClick={() => void revise()}
            >
              New version to edit
            </button>
          ) : null}
          <span className="mono app-hint">
            Blueprint: {blueprint ? `${blueprint.status} v${blueprint.version}` : 'none'}
          </span>
        </div>
      </Panel>

      {extractionJob ? (
        <Panel
          title="Transcription job"
          note={`${extractionJob.extraction_type} · ${extractionJob.state} · ${extractionJob.completed_batches}/${extractionJob.batch_count} batch(es)`}
        >
          <p className="app-card__body">
            This work runs on the engine. Every batch and reply is persisted, so reloading this page
            or closing the browser shows the same job. A retry re-reads only the batches that failed.
          </p>
          {extractionJob.error_message ? (
            <p className="app-form__error">{extractionJob.error_message}</p>
          ) : null}
          <div className="app-inline-actions">
            {extractionActive ? (
              <button
                type="button"
                className="btn btn--small btn--outline"
                disabled={busy}
                onClick={() => {
                  if (!token) return
                  setBusy(true)
                  void examService.cancelExtraction(extractionJob.id, { token }).then((result) => {
                    setBusy(false)
                    setMessage(result.status === 'ok' ? 'Extraction cancelled.' : result.reason)
                  })
                }}
              >
                Cancel extraction
              </button>
            ) : null}
            {extractionJob.state === 'FAILED' || extractionJob.state === 'RETRY_WAIT' ? (
              <button
                type="button"
                className="btn btn--small btn--outline"
                disabled={busy || extractionJob.retryable === false}
                onClick={() => void retryExtraction()}
              >
                Retry failed batches
              </button>
            ) : null}
          </div>
          {extractionJob.batches.length ? (
            <div className="table-scroll">
              <table className="data-table">
                <caption className="visually-hidden">Transcription batches</caption>
                <thead>
                  <tr>
                    <th scope="col">Batch</th>
                    <th scope="col">Pages</th>
                    <th scope="col">State</th>
                    <th scope="col">Attempts</th>
                    <th scope="col">Model</th>
                    <th scope="col">Error</th>
                  </tr>
                </thead>
                <tbody>
                  {extractionJob.batches.map((batch: ExtractionJobBatch) => (
                    <tr key={batch.number}>
                      <td className="mono">{batch.number}</td>
                      <td className="mono">
                        {batch.pages.length ? `${batch.pages[0]}–${batch.pages[batch.pages.length - 1]}` : '—'}
                      </td>
                      <td>
                        <StatusChip tone={batch.state === 'SUCCEEDED' ? 'ok' : 'attention'}>
                          {batch.state}
                        </StatusChip>
                      </td>
                      <td className="mono">{batch.attempts}</td>
                      <td className="mono">{batch.model ?? '—'}</td>
                      <td>{batch.error ?? '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : null}
        </Panel>
      ) : null}

      <Panel
        title="Extracted criteria"
        note={
          reviewScheme?.criteria_approved_at
            ? 'Approved and used by marking'
            : 'Not approved — marking is refused until reviewed'
        }
      >
        <div className="table-scroll">
          <table className="data-table">
            <caption className="visually-hidden">Mark points transcribed from this version</caption>
            <thead>
              <tr>
                <th scope="col">Question</th>
                <th scope="col">Code</th>
                <th scope="col">Marks</th>
                <th scope="col">Criterion</th>
                <th scope="col">Expected answer</th>
                <th scope="col">Source</th>
                <th scope="col">Review</th>
              </tr>
            </thead>
            <tbody>
              {criteriaRows.length ? (
                criteriaRows.map((criterion) => (
                  <tr key={criterion.id}>
                    <td className="mono">{criterion.question_id}</td>
                    <td className="mono">{criterion.code}</td>
                    <td className="mono">{criterion.marks}</td>
                    <td>{criterion.description}</td>
                    <td>{criterion.expected_answer ?? '—'}</td>
                    <td className="mono">
                      {criterion.source_page ? `p.${criterion.source_page}` : '—'}
                    </td>
                    <td>
                      {canAuthor ? (
                        <div className="app-inline-actions app-inline-actions--tight">
                          <button
                            type="button"
                            className="btn btn--small btn--outline"
                            disabled={busy}
                            onClick={() => startEditCriterion(criterion)}
                          >
                            Edit
                          </button>
                          <button
                            type="button"
                            className="btn btn--small btn--outline"
                            disabled={busy}
                            onClick={() => void removeCriterion(criterion.id)}
                          >
                            Remove
                          </button>
                        </div>
                      ) : (
                        '—'
                      )}
                    </td>
                  </tr>
                ))
              ) : (
                <tr>
                  <td colSpan={7} className="data-table__empty">
                    No criteria have been transcribed for this version. Approve the blueprint, then
                    extract the criteria.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
        {canAuthor ? (
          <form className="app-form" onSubmit={saveCriterion}>
            <p className="app-card__body">
              Mark points can be typed here without a provider call. A question may not exceed its
              blueprint maximum, and nothing is usable for marking until the whole set is approved.
            </p>
            <div className="app-form__row">
              <label className="app-form__label" htmlFor="criterion-question">
                Question
              </label>
              <select
                id="criterion-question"
                className="app-input"
                value={criterionQuestion || criterionLeaves[0]?.id || ''}
                onChange={(event) => setCriterionQuestion(event.target.value)}
                disabled={Boolean(editingCriterion)}
              >
                {criterionLeaves.map((leaf) => (
                  <option key={leaf.id} value={leaf.id}>
                    {leaf.id} (max {leaf.max})
                  </option>
                ))}
              </select>
            </div>
            <div className="app-form__row">
              <label className="app-form__label" htmlFor="criterion-code">
                Code
              </label>
              <input
                id="criterion-code"
                className="app-input"
                value={criterionCode}
                onChange={(event) => setCriterionCode(event.target.value)}
                maxLength={20}
                disabled={Boolean(editingCriterion)}
              />
            </div>
            <div className="app-form__row">
              <label className="app-form__label" htmlFor="criterion-marks">
                Marks
              </label>
              <input
                id="criterion-marks"
                className="app-input"
                type="number"
                min={1}
                max={100}
                value={criterionMarks}
                onChange={(event) => setCriterionMarks(event.target.value)}
              />
            </div>
            <div className="app-form__row">
              <label className="app-form__label" htmlFor="criterion-text">
                Criterion wording
              </label>
              <input
                id="criterion-text"
                className="app-input"
                value={criterionText}
                onChange={(event) => setCriterionText(event.target.value)}
                maxLength={4000}
                required
              />
            </div>
            <div className="app-form__row">
              <label className="app-form__label" htmlFor="criterion-answer">
                Expected answer (optional)
              </label>
              <input
                id="criterion-answer"
                className="app-input"
                value={criterionAnswer}
                onChange={(event) => setCriterionAnswer(event.target.value)}
                maxLength={4000}
              />
            </div>
            <div className="app-inline-actions">
              <button type="submit" className="btn btn--small btn--primary" disabled={busy}>
                {editingCriterion ? 'Save criterion' : 'Add mark point'}
              </button>
              {editingCriterion ? (
                <button
                  type="button"
                  className="btn btn--small btn--outline"
                  onClick={() => {
                    setEditingCriterion(null)
                    setCriterionText('')
                    setCriterionAnswer('')
                    setCriterionMarks('1')
                  }}
                >
                  Cancel edit
                </button>
              ) : null}
            </div>
          </form>
        ) : reviewScheme?.criteria_approved_at ? (
          <p className="app-hint">
            Approved criteria are immutable. Create a new version to edit them; earlier results keep
            the version they were marked against.
          </p>
        ) : null}
      </Panel>

      {review?.draft ? (
        <Panel
          title="Blueprint draft"
          note={
            review.approved
              ? `Draft v${review.draft.version} · v${review.approved.version} is in use`
              : `Draft v${review.draft.version} · nothing approved yet`
          }
        >
          <p className="app-card__body">
            {review.differences.identical
              ? 'The draft is identical to the approved version.'
              : 'The draft differs from the approved version; approving it replaces the structure future runs use and keeps the old version in the history.'}
          </p>
        </Panel>
      ) : null}
    </div>
  )
}

// --------------------------------------------------------------- automation

function AutomationTab({
  overview,
  token,
  refresh,
}: {
  overview: AssignmentOverview
  token: string | null
  refresh: (message?: string) => void
}) {
  const { assignment, automation, permissions, mark_scheme: scheme } = overview
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState<string | null>(null)
  const [report, setReport] = useState<string | null>(null)
  const [blocked, setBlocked] = useState<{ student_ref: string; reason: string }[]>([])

  async function save(next: {
    event_driven?: boolean
    schedule_minutes?: number
    remark_policy?: 'NEW_ONLY' | 'CHANGED' | 'ALL_ELIGIBLE'
  }) {
    if (!token) return
    setBusy(true)
    setMessage(null)
    const result = await assignmentControlService.updateAutomation(assignment.id, next, { token })
    setBusy(false)
    if (result.status !== 'ok') {
      setMessage(result.reason)
      return
    }
    setMessage('Automation settings saved.')
    refresh()
  }

  async function run() {
    if (!token) return
    setBusy(true)
    setReport(null)
    setBlocked([])
    const result = await assignmentControlService.runCheck(assignment.id, { token })
    setBusy(false)
    if (result.status !== 'ok') {
      setReport(result.reason)
      return
    }
    if (result.data.outcome === 'SKIPPED') {
      setReport(`No work was queued: ${result.data.reason ?? 'the check was skipped.'}`)
    } else {
      setReport(
        `Checked ${result.data.eligible} eligible submission(s): ${result.data.queued} queued, ${result.data.existing} already had a job.`,
      )
      setBlocked(result.data.blocked)
    }
    refresh()
  }

  return (
    <div className="app-stack">
      <Warnings items={overview.warnings} />

      <div className="app-split">
        <Panel title="Triggers" note="Server-side, not a browser timer">
          <p className="app-card__body">
            When an eligible submission arrives and a new-submission trigger is on, the engine
            queues it for correction. Reconciliation sweeps run in the worker process, so they keep
            going when every teacher has closed the browser.
          </p>
          <label className="app-check">
            <input
              type="checkbox"
              checked={automation.event_driven}
              disabled={busy || !permissions.can_manage}
              onChange={(event) => void save({ event_driven: event.target.checked })}
            />
            <span>Queue a correction when a new submission is stored</span>
          </label>
          <div className="app-form__row">
            <label className="app-form__label" htmlFor="automation-schedule">
              Reconciliation schedule
            </label>
            <select
              id="automation-schedule"
              className="app-input"
              value={automation.schedule_minutes}
              disabled={busy || !permissions.can_manage}
              onChange={(event) => void save({ schedule_minutes: Number(event.target.value) })}
            >
              {SCHEDULE_CHOICES.map((choice) => (
                <option key={choice.value} value={choice.value}>
                  {choice.label}
                </option>
              ))}
            </select>
            <p className="app-hint">
              A check queues a submission only when no run exists for the inputs it would use:
              this file, this mark scheme version and this blueprint. A run that already used
              those exact inputs is never queued twice, so a failed job is retried deliberately
              and no click can pay for the same marking twice.
            </p>
          </div>
          <div className="app-form__row">
            <label className="app-form__label" htmlFor="automation-remark">
              When work changes
            </label>
            <select
              id="automation-remark"
              className="app-input"
              value={automation.remark_policy}
              disabled={busy || !permissions.can_manage}
              onChange={(event) =>
                void save({
                  remark_policy: event.target.value as
                    | 'NEW_ONLY'
                    | 'CHANGED'
                    | 'ALL_ELIGIBLE',
                })
              }
            >
              <option value="NEW_ONLY">New submissions only</option>
              <option value="CHANGED">New submissions and revised files</option>
              <option value="ALL_ELIGIBLE">Everything not marked with the current scheme</option>
            </select>
            <p className="app-hint">
              This is the only setting that lets a check mark work that was already marked once.
              Attaching a new mark scheme never re-marks a class on its own.
            </p>
          </div>
          {message ? <p className="app-form__error">{message}</p> : null}
          <div className="app-inline-actions">
            <button
              type="button"
              className="btn btn--small btn--primary"
              disabled={busy || !permissions.can_manage}
              onClick={() => void run()}
            >
              {busy ? 'Checking…' : 'Run a check now'}
            </button>
            <button
              type="button"
              className="btn btn--small btn--outline"
              disabled={busy || !permissions.can_manage}
              onClick={() =>
                void save({
                  event_driven: false,
                  schedule_minutes: 0,
                })
              }
            >
              Pause automation
            </button>
            <button
              type="button"
              className="btn btn--small btn--outline"
              disabled={busy || !permissions.can_manage || !scheme.ready}
              onClick={() => void save({ event_driven: true })}
            >
              Resume
            </button>
          </div>
          {report ? <p className="app-hint">{report}</p> : null}
          {blocked.length ? (
            <div className="app-warnings" role="status">
              <p className="app-warnings__title">Not queued automatically</p>
              <ul className="app-warnings__list">
                {blocked.map((entry) => (
                  <li key={`${entry.student_ref}-${entry.reason}`}>
                    {entry.student_ref}: {entry.reason}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
        </Panel>

        <Panel title="Status" note="Read from the engine">
          <dl className="app-definitions">
            <div>
              <dt>Enabled</dt>
              <dd>
                <StatusChip tone={automation.enabled ? 'ok' : 'neutral'}>
                  {automation.enabled ? 'Running' : 'Paused'}
                </StatusChip>
              </dd>
            </div>
            <div>
              <dt>Ready</dt>
              <dd>
                <StatusChip tone={automation.ready ? 'ok' : 'attention'}>
                  {automation.ready ? 'Can queue work' : 'Blocked'}
                </StatusChip>
              </dd>
            </div>
            <div>
              <dt>Schedule</dt>
              <dd className="mono">
                {automation.schedule_minutes > 0
                  ? `Every ${automation.schedule_minutes} minutes`
                  : 'Disabled'}
              </dd>
            </div>
            <div>
              <dt>Last check</dt>
              <dd className="mono">
                {formatMoment(automation.last_check_at)} · {automation.last_check_outcome ?? 'never'}
              </dd>
            </div>
            <div>
              <dt>Next check</dt>
              <dd className="mono">
                {automation.next_check_at
                  ? formatMoment(automation.next_check_at)
                  : automation.due_now
                    ? 'Due now'
                    : 'Not scheduled'}
              </dd>
            </div>
            <div>
              <dt>Last result</dt>
              <dd className="mono">
                {automation.last_check_eligible === null
                  ? '—'
                  : `${automation.last_check_eligible} eligible · ${automation.last_check_queued ?? 0} queued · ${automation.last_check_existing ?? 0} existing`}
              </dd>
            </div>
            {automation.paused_at ? (
              <div>
                <dt>Paused</dt>
                <dd className="mono">{formatMoment(automation.paused_at)}</dd>
              </div>
            ) : null}
          </dl>
          {!scheme.ready ? (
            <p className="app-hint">
              Automation cannot queue work until the mark scheme is approved. Nothing is started
              that would only fail.
            </p>
          ) : null}
        </Panel>
      </div>

      <AutomationHistory assignmentId={assignment.id} token={token} nonce={automation.last_check_at ?? ''} />
    </div>
  )
}

function AutomationHistory({
  assignmentId,
  token,
  nonce,
}: {
  assignmentId: string
  token: string | null
  nonce: string
}) {
  const [page] = useResource<AssignmentActivityPage>(
    `automation-history:${assignmentId}:${nonce}`,
    token
      ? (signal) => assignmentControlService.activity(assignmentId, { limit: 50 }, { token, signal })
      : null,
  )
  const items = page.state === 'ok' ? page.data.items.filter((item) => item.action.startsWith('automation.')) : []
  return (
    <Panel title="Automation history" note="Checks, pauses and resumes">
      {page.state === 'loading' ? <p className="app-hint">Loading…</p> : null}
      {page.state !== 'ok' && page.state !== 'loading' ? (
        <p className="app-hint">{page.state === 'error' || page.state === 'unavailable' ? page.reason : ''}</p>
      ) : null}
      {page.state === 'ok' && items.length === 0 ? (
        <p className="app-hint">No automation event has been recorded yet.</p>
      ) : null}
      {items.length ? (
        <ul className="app-timeline">
          {items.map((item) => (
            <li key={item.id} className="app-timeline__row">
              <span className="app-timeline__action mono">{item.action}</span>
              <span className="app-timeline__meta mono">
                {item.actor_type.toLowerCase()} · {formatMoment(item.created_at)}
              </span>
            </li>
          ))}
        </ul>
      ) : null}
    </Panel>
  )
}

// -------------------------------------------------------------- submissions

const SUBMISSION_FILTERS = [
  { id: 'all', label: 'All' },
  { id: 'not_queued', label: 'Not queued' },
  { id: 'processing', label: 'Processing' },
  { id: 'completed', label: 'Completed' },
  { id: 'review', label: 'Review required' },
  { id: 'failed', label: 'Failed' },
  { id: 'late', label: 'Late' },
] as const

function SubmissionsTab({
  overview,
  token,
  refresh,
}: {
  overview: AssignmentOverview
  token: string | null
  refresh: (message?: string) => void
}) {
  const { assignment, metrics, permissions } = overview
  const [filter, setFilter] = useState<string>('all')
  const [offset, setOffset] = useState(0)
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState<string | null>(null)
  const [uploads, setUploads] = useState<{ file: string; ok: boolean; message: string }[]>([])

  const [page, reloadPage] = useResource<AssignmentSubmissionPage>(
    `assignment-submissions:${assignment.id}:${filter}:${offset}:${metrics.submitted}:${metrics.corrected + metrics.processing + metrics.failed + metrics.awaiting_review}`,
    token
      ? (signal) =>
          assignmentControlService.submissions(
            assignment.id,
            { state: filter, limit: 50, offset },
            { token, signal },
          )
      : null,
  )

  const rows = page.state === 'ok' ? page.data.items : []
  const selectable = rows.filter((row) => row.job_id === null || row.job_state === 'FAILED')
  const allSelected = selectable.length > 0 && selectable.every((row) => selected.has(row.submission_id))

  function toggle(submissionId: string) {
    setSelected((current) => {
      const next = new Set(current)
      if (next.has(submissionId)) next.delete(submissionId)
      else next.add(submissionId)
      return next
    })
  }

  async function bulkQueue() {
    if (!token) return
    const chosen = rows.filter((row) => selected.has(row.submission_id))
    if (!chosen.length) return
    const queued = chosen.filter((row) => row.job_id === null).length
    const retried = chosen.filter((row) => row.job_state === 'FAILED').length
    if (
      !window.confirm(
        `Queue work for ${chosen.length} student(s)?\n\n${queued} new correction(s), ${retried} retry(ies).\n\nThis spends provider requests.`,
      )
    ) {
      return
    }
    setBusy(true)
    setMessage(null)
    let ok = 0
    let refused = 0
    for (const row of chosen) {
      if (row.job_id === null) {
        const result = await queueService.create(
          { assignment_id: assignment.id, submission_id: row.submission_id },
          { token },
        )
        if (result.status === 'ok') ok += 1
        else refused += 1
      } else if (row.job_state === 'FAILED' && row.job_id) {
        const result = await queueService.retry(row.job_id, { token })
        if (result.status === 'ok') ok += 1
        else refused += 1
      }
    }
    setBusy(false)
    setSelected(new Set())
    setMessage(`${ok} queued, ${refused} refused.`)
    reloadPage()
    refresh()
  }

  async function uploadFiles(event: React.ChangeEvent<HTMLInputElement>) {
    const files = Array.from(event.target.files ?? [])
    event.target.value = ''
    if (!files.length || !token) return
    setBusy(true)
    setMessage(null)
    const outcomes: { file: string; ok: boolean; message: string }[] = []
    for (const file of files) {
      const studentRef = file.name.replace(/\.[^.]+$/, '').slice(0, 120)
      try {
        const hash = await sha256File(file)
        const registered = await submissionService.register(
          { assignment_id: assignment.id, student_ref: studentRef, content_hash: hash },
          { token },
        )
        if (registered.status !== 'ok') {
          outcomes.push({ file: file.name, ok: false, message: registered.reason })
          continue
        }
        const document = await submissionService.uploadDocument(registered.data.id, file, { token })
        if (document.status !== 'ok') {
          outcomes.push({ file: file.name, ok: false, message: document.reason })
          continue
        }
        // When automation is on, the engine's post-upload hook has already queued
        // the job. Creating another one here would duplicate the work.
        if (overview.automation.enabled) {
          outcomes.push({
            file: file.name,
            ok: true,
            message: `Stored ${document.data.page_count} page(s); automation will queue it.`,
          })
          continue
        }
        const job = await queueService.create(
          { assignment_id: assignment.id, submission_id: registered.data.id },
          { token },
        )
        outcomes.push({
          file: file.name,
          ok: job.status === 'ok',
          message:
            job.status === 'ok'
              ? `Stored ${document.data.page_count} page(s); job queued.`
              : `Stored, but no job was created: ${job.reason}`,
        })
      } catch {
        outcomes.push({ file: file.name, ok: false, message: 'The file could not be read.' })
      }
    }
    setBusy(false)
    setUploads(outcomes)
    reloadPage()
    refresh()
  }

  return (
    <div className="app-stack">
      <Panel title="Submissions" note={`${metrics.submitted} stored · ${count(metrics.missing)} missing`}>
        <div className="app-filterbar" role="group" aria-label="Filter submissions">
          {SUBMISSION_FILTERS.map((entry) => (
            <button
              key={entry.id}
              type="button"
              className={filter === entry.id ? 'app-filter is-active' : 'app-filter'}
              aria-pressed={filter === entry.id}
              onClick={() => {
                setFilter(entry.id)
                setOffset(0)
                setSelected(new Set())
              }}
            >
              {entry.label}
            </button>
          ))}
        </div>
        {metrics.missing !== null && metrics.missing > 0 ? (
          <p className="app-hint">
            {metrics.missing} student(s) on the roster have no submission. They have no row here
            because a table of stored submissions cannot invent one.
          </p>
        ) : null}

        <div className="table-scroll">
          <table className="data-table">
            <caption className="visually-hidden">Submissions for this assignment</caption>
            <thead>
              <tr>
                <th scope="col" className="data-table__check">
                  <input
                    type="checkbox"
                    aria-label="Select every queueable submission on this page"
                    checked={allSelected}
                    disabled={!selectable.length}
                    onChange={() =>
                      setSelected(
                        allSelected
                          ? new Set()
                          : new Set(selectable.map((row) => row.submission_id)),
                      )
                    }
                  />
                </th>
                <th scope="col">Student</th>
                <th scope="col">Submitted</th>
                <th scope="col">Late</th>
                <th scope="col">Correction</th>
                <th scope="col">Marks</th>
                <th scope="col">Review</th>
                <th scope="col">Last attempt</th>
                <th scope="col">Actions</th>
              </tr>
            </thead>
            <tbody>
              {rows.length ? (
                rows.map((row) => (
                  <SubmissionTableRow
                    key={row.submission_id}
                    assignmentId={assignment.id}
                    row={row}
                    selected={selected.has(row.submission_id)}
                    onToggle={() => toggle(row.submission_id)}
                    onChanged={() => {
                      reloadPage()
                      refresh()
                    }}
                    token={token}
                  />
                ))
              ) : (
                <tr>
                  <td colSpan={9} className="data-table__empty">
                    {page.state === 'loading'
                      ? 'Loading submissions…'
                      : 'No submission matches this filter.'}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>

        <div className="app-inline-actions">
          <button
            type="button"
            className="btn btn--small btn--primary"
            disabled={busy || selected.size === 0 || !permissions.can_manage}
            onClick={() => void bulkQueue()}
          >
            Queue selected ({selected.size})
          </button>
          <button
            type="button"
            className="btn btn--small btn--outline"
            disabled={offset === 0}
            onClick={() => setOffset((value) => Math.max(0, value - 50))}
          >
            Previous
          </button>
          <button
            type="button"
            className="btn btn--small btn--outline"
            disabled={page.state !== 'ok' || !page.data.has_more}
            onClick={() => setOffset((value) => value + 50)}
          >
            Next
          </button>
        </div>
        {message ? <p className="app-hint">{message}</p> : null}
      </Panel>

      <Panel title="Upload submissions" note="One file per student">
        <p className="app-card__body">
          Each file is hashed, registered against this assignment, rendered to pages and queued for
          marking. The student reference is the file name without its extension.
        </p>
        <input
          className="app-input"
          type="file"
          accept="application/pdf,image/png,image/jpeg"
          multiple
          disabled={busy}
          onChange={(event) => void uploadFiles(event)}
          aria-label="Upload student submissions"
        />
        {uploads.length ? (
          <ul className="app-upload-list">
            {uploads.map((outcome) => (
              <li key={outcome.file} className="app-upload-list__row">
                <span className="mono">{outcome.file}</span>
                <StatusChip tone={outcome.ok ? 'ok' : 'attention'}>
                  {outcome.ok ? 'Stored' : 'Rejected'}
                </StatusChip>
                <span className="app-upload-list__detail">{outcome.message}</span>
              </li>
            ))}
          </ul>
        ) : null}
      </Panel>
    </div>
  )
}

function SubmissionTableRow({
  assignmentId,
  row,
  selected,
  onToggle,
  onChanged,
  token,
}: {
  assignmentId: string
  row: AssignmentSubmissionRow
  selected: boolean
  onToggle: () => void
  onChanged: () => void
  token: string | null
}) {
  const [busy, setBusy] = useState(false)

  async function retry() {
    if (!token || !row.job_id) return
    setBusy(true)
    await queueService.retry(row.job_id, { token })
    setBusy(false)
    onChanged()
  }

  async function queue() {
    if (!token) return
    setBusy(true)
    await queueService.create(
      { assignment_id: assignmentId, submission_id: row.submission_id },
      { token },
    )
    setBusy(false)
    onChanged()
  }

  return (
    <tr>
      <td className="data-table__check">
        <input
          type="checkbox"
          aria-label={`Select ${row.student_ref}`}
          checked={selected}
          disabled={row.job_id !== null && row.job_state !== 'FAILED'}
          onChange={onToggle}
        />
      </td>
      <td>{row.student_ref}</td>
      <td className="mono">{formatDay(row.submitted_at)}</td>
      <td>{row.late === null ? '—' : row.late ? 'Late' : 'On time'}</td>
      <td>
        <StatusChip tone={jobTone(row.job_state)}>{jobLabel(row.job_state)}</StatusChip>
        {row.failure ? <span className="app-hint app-hint--block">{row.failure}</span> : null}
      </td>
      <td className="mono">
        {row.total_awarded === null || row.total_max === null
          ? '—'
          : `${row.total_awarded}/${row.total_max}`}
      </td>
      <td className="mono">{row.awaiting_review || '—'}</td>
      <td className="mono">{formatMoment(row.last_attempt_at)}</td>
      <td>
        <div className="app-inline-actions app-inline-actions--tight">
          <Link
            className="btn btn--small btn--outline"
            to="/submissions/$submissionId"
            params={{ submissionId: row.submission_id }}
          >
            Inspect
          </Link>
          {row.job_id === null ? (
            <button type="button" className="btn btn--small btn--outline" disabled={busy} onClick={() => void queue()}>
              Queue
            </button>
          ) : null}
          {row.job_state === 'FAILED' ? (
            <button type="button" className="btn btn--small btn--outline" disabled={busy} onClick={() => void retry()}>
              Retry
            </button>
          ) : null}
        </div>
      </td>
    </tr>
  )
}

// ------------------------------------------------------------------ results

function ResultsTab({
  overview,
  token,
  refresh,
}: {
  overview: AssignmentOverview
  token: string | null
  refresh: (message?: string) => void
}) {
  const { assignment, permissions, metrics } = overview
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState<string | null>(null)
  const [offset, setOffset] = useState(0)
  const [resultsState, reloadResults] = useResource<AssignmentResults>(
    `assignment-results:${assignment.id}:${offset}:${metrics.corrected}:${metrics.awaiting_review}`,
    token
      ? (signal) => assignmentControlService.results(assignment.id, { limit: 50, offset }, { token, signal })
      : null,
  )
  const [reviewState] = useResource<AssignmentReviewPage>(
    `assignment-review:${assignment.id}:${metrics.awaiting_review}`,
    token
      ? (signal) => assignmentControlService.review(assignment.id, { token, signal })
      : null,
  )
  const results = resultsState.state === 'ok' ? resultsState.data : null

  async function release(released: boolean) {
    if (!token) return
    if (
      !window.confirm(
        released
          ? 'Release these grades? Corrected results become the assignment’s published outcome.'
          : 'Withhold these grades? The corrected results stay stored, but they are no longer released.',
      )
    ) {
      return
    }
    setBusy(true)
    setMessage(null)
    const result = await assignmentControlService.releaseResults(
      assignment.id,
      { released },
      { token },
    )
    setBusy(false)
    if (result.status !== 'ok') {
      setMessage(result.reason)
      return
    }
    setMessage(released ? 'Grades released.' : 'Grades withheld.')
    reloadResults()
    refresh()
  }

  return (
    <div className="app-stack">
      <Panel title="Grade release" note={assignment.results_released_at ? 'Released' : 'Private'}>
        <p className="app-card__body">
          Correction and publication are separate. A fully corrected assignment keeps its grades
          private until a teacher releases them, and withholding them again changes only that
          visibility — no stored result is rewritten.
        </p>
        <dl className="app-definitions">
          <div>
            <dt>Released</dt>
            <dd className="mono">{formatMoment(assignment.results_released_at)}</dd>
          </div>
          <div>
            <dt>Corrected</dt>
            <dd className="mono">{metrics.corrected}</dd>
          </div>
          <div>
            <dt>Awaiting review</dt>
            <dd className="mono">{metrics.awaiting_review}</dd>
          </div>
          <div>
            <dt>Failed</dt>
            <dd className="mono">{metrics.failed}</dd>
          </div>
        </dl>
        {message ? <p className="app-hint">{message}</p> : null}
        <div className="app-inline-actions">
          <button
            type="button"
            className="btn btn--small btn--primary"
            disabled={busy || !permissions.can_release_grades || Boolean(assignment.results_released_at) || metrics.corrected + metrics.awaiting_review === 0}
            onClick={() => void release(true)}
          >
            Release grades
          </button>
          <button
            type="button"
            className="btn btn--small btn--outline"
            disabled={busy || !permissions.can_release_grades || !assignment.results_released_at}
            onClick={() => void release(false)}
          >
            Withhold grades
          </button>
        </div>
      </Panel>

      <DataState state={resultsState} capability="GET /api/v1/assignments/{id}/results">
        <Panel title="Results" note={results ? `${results.items.length} shown` : ''}>
          <div className="table-scroll">
            <table className="data-table">
              <caption className="visually-hidden">Marking outcomes</caption>
              <thead>
                <tr>
                  <th scope="col">Student</th>
                  <th scope="col">Awarded</th>
                  <th scope="col">Decided</th>
                  <th scope="col">Possible</th>
                  <th scope="col">Percentage</th>
                  <th scope="col">State</th>
                  <th scope="col">Awaiting review</th>
                  <th scope="col">Reviewed</th>
                  <th scope="col">Open</th>
                </tr>
              </thead>
              <tbody>
                {results && results.items.length ? (
                  results.items.map((row) => (
                    <tr key={row.submission_id}>
                      <td>{row.student_ref}</td>
                      <td className="mono">
                        {row.total_awarded === null ? '—' : `${row.total_awarded}/${row.decided_max}`}
                      </td>
                      <td className="mono">
                        {row.decided} of {row.questions}
                      </td>
                      <td className="mono">{row.total_max}</td>
                      <td className="mono">{row.percentage === null ? '—' : `${row.percentage}%`}</td>
                      <td>
                        <StatusChip tone={resultStateTone(row.state)}>
                          {resultStateLabel(row.state)}
                        </StatusChip>
                        {row.undecided ? (
                          <span className="app-hint app-hint--block">
                            {row.undecided} question(s) without a decision
                          </span>
                        ) : null}
                      </td>
                      <td className="mono">{row.awaiting_review || '—'}</td>
                      <td className="mono">{row.reviewed || '—'}</td>
                      <td>
                        <Link
                          className="btn btn--small btn--outline"
                          to="/submissions/$submissionId"
                          params={{ submissionId: row.submission_id }}
                        >
                          Inspect
                        </Link>
                      </td>
                    </tr>
                  ))
                ) : (
                  <tr>
                    <td colSpan={9} className="data-table__empty">
                      No stored result yet. A submission appears here once its correction has
                      produced question results.
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
          <div className="app-inline-actions">
            <button
              type="button"
              className="btn btn--small btn--outline"
              disabled={offset === 0}
              onClick={() => setOffset((value) => Math.max(0, value - 50))}
            >
              Previous
            </button>
            <button
              type="button"
              className="btn btn--small btn--outline"
              disabled={!results?.has_more}
              onClick={() => setOffset((value) => value + 50)}
            >
              Next
            </button>
          </div>
        </Panel>
      </DataState>

      <DataState state={reviewState} capability="GET /api/v1/assignments/{id}/review">
        <Panel
          title="Human review"
          note={`${reviewState.state === 'ok' ? reviewState.data.total : 0} decision(s) need a person`}
        >
          <p className="app-card__body">
            These are the engine’s own review-required decisions, and only those: every other
            question on the same paper keeps its accepted mark. Opening one takes you to the
            existing review workspace, where the evidence, the scheme criteria and the recorded
            confidence are shown and a decision is persisted. The mark shown here is the engine’s
            provisional award and is not part of the paper’s accepted total until this decision is
            resolved. This screen does not apply a second confidence threshold.
          </p>
          <div className="table-scroll">
            <table className="data-table">
              <caption className="visually-hidden">Decisions awaiting review</caption>
              <thead>
                <tr>
                  <th scope="col">Student</th>
                  <th scope="col">Question</th>
                  <th scope="col">Provisional</th>
                  <th scope="col">Confidence</th>
                  <th scope="col">Why it is withheld</th>
                  <th scope="col">Answer</th>
                  <th scope="col">Review</th>
                </tr>
              </thead>
              <tbody>
                {reviewState.state === 'ok' && reviewState.data.items.length ? (
                  reviewState.data.items.map((item) => (
                    <tr key={`${item.job_id}-${item.question_id}`}>
                      <td>{item.student_ref}</td>
                      <td className="mono">{item.question_id}</td>
                      <td className="mono">
                        {item.provisional_awarded_marks ?? item.awarded_marks}/{item.max_marks}
                        {' — not accepted'}
                      </td>
                      <td className="mono">
                        {item.confidence === null ? '—' : item.confidence.toFixed(2)}
                      </td>
                      <td>
                        <span className="chip app-chip" data-tone="neutral">
                          {(item.classification ?? 'HUMAN_REVIEW').replace(/_/g, ' ')}
                        </span>
                        {item.reasons.length ? (
                          <ul>
                            {item.reasons.map((reason) => (
                              <li key={reason}>{reason}</li>
                            ))}
                          </ul>
                        ) : (
                          <span className="app-hint">Reason not recorded</span>
                        )}
                      </td>
                      <td>{item.student_answer ?? item.working_summary ?? '—'}</td>
                      <td>
                        <Link
                          className="btn btn--small btn--outline"
                          to="/submissions/$submissionId"
                          params={{ submissionId: item.submission_id }}
                        >
                          Review
                        </Link>
                      </td>
                    </tr>
                  ))
                ) : (
                  <tr>
                    <td colSpan={7} className="data-table__empty">
                      No decision is waiting for a person.
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </Panel>
      </DataState>
    </div>
  )
}

// ----------------------------------------------------------------- activity

function ActivityTab({
  assignmentId,
  token,
}: {
  assignmentId: string
  token: string | null
}) {
  const [offset, setOffset] = useState(0)
  const [state] = useResource<AssignmentActivityPage>(
    `assignment-activity:${assignmentId}:${offset}`,
    token
      ? (signal) => assignmentControlService.activity(assignmentId, { limit: 50, offset }, { token, signal })
      : null,
  )
  const page = state.state === 'ok' ? state.data : null

  return (
    <DataState state={state} capability="GET /api/v1/assignments/{id}/activity">
      <Panel title="Activity" note="Append-only">
        <p className="app-card__body">
          Assignment edits, lifecycle changes, mark-scheme versions, automation checks, submissions
          and correction outcomes are recorded here. The ledger is written by the engine and is not
          editable from this screen.
        </p>
        {page && page.items.length ? (
          <ul className="app-timeline">
            {page.items.map((item) => (
              <li key={item.id} className="app-timeline__row">
                <span className="app-timeline__action mono">{item.action}</span>
                <span className="app-timeline__subject">
                  {item.entity_type.replaceAll('_', ' ')}
                </span>
                <span className="app-timeline__meta mono">
                  {item.actor_type.toLowerCase()}
                  {item.actor_label ? ` · ${item.actor_label}` : ''} · {formatMoment(item.created_at)}
                </span>
              </li>
            ))}
          </ul>
        ) : (
          <p className="app-hint">No event has been recorded for this assignment yet.</p>
        )}
        <div className="app-inline-actions">
          <button
            type="button"
            className="btn btn--small btn--outline"
            disabled={offset === 0}
            onClick={() => setOffset((value) => Math.max(0, value - 50))}
          >
            Newer
          </button>
          <button
            type="button"
            className="btn btn--small btn--outline"
            disabled={!page?.has_more}
            onClick={() => setOffset((value) => value + 50)}
          >
            Older
          </button>
        </div>
      </Panel>
    </DataState>
  )
}
