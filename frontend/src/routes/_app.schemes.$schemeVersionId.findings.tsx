import { useEffect, useState } from 'react'
import { createFileRoute } from '@tanstack/react-router'
import { DataState } from '../components/app/DataState'
import { StatePanel, StatusChip } from '../components/app/StatePanel'
import { useEngineSession } from '../lib/api/session'
import { useResource } from '../lib/api/useResource'
import {
  findingsService,
  type ReconciliationFinding,
  type ReconciliationFindingDetail,
  type ResolutionDisposition,
} from '../lib/api/findings'

export const Route = createFileRoute('/_app/schemes/$schemeVersionId/findings')({
  component: FindingsReview,
})

type Notice = { tone: 'ok' | 'error'; text: string }

const DISPOSITIONS: { id: ResolutionDisposition; label: string; note: string }[] = [
  {
    id: 'CONFIRMED_DEFECT',
    label: 'Confirmed defect',
    note: 'The finding is real. It keeps blocking this question until a corrected scheme version exists.',
  },
  {
    id: 'FALSE_POSITIVE',
    label: 'False positive',
    note: 'The comparison was wrong. The dismissal suppresses this finding for these exact inputs only.',
  },
  {
    id: 'ACCEPTED_EXCEPTION',
    label: 'Accepted exception',
    note: 'A workspace owner accepts the risk. Later marking for these inputs will not be held.',
  },
  {
    id: 'FIXED_DEFECT',
    label: 'Fixed defect',
    note: 'A corrected scheme version exists. Record which version fixed it.',
  },
]

const SEVERITY_TONE: Record<string, 'ok' | 'attention' | 'neutral'> = {
  BLOCKING: 'attention',
  WARNING: 'attention',
  INFO: 'neutral',
}

function questionLabel(finding: ReconciliationFinding): string {
  if (finding.question_id) return `Q${finding.question_id}`
  return finding.scope === 'PAPER' ? 'Whole paper' : finding.scope
}

function dispositionLabel(finding: ReconciliationFinding): string {
  if (!finding.disposition) return finding.resolution_status
  const match = DISPOSITIONS.find((entry) => entry.id === finding.disposition)
  return match ? match.label : finding.disposition
}

function detailValue(value: unknown): string {
  if (value === null || value === undefined) return '—'
  if (typeof value === 'string') return value
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  if (Array.isArray(value)) return value.map((item) => detailValue(item)).join(', ')
  try {
    return JSON.stringify(value)
  } catch {
    return String(value)
  }
}

function sourceQuotes(detail: Record<string, unknown>): string[] {
  const value = detail['source_quotes']
  if (!Array.isArray(value)) return []
  return value.filter((item): item is string => typeof item === 'string')
}

function FindingsReview() {
  const { schemeVersionId } = Route.useParams()
  const session = useEngineSession()
  const [status, setStatus] = useState('')
  const [severity, setSeverity] = useState('')
  const [blockingOnly, setBlockingOnly] = useState(false)
  const [selected, setSelected] = useState<string | null>(null)
  const [disposition, setDisposition] = useState<ResolutionDisposition | ''>('')
  const [note, setNote] = useState('')
  const [corrected, setCorrected] = useState('')
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState<Notice | null>(null)

  const canReview = session.capabilities.includes('review') || session.capabilities.includes('approve')
  const token = session.token

  const query = {
    status: status || undefined,
    severity: severity || undefined,
    blocking: blockingOnly ? true : undefined,
    limit: 100,
  }
  const queryKey = `${status}|${severity}|${blockingOnly}`

  const [listState, reloadList] = useResource<ReconciliationFinding[]>(
    `${schemeVersionId}|${queryKey}|${session.tenantId ?? 'none'}`,
    token
      ? (signal) =>
          findingsService.list(schemeVersionId, query, { token, signal })
      : null,
    { pending: session.status === 'loading' },
  )

  useEffect(() => {
    if (listState.state !== 'ok') return
    if (selected && listState.data.some((item) => item.id === selected)) return
    setSelected(listState.data[0]?.id ?? null)
  }, [listState, selected])

  const [detailState, reloadDetail] = useResource<ReconciliationFindingDetail>(
    `${selected ?? 'none'}|${session.tenantId ?? 'none'}`,
    selected && token
      ? (signal) => findingsService.detail(selected, { token, signal })
      : null,
    { pending: session.status === 'loading' },
  )

  const finding = detailState.state === 'ok' ? detailState.data : null
  const findings = listState.state === 'ok' ? listState.data : []
  const blockingCount = findings.filter((item) => item.blocking).length
  const unresolved = findings.filter((item) => !item.disposition).length

  useEffect(() => {
    // A new finding must be decided on its own evidence, never with the note
    // typed for the previous one.
    setDisposition('')
    setNote('')
    setCorrected('')
    setNotice(null)
  }, [selected])

  function selectFinding(id: string) {
    setSelected(id)
  }

  async function resolve() {
    if (!token || !finding || !canReview || busy) return
    if (!disposition || note.trim().length < 3) return
    setBusy(true)
    setNotice(null)
    const result = await findingsService.resolve(
      finding.id,
      {
        disposition,
        note: note.trim(),
        expected_resolution_status: finding.resolution_status,
        corrected_scheme_version_id:
          disposition === 'FIXED_DEFECT' ? corrected.trim() || null : null,
      },
      { token },
    )
    setBusy(false)
    if (result.status === 'ok') {
      setNotice({
        tone: 'ok',
        text: "The engine recorded the decision. Future jobs see it; this paper's marks did not change.",
      })
      setDisposition('')
      setNote('')
      setCorrected('')
      reloadDetail()
      reloadList()
      return
    }
    if (result.status === 'unavailable') {
      setNotice({ tone: 'error', text: result.reason })
      return
    }
    setNotice({
      tone: 'error',
      text:
        result.code === 409
          ? 'This finding changed while you were deciding. The current record was reloaded; review it and decide again.'
          : result.reason,
    })
    if (result.code === 409) {
      reloadDetail()
      reloadList()
    }
  }

  const fixedNeedsVersion = disposition === 'FIXED_DEFECT' && !corrected.trim()
  const disabled =
    !canReview ||
    busy ||
    !disposition ||
    note.trim().length < 3 ||
    fixedNeedsVersion

  return (
    <div className="app-stack">
      <section className="app-card">
        <div className="app-card__body">
          <p className="app-hint mono">Scheme version {schemeVersionId}</p>
          <p className="panel-copy">
            Every finding below compares the stored scheme version with the engine&apos;s own
            examination of the question paper. A decision applies to future correction jobs for
            these exact inputs. It never rewrites marks that were already decided.
          </p>
          <div className="app-inline-actions">
            <StatusChip tone={blockingCount ? 'attention' : 'neutral'}>
              {blockingCount} blocking
            </StatusChip>
            <StatusChip tone={unresolved ? 'attention' : 'ok'}>
              {unresolved} undecided
            </StatusChip>
          </div>
        </div>
      </section>

      <div className="app-toolbar">
        <label className="app-hint mono">
          Status
          <select
            className="app-input"
            value={status}
            onChange={(event) => setStatus(event.target.value)}
          >
            <option value="">Any</option>
            <option value="OPEN">Open</option>
            <option value="RESOLVED">Resolved</option>
            <option value="ACCEPTED_RISK">Accepted risk</option>
            <option value="SUPERSEDED">Superseded</option>
          </select>
        </label>
        <label className="app-hint mono">
          Severity
          <select
            className="app-input"
            value={severity}
            onChange={(event) => setSeverity(event.target.value)}
          >
            <option value="">Any</option>
            <option value="BLOCKING">Blocking</option>
            <option value="WARNING">Warning</option>
            <option value="INFO">Info</option>
          </select>
        </label>
        <label className="app-hint mono">
          <input
            type="checkbox"
            checked={blockingOnly}
            onChange={(event) => setBlockingOnly(event.target.checked)}
          />{' '}
          Blocking only
        </label>
      </div>

      <div className="app-split">
        <section className="app-card" aria-label="Findings">
          <DataState
            state={listState}
            capability="GET /scheme-versions/{id}/reconciliation-findings"
            empty={
              <StatePanel tone="empty" title="No findings match these filters">
                <p>
                  A scheme with no reconciliation finding has not necessarily been checked: the
                  engine only raises a finding when it compared something.
                </p>
              </StatePanel>
            }
          >
            {findings.length === 0 ? null : (
            <ul className="app-list">
              {findings.map((item) => (
                <li key={item.id}>
                  <button
                    type="button"
                    className={`app-card${item.id === selected ? ' is-active' : ''}`}
                    aria-pressed={item.id === selected}
                    onClick={() => selectFinding(item.id)}
                  >
                    <span className="app-card__body">
                      <strong>
                        {questionLabel(item)} · {item.code}
                      </strong>
                      <span className="app-hint">{item.message}</span>
                      <span className="app-inline-actions">
                        <StatusChip tone={SEVERITY_TONE[item.severity] ?? 'neutral'}>
                          {item.severity}
                        </StatusChip>
                        <StatusChip tone={item.disposition ? 'ok' : 'neutral'}>
                          {dispositionLabel(item)}
                        </StatusChip>
                        {item.blocking ? <StatusChip tone="attention">Holds marking</StatusChip> : null}
                      </span>
                    </span>
                  </button>
                </li>
              ))}
            </ul>
            )}
          </DataState>
        </section>

        <section className="app-card" aria-label="Finding detail">
          {!selected ? (
            <StatePanel tone="empty" title="Choose a finding">
              <p>Select a finding to read the compared sources and decide what it means.</p>
            </StatePanel>
          ) : (
            <DataState
              state={detailState}
              capability="GET /reconciliation-findings/{id}"
            >
              {finding ? (
                <div className="app-card__body">
                  <h2 className="panel-copy">
                    {questionLabel(finding)} · {finding.code}
                  </h2>
                  <p>{finding.message}</p>
                  {finding.action ? <p className="app-hint">{finding.action}</p> : null}

                  <dl className="app-definitions">
                    <dt>Scope</dt>
                    <dd>{finding.scope}</dd>
                    <dt>Severity</dt>
                    <dd>{finding.severity}</dd>
                    <dt>Blocks marking</dt>
                    <dd>{finding.blocking ? 'Yes' : 'No'}</dd>
                    <dt>Occurrences</dt>
                    <dd>{finding.observed_count}</dd>
                    <dt>Pages</dt>
                    <dd>{finding.pages.length ? finding.pages.join(', ') : 'Document level'}</dd>
                    <dt>Current decision</dt>
                    <dd>{dispositionLabel(finding)}</dd>
                    {finding.resolution_note ? (
                      <>
                        <dt>Reason</dt>
                        <dd>{finding.resolution_note}</dd>
                      </>
                    ) : null}
                    {finding.suppression_key ? (
                      <>
                        <dt>Suppression applies to</dt>
                        <dd className="mono">{finding.suppression_key}</dd>
                      </>
                    ) : null}
                    {finding.corrected_scheme_version_id ? (
                      <>
                        <dt>Corrected scheme version</dt>
                        <dd className="mono">{finding.corrected_scheme_version_id}</dd>
                      </>
                    ) : null}
                  </dl>

                  <h3 className="app-hint mono">Compared evidence</h3>
                  {sourceQuotes(finding.detail).length ? (
                    <ul className="app-reasons">
                      {sourceQuotes(finding.detail).map((quote) => (
                        <li key={quote}>
                          <blockquote>{quote}</blockquote>
                        </li>
                      ))}
                    </ul>
                  ) : null}
                  <dl className="app-definitions">
                    {Object.entries(finding.detail)
                      .filter(([key]) => key !== 'source_quotes' && key !== 'outcome')
                      .map(([key, value]) => (
                        <div key={key} className="app-definitions__row">
                          <dt>{key.replaceAll('_', ' ')}</dt>
                          <dd>{detailValue(value)}</dd>
                        </div>
                      ))}
                  </dl>

                  <h3 className="app-hint mono">Decision history</h3>
                  {finding.history.length ? (
                    <ul className="app-reasons">
                      {finding.history.map((entry, index) => (
                        <li key={`${entry.action}-${entry.created_at}-${index}`}>
                          <strong>{entry.action}</strong>
                          <span className="app-hint">
                            {entry.actor_type}
                            {entry.actor_id ? ` · ${entry.actor_id}` : ''} ·{' '}
                            {new Date(entry.created_at).toLocaleString()}
                          </span>
                          {typeof entry.detail['note'] === 'string' ? (
                            <p>{entry.detail['note']}</p>
                          ) : null}
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="app-hint">No decision has been recorded for this finding yet.</p>
                  )}

                  <h3 className="app-hint mono">Record a decision</h3>
                  {canReview ? (
                    <div className="app-form">
                      <label className="app-hint mono">
                        Disposition
                        <select
                          className="app-input"
                          value={disposition}
                          onChange={(event) =>
                            setDisposition(event.target.value as ResolutionDisposition | '')
                          }
                        >
                          <option value="">Choose a disposition</option>
                          {DISPOSITIONS.map((entry) => (
                            <option key={entry.id} value={entry.id}>
                              {entry.label}
                            </option>
                          ))}
                        </select>
                      </label>
                      {disposition ? (
                        <p className="app-hint">
                          {DISPOSITIONS.find((entry) => entry.id === disposition)?.note}
                        </p>
                      ) : null}
                      {disposition === 'FIXED_DEFECT' ? (
                        <label className="app-hint mono">
                          Corrected scheme version id
                          <input
                            className="app-input"
                            value={corrected}
                            onChange={(event) => setCorrected(event.target.value)}
                            placeholder="00000000-0000-0000-0000-000000000000"
                          />
                        </label>
                      ) : null}
                      <label className="app-hint mono">
                        Reason (required)
                        <textarea
                          className="app-input"
                          rows={3}
                          value={note}
                          onChange={(event) => setNote(event.target.value)}
                        />
                      </label>
                      <div className="app-inline-actions">
                        <button
                          type="button"
                          className="app-tab is-active"
                          disabled={disabled}
                          onClick={() => void resolve()}
                        >
                          {busy ? 'Recording…' : 'Record decision'}
                        </button>
                      </div>
                      {notice ? (
                        <p
                          className="app-message mono"
                          role="status"
                          data-tone={notice.tone}
                        >
                          {notice.text}
                        </p>
                      ) : null}
                    </div>
                  ) : (
                    <p className="app-hint">
                      Your role can read this finding but cannot decide it. A teacher or workspace
                      owner records the disposition; the engine enforces the same rule.
                    </p>
                  )}
                </div>
              ) : null}
            </DataState>
          )}
        </section>
      </div>
    </div>
  )
}
