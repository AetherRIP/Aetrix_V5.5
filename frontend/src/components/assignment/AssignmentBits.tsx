import { Link } from '@tanstack/react-router'
import { StatusChip } from '../app/StatePanel'
import type { AssignmentStatus, JobState } from '../../lib/api/types'

/**
 * Shared vocabulary for the assignment screens.
 *
 * One status chip is used by the class page, the All Assignments table and the
 * control centre, so the same state never reads two ways on two pages.
 */

export function statusTone(status: AssignmentStatus): 'ok' | 'attention' | 'neutral' {
  if (status === 'PUBLISHED') return 'ok'
  if (status === 'DRAFT' || status === 'ARCHIVED') return 'attention'
  return 'neutral'
}

export function statusLabel(status: AssignmentStatus): string {
  switch (status) {
    case 'DRAFT':
      return 'Draft'
    case 'PUBLISHED':
      return 'Published'
    case 'CLOSED':
      return 'Closed'
    case 'ARCHIVED':
      return 'Archived'
  }
}

export function AssignmentStatusChip({ status }: { status: AssignmentStatus }) {
  return <StatusChip tone={statusTone(status)}>{statusLabel(status)}</StatusChip>
}

export function jobTone(state: JobState | string | null): 'ok' | 'attention' | 'neutral' {
  if (!state) return 'neutral'
  if (state === 'COMPLETED') return 'ok'
  if (state === 'FAILED' || state === 'REVIEW_REQUIRED' || state === 'RETRY_SUSPENDED') {
    return 'attention'
  }
  return 'neutral'
}

export function jobLabel(state: JobState | string | null): string {
  if (!state) return 'Not queued'
  return state.replaceAll('_', ' ').toLowerCase()
}

/**
 * A stored run's outcome, in the engine's own terms.  `AWAITING_REVIEW` is not
 * a zero: it says no question has a decision yet, so no mark is claimed.
 */
export function resultStateLabel(state: string): string {
  switch (state) {
    case 'FULLY_MARKED':
      return 'Marked'
    case 'PARTIALLY_MARKED':
      return 'Partly marked'
    case 'AWAITING_REVIEW':
      return 'Awaiting review'
    case 'FAILED':
      return 'Failed'
    default:
      return 'Not yet scored'
  }
}

export function resultStateTone(state: string): 'ok' | 'attention' | 'neutral' {
  if (state === 'FULLY_MARKED') return 'ok'
  if (state === 'PARTIALLY_MARKED' || state === 'AWAITING_REVIEW' || state === 'FAILED') {
    return 'attention'
  }
  return 'neutral'
}

export function formatMoment(value: string | null | undefined): string {
  if (!value) return '—'
  const parsed = new Date(value)
  return Number.isNaN(parsed.getTime()) ? '—' : parsed.toLocaleString('en-GB')
}

export function formatDay(value: string | null | undefined): string {
  if (!value) return '—'
  const parsed = new Date(value)
  return Number.isNaN(parsed.getTime()) ? '—' : parsed.toLocaleDateString('en-GB')
}

/**
 * A count the engine cannot answer is an em dash, never a zero.  The type is
 * `number | null` on purpose: the overview sends null when there is no roster.
 */
export function count(value: number | null | undefined): string {
  return value === null || value === undefined ? '—' : String(value)
}

export function MetricGrid({
  items,
}: {
  items: readonly { label: string; value: string; note?: string }[]
}) {
  return (
    <dl className="app-metrics">
      {items.map((item) => (
        <div key={item.label} className="app-metric">
          <dt className="app-metric__label">{item.label}</dt>
          <dd className="app-metric__value mono">{item.value}</dd>
          {item.note ? <dd className="app-metric__note">{item.note}</dd> : null}
        </div>
      ))}
    </dl>
  )
}

export function Warnings({ items }: { items: readonly string[] }) {
  if (!items.length) return null
  return (
    <div className="app-warnings" role="status">
      <p className="app-warnings__title">Needs attention</p>
      <ul className="app-warnings__list">
        {items.map((item) => (
          <li key={item}>{item}</li>
        ))}
      </ul>
    </div>
  )
}

/**
 * Classes → Class → Assignment.
 *
 * The last crumb is the current page, so it is text, not a link; every earlier
 * crumb returns without losing the route.
 */
export type Crumb = {
  label: string
  to?: '/' | '/classes' | '/assignments' | '/classes/$courseId'
  params?: Record<string, string>
}

export function Breadcrumbs({ items }: { items: readonly Crumb[] }) {
  return (
    <nav className="app-breadcrumb" aria-label="Breadcrumb">
      <ol>
        {items.map((item, index) => (
          <li key={`${item.label}-${index}`}>
            {item.to ? (
              <Link to={item.to as never} params={item.params as never}>
                {item.label}
              </Link>
            ) : (
              <span aria-current="page">{item.label}</span>
            )}
          </li>
        ))}
      </ol>
    </nav>
  )
}

export function ProgressBar({
  value,
  max,
  label,
}: {
  value: number
  max: number
  label: string
}) {
  const percent = max > 0 ? Math.min(100, Math.round((value / max) * 100)) : 0
  return (
    <div className="app-progress" role="img" aria-label={`${label}: ${value} of ${max}`}>
      <span className="app-progress__track">
        <span className="app-progress__fill" style={{ width: `${percent}%` }} />
      </span>
      <span className="app-progress__value mono">
        {value}/{max}
      </span>
    </div>
  )
}
