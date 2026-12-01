import { apiGet, apiPost, type ApiResult, type RequestOptions } from './client'

/**
 * The reviewer's view of reconciliation findings.
 *
 * Every field here mirrors the engine's response model. Nothing is inferred:
 * a finding that the engine did not decide has `disposition: null`, and a
 * suppression that does not apply to the current inputs has no key.
 */

export type ResolutionDisposition =
  | 'CONFIRMED_DEFECT'
  | 'FALSE_POSITIVE'
  | 'ACCEPTED_EXCEPTION'
  | 'FIXED_DEFECT'

export type ReconciliationFinding = {
  id: string
  scheme_version_id: string
  blueprint_version_id: string
  first_job_id: string | null
  last_job_id: string | null
  subject: string
  question_id: string | null
  code: string
  scope: string
  severity: string
  blocking: boolean
  message: string
  action: string | null
  pages: number[]
  detail: Record<string, unknown>
  alignment_confidence: number | null
  observed_count: number
  resolution_status: string
  disposition: string | null
  suppression_key: string | null
  corrected_scheme_version_id: string | null
  resolved_by: string | null
  resolved_at: string | null
  resolution_note: string | null
  created_at: string
  updated_at: string
}

export type FindingHistory = {
  action: string
  actor_type: string
  actor_id: string | null
  detail: Record<string, unknown>
  created_at: string
}

export type ReconciliationFindingDetail = ReconciliationFinding & {
  history: FindingHistory[]
}

export type FindingQuery = {
  status?: string
  severity?: string
  code?: string
  questionId?: string
  blocking?: boolean
  limit?: number
  offset?: number
}

export type ResolutionBody = {
  disposition: ResolutionDisposition
  note: string
  expected_resolution_status?: string | null
  corrected_scheme_version_id?: string | null
}

function listPath(schemeVersionId: string, query: FindingQuery): string {
  const params = new URLSearchParams()
  if (query.status) params.set('status', query.status)
  if (query.severity) params.set('severity', query.severity)
  if (query.code) params.set('code', query.code)
  if (query.questionId !== undefined) params.set('question_id', query.questionId)
  if (query.blocking !== undefined) params.set('blocking', String(query.blocking))
  if (query.limit !== undefined) params.set('limit', String(query.limit))
  if (query.offset !== undefined) params.set('offset', String(query.offset))
  const suffix = params.toString()
  return `/api/v1/scheme-versions/${schemeVersionId}/reconciliation-findings${suffix ? `?${suffix}` : ''}`
}

export const findingsService = {
  list(
    schemeVersionId: string,
    query: FindingQuery,
    options?: RequestOptions,
  ): Promise<ApiResult<ReconciliationFinding[]>> {
    return apiGet<ReconciliationFinding[]>(listPath(schemeVersionId, query), options)
  },

  detail(id: string, options?: RequestOptions): Promise<ApiResult<ReconciliationFindingDetail>> {
    return apiGet<ReconciliationFindingDetail>(`/api/v1/reconciliation-findings/${id}`, options)
  },

  resolve(
    id: string,
    body: ResolutionBody,
    options?: RequestOptions,
  ): Promise<ApiResult<ReconciliationFindingDetail>> {
    return apiPost<ReconciliationFindingDetail>(
      `/api/v1/reconciliation-findings/${id}/resolution`,
      body,
      options,
    )
  },
}
