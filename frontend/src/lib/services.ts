import {
  apiBlob,
  apiDelete,
  apiGet,
  apiPatch,
  apiPost,
  apiPut,
  apiRequest,
  apiUpload,
  type ApiResult,
  type RequestOptions,
} from './api/client'
import { env } from './env'
import type {
  Assignment,
  AssignmentActivityPage,
  AssignmentAutomationState,
  RemarkPolicy,
  AssignmentListPage,
  AssignmentOverview,
  AssignmentReconcileReport,
  AssignmentResults,
  AssignmentReviewPage,
  AssignmentSubmissionPage,
  AuditEventPage,
  AuditQuery,
  Blueprint,
  CohortRead,
  DocumentMeta,
  Exam,
  Gradebook,
  InboxItem,
  Invitation,
  Job,
  JobDetail,
  JobProgress,
  JobResults,
  MarkingHistoryPage,
  Me,
  Member,
  MessagingConversation,
  MessagingDirectoryUser,
  MessagingMessage,
  MessagingMessagePage,
  MessagingNotification,
  MessagingSearchHit,
  MessagingUnreadCount,
  Notification,
  PageMeta,
  PlatformSettings,
  RetentionPreview,
  RetentionSweep,
  ReportDetail,
  ReportRow,
  ExtractionJobAccepted,
  ExtractionJobDetail,
  BlueprintReview,
  SchemeCriterion,
  SchemeUpload,
  SchemeVersion,
  SchoolClass,
  Student,
  StudentImportResult,
  Submission,
  Workspace,
  Dashboard,
  CorrectionPreview,
} from './api/types'

/**
 * The typed engine boundary.
 *
 * Every function takes the caller's bearer token explicitly: the screens never
 * build a URL, and a component cannot accidentally call the API without the
 * session that authorises it.
 */

type Opts = RequestOptions | undefined

export const identityService = {
  me: (options?: Opts): Promise<ApiResult<Me>> => apiGet<Me>('/api/v1/me', options),

  members: (workspaceId: string, options?: Opts): Promise<ApiResult<Member[]>> =>
    apiGet<Member[]>(`/api/v1/workspaces/${workspaceId}/members`, options),

  updateMemberRole: (
    workspaceId: string,
    userId: string,
    body: { role: string; reason?: string | null },
    options?: Opts,
  ): Promise<ApiResult<Member>> =>
    apiPatch<Member>(`/api/v1/workspaces/${workspaceId}/members/${userId}`, body, options),

  invitations: (options?: Opts): Promise<ApiResult<Invitation[]>> =>
    apiGet<Invitation[]>('/api/v1/invitations', options),

  invite: (
    workspaceId: string,
    body: { email: string; role: string; expires_in_days?: number; note?: string },
    options?: Opts,
  ): Promise<ApiResult<Invitation>> =>
    apiPost<Invitation>(`/api/v1/workspaces/${workspaceId}/invitations`, body, options),

  revoke: (invitationId: string, reason: string, options?: Opts): Promise<ApiResult<Invitation>> =>
    apiPost<Invitation>(
      `/api/v1/invitations/${invitationId}/revoke?reason=${encodeURIComponent(reason)}`,
      {},
      options,
    ),

  accept: (code: string, options?: Opts): Promise<ApiResult<Me>> =>
    apiPost<Me>('/api/v1/invitations/accept', { code }, options),
}

export const workspaceService = {
  list: (options?: Opts): Promise<ApiResult<Workspace[]>> =>
    apiGet<Workspace[]>('/api/v1/workspaces', options),

  get: (workspaceId: string, options?: Opts): Promise<ApiResult<Workspace>> =>
    apiGet<Workspace>(`/api/v1/workspaces/${workspaceId}`, options),

  dashboard: (workspaceId: string, options?: Opts): Promise<ApiResult<Dashboard>> =>
    apiGet<Dashboard>(`/api/v1/workspaces/${workspaceId}/dashboard`, options),

  inbox: (workspaceId: string, options?: Opts): Promise<ApiResult<InboxItem[]>> =>
    apiGet<InboxItem[]>(`/api/v1/workspaces/${workspaceId}/inbox`, options),

  reports: (workspaceId: string, options?: Opts): Promise<ApiResult<ReportRow[]>> =>
    apiGet<ReportRow[]>(`/api/v1/workspaces/${workspaceId}/reports`, options),

  gradebook: (workspaceId: string, options?: Opts): Promise<ApiResult<Gradebook>> =>
    apiGet<Gradebook>(`/api/v1/workspaces/${workspaceId}/gradebook`, options),

  cohort: (
    workspaceId: string,
    assignmentId: string,
    options?: Opts,
  ): Promise<ApiResult<CohortRead>> =>
    apiGet<CohortRead>(
      `/api/v1/workspaces/${workspaceId}/cohort?assignment_id=${encodeURIComponent(assignmentId)}`,
      options,
    ),

  audit: (
    workspaceId: string,
    query?: AuditQuery,
    options?: Opts,
  ): Promise<ApiResult<AuditEventPage>> =>
    apiGet<AuditEventPage>(
      `/api/v1/workspaces/${workspaceId}/audit${auditQueryString(query)}`,
      options,
    ),

  notifications: (workspaceId: string, options?: Opts): Promise<ApiResult<Notification[]>> =>
    apiGet<Notification[]>(`/api/v1/workspaces/${workspaceId}/notifications`, options),

  markingHistory: (
    workspaceId: string,
    query?: { limit?: number; offset?: number; state?: string },
    options?: Opts,
  ): Promise<ApiResult<MarkingHistoryPage>> => {
    const params = new URLSearchParams()
    if (query?.limit !== undefined) params.set('limit', String(query.limit))
    if (query?.offset !== undefined) params.set('offset', String(query.offset))
    if (query?.state) params.set('state', query.state)
    const suffix = params.toString() ? `?${params.toString()}` : ''
    return apiGet<MarkingHistoryPage>(
      `/api/v1/workspaces/${workspaceId}/marking-history${suffix}`,
      options,
    )
  },
}

function auditQueryString(query?: AuditQuery): string {
  if (!query) return ''
  const params = new URLSearchParams()
  for (const key of [
    'action',
    'entity_type',
    'entity_id',
    'actor',
    'actor_type',
    'date_from',
    'date_to',
    'before',
    'workspace_id',
  ] as const) {
    const value = query[key]
    if (value) params.set(key, value)
  }
  if (query.limit !== undefined) params.set('limit', String(query.limit))
  const suffix = params.toString()
  return suffix ? `?${suffix}` : ''
}

/** Platform-level reads that are not workspace-scoped. */
export const platformService = {
  audit: (query?: AuditQuery, options?: Opts): Promise<ApiResult<AuditEventPage>> =>
    apiGet<AuditEventPage>(`/api/v1/admin/audit${auditQueryString(query)}`, options),
}

/** The single platform configuration row and its retention sweep. */
export const platformSettingsService = {
  read: (options?: Opts): Promise<ApiResult<PlatformSettings>> =>
    apiGet<PlatformSettings>('/api/v1/admin/settings', options),

  update: (
    body: {
      default_workspace_template: string
      uploaded_script_retention_days: number
      audit_view_allowed_account_types: string[]
      expected_version: number
    },
    options?: Opts,
  ): Promise<ApiResult<PlatformSettings>> =>
    apiPut<PlatformSettings>('/api/v1/admin/settings', body, options),

  retentionPreview: (options?: Opts): Promise<ApiResult<RetentionPreview>> =>
    apiGet<RetentionPreview>('/api/v1/admin/settings/retention/preview', options),

  sweepRetention: (
    body: { expected_retention_days: number; limit?: number },
    options?: Opts,
  ): Promise<ApiResult<RetentionSweep>> =>
    apiPost<RetentionSweep>('/api/v1/admin/settings/retention/sweep', body, options),
}

export const rosterService = {
  classes: (workspaceId: string, options?: Opts): Promise<ApiResult<SchoolClass[]>> =>
    apiGet<SchoolClass[]>(`/api/v1/workspaces/${workspaceId}/classes`, options),

  createClass: (
    workspaceId: string,
    body: { name: string; year_group?: string | null },
    options?: Opts,
  ): Promise<ApiResult<SchoolClass>> =>
    apiPost<SchoolClass>(`/api/v1/workspaces/${workspaceId}/classes`, body, options),

  students: (
    workspaceId: string,
    query?: { class_id?: string },
    options?: Opts,
  ): Promise<ApiResult<Student[]>> =>
    apiGet<Student[]>(
      `/api/v1/workspaces/${workspaceId}/students${
        query?.class_id ? `?class_id=${encodeURIComponent(query.class_id)}` : ''
      }`,
      options,
    ),

  createStudent: (
    workspaceId: string,
    body: { student_ref: string; display_name?: string | null; class_id?: string | null },
    options?: Opts,
  ): Promise<ApiResult<Student>> =>
    apiPost<Student>(`/api/v1/workspaces/${workspaceId}/students`, body, options),

  importStudents: (
    workspaceId: string,
    file: File,
    options?: Opts,
  ): Promise<ApiResult<StudentImportResult>> => {
    const form = new FormData()
    form.set('file', file)
    return apiUpload<StudentImportResult>(
      `/api/v1/workspaces/${workspaceId}/students/import`,
      form,
      options,
    )
  },
}

export const examService = {
  list: (options?: Opts): Promise<ApiResult<Exam[]>> => apiGet<Exam[]>('/api/v1/exams', options),

  create: (
    body: { title: string; board?: string | null; paper_code?: string | null },
    options?: Opts,
  ): Promise<ApiResult<Exam>> => apiPost<Exam>('/api/v1/exams', body, options),

  blueprint: (examId: string, options?: Opts): Promise<ApiResult<Blueprint>> =>
    apiGet<Blueprint>(`/api/v1/exams/${examId}/blueprint`, options),

  putBlueprint: (
    examId: string,
    body: { structure: Blueprint['structure']; approve: boolean; reason?: string },
    options?: Opts,
  ): Promise<ApiResult<Blueprint>> =>
    apiPut<Blueprint>(`/api/v1/exams/${examId}/blueprint`, body, options),

  schemeVersions: (examId: string, options?: Opts): Promise<ApiResult<SchemeVersion[]>> =>
    apiGet<SchemeVersion[]>(`/api/v1/exams/${examId}/scheme-versions`, options),

  uploadScheme: (
    examId: string,
    title: string,
    file: File,
    options?: Opts,
  ): Promise<ApiResult<SchemeUpload>> => {
    const form = new FormData()
    form.set('title', title)
    form.set('file', file)
    return apiUpload<SchemeUpload>(`/api/v1/exams/${examId}/schemes`, form, options)
  },

  approveScheme: (versionId: string, reason: string, options?: Opts): Promise<ApiResult<SchemeVersion>> =>
    apiPost<SchemeVersion>(`/api/v1/schemes/${versionId}/approve`, { reason }, options),

  schemeCriteria: (versionId: string, options?: Opts): Promise<ApiResult<SchemeCriterion[]>> =>
    apiGet<SchemeCriterion[]>(`/api/v1/schemes/${versionId}/criteria`, options),

  approveSchemeCriteria: (
    versionId: string,
    blueprintVersionId: string,
    reason: string,
    options?: Opts,
  ): Promise<ApiResult<SchemeVersion>> =>
    apiPost<SchemeVersion>(
      `/api/v1/schemes/${versionId}/criteria/approval`,
      { blueprint_version_id: blueprintVersionId, reason },
      options,
    ),

  createSchemeCriterion: (
    versionId: string,
    body: {
      blueprint_version_id: string
      question_id: string
      code: string
      marks: number
      ordinal?: number
      description: string
      expected_answer?: string | null
    },
    options?: Opts,
  ): Promise<ApiResult<SchemeCriterion>> =>
    apiPost<SchemeCriterion>(`/api/v1/schemes/${versionId}/criteria`, body, options),

  updateSchemeCriterion: (
    versionId: string,
    criterionId: string,
    body: {
      blueprint_version_id?: string
      marks?: number
      description?: string
      expected_answer?: string | null
    },
    options?: Opts,
  ): Promise<ApiResult<SchemeCriterion>> =>
    apiPatch<SchemeCriterion>(
      `/api/v1/schemes/${versionId}/criteria/${criterionId}`,
      body,
      options,
    ),

  deleteSchemeCriterion: (
    versionId: string,
    criterionId: string,
    options?: Opts,
  ): Promise<ApiResult<void>> =>
    apiDelete<void>(`/api/v1/schemes/${versionId}/criteria/${criterionId}`, options),

  reviseSchemeVersion: (
    versionId: string,
    options?: Opts,
  ): Promise<ApiResult<SchemeVersion>> =>
    apiPost<SchemeVersion>(`/api/v1/schemes/${versionId}/revisions`, undefined, options),

  /**
   * Start a transcription and get its job back. The reading itself runs on the
   * worker: the request returns in milliseconds, and the screen polls the job.
   */
  extractSchemeCriteria: (
    versionId: string,
    blueprintVersionId: string,
    options?: Opts,
  ): Promise<ApiResult<ExtractionJobAccepted>> =>
    apiPost<ExtractionJobAccepted>(
      `/api/v1/schemes/${versionId}/criteria/extractions`,
      { blueprint_version_id: blueprintVersionId },
      options,
    ),

  extract: (
    examId: string,
    schemeVersionId: string,
    options?: Opts,
  ): Promise<ApiResult<ExtractionJobAccepted>> =>
    apiPost<ExtractionJobAccepted>(
      `/api/v1/exams/${examId}/blueprint/extractions`,
      { scheme_version_id: schemeVersionId },
      options,
    ),

  extractionJob: (jobId: string, options?: Opts): Promise<ApiResult<ExtractionJobDetail>> =>
    apiGet<ExtractionJobDetail>(`/api/v1/extraction-jobs/${jobId}`, options),

  latestExtraction: (
    examId: string,
    extractionType: 'BLUEPRINT' | 'CRITERIA',
    options?: Opts,
  ): Promise<ApiResult<ExtractionJobDetail | null>> =>
    apiGet<ExtractionJobDetail | null>(
      `/api/v1/exams/${examId}/extractions?extraction_type=${extractionType}`,
      options,
    ),

  cancelExtraction: (jobId: string, options?: Opts): Promise<ApiResult<ExtractionJobDetail>> =>
    apiPost<ExtractionJobDetail>(`/api/v1/extraction-jobs/${jobId}/cancel`, undefined, options),

  retryExtraction: (jobId: string, options?: Opts): Promise<ApiResult<ExtractionJobDetail>> =>
    apiPost<ExtractionJobDetail>(`/api/v1/extraction-jobs/${jobId}/retry`, undefined, options),

  blueprintReview: (examId: string, options?: Opts): Promise<ApiResult<BlueprintReview>> =>
    apiGet<BlueprintReview>(`/api/v1/exams/${examId}/blueprint/review`, options),

  approveBlueprintVersion: (
    examId: string,
    versionId: string,
    reason: string,
    options?: Opts,
  ): Promise<ApiResult<Blueprint>> =>
    apiPost<Blueprint>(
      `/api/v1/exams/${examId}/blueprint/versions/${versionId}/approval`,
      { reason },
      options,
    ),
}

export const assignmentService = {
  list: (workspaceId: string, options?: Opts): Promise<ApiResult<Assignment[]>> =>
    apiGet<Assignment[]>(`/api/v1/workspaces/${workspaceId}/assignments`, options),

  get: (assignmentId: string, options?: Opts): Promise<ApiResult<Assignment>> =>
    apiGet<Assignment>(`/api/v1/assignments/${assignmentId}`, options),

  create: (
    body: {
      exam_id: string
      blueprint_version_id: string
      scheme_version_id: string
      name: string
      /** The class the assignment belongs to; the engine validates it. */
      course_id: string
      review_mode?: string
      completion_threshold?: number
      /** A draft holds its paper but refuses correction until it is published. */
      status?: 'DRAFT' | 'PUBLISHED'
    },
    options?: Opts,
  ): Promise<ApiResult<Assignment>> => apiPost<Assignment>('/api/v1/assignments', body, options),

  submissions: (assignmentId: string, options?: Opts): Promise<ApiResult<Submission[]>> =>
    apiGet<Submission[]>(`/api/v1/assignments/${assignmentId}/submissions`, options),
}

/**
 * The assignment control centre.
 *
 * One screen manages one assignment; every call names that assignment and the
 * engine scopes it to the class the caller may see.  The write calls are the
 * ones a teacher makes (configuration, lifecycle, automation, release); the
 * reads are shared with a reviewer.
 */
export const assignmentControlService = {
  list: (
    workspaceId: string,
    query: { course_id?: string; status?: string; limit?: number; offset?: number },
    options?: Opts,
  ): Promise<ApiResult<AssignmentListPage>> => {
    const params = new URLSearchParams()
    if (query.course_id) params.set('course_id', query.course_id)
    if (query.status) params.set('status', query.status)
    if (query.limit !== undefined) params.set('limit', String(query.limit))
    if (query.offset !== undefined) params.set('offset', String(query.offset))
    const suffix = params.size ? `?${params.toString()}` : ''
    return apiGet<AssignmentListPage>(
      `/api/v1/workspaces/${workspaceId}/assignments/overview${suffix}`,
      options,
    )
  },

  overview: (assignmentId: string, options?: Opts): Promise<ApiResult<AssignmentOverview>> =>
    apiGet<AssignmentOverview>(`/api/v1/assignments/${assignmentId}/overview`, options),

  updateConfiguration: (
    assignmentId: string,
    body: {
      name?: string
      instructions?: string | null
      due_date?: string | null
      review_mode?: string
      completion_threshold?: number
    },
    options?: Opts,
  ): Promise<ApiResult<Assignment>> =>
    apiPatch<Assignment>(`/api/v1/assignments/${assignmentId}/configuration`, body, options),

  lifecycle: (
    assignmentId: string,
    body: { action: 'PUBLISH' | 'CLOSE' | 'REOPEN' | 'ARCHIVE' | 'UNARCHIVE'; reason?: string },
    options?: Opts,
  ): Promise<ApiResult<Assignment>> =>
    apiPost<Assignment>(`/api/v1/assignments/${assignmentId}/lifecycle`, body, options),

  automation: (
    assignmentId: string,
    options?: Opts,
  ): Promise<ApiResult<AssignmentAutomationState>> =>
    apiGet<AssignmentAutomationState>(`/api/v1/assignments/${assignmentId}/automation`, options),

  updateAutomation: (
    assignmentId: string,
    body: { event_driven?: boolean; schedule_minutes?: number; remark_policy?: RemarkPolicy },
    options?: Opts,
  ): Promise<ApiResult<AssignmentAutomationState>> =>
    apiPut<AssignmentAutomationState>(
      `/api/v1/assignments/${assignmentId}/automation`,
      body,
      options,
    ),

  /**
   * Make an approved scheme version the one this assignment marks against.
   * Jobs already created keep the version they started with.
   */
  attachScheme: (
    assignmentId: string,
    schemeVersionId: string,
    options?: Opts,
  ): Promise<ApiResult<Assignment>> =>
    apiPost<Assignment>(
      `/api/v1/assignments/${assignmentId}/scheme`,
      { scheme_version_id: schemeVersionId },
      options,
    ),

  runCheck: (assignmentId: string, options?: Opts): Promise<ApiResult<AssignmentReconcileReport>> =>
    apiPost<AssignmentReconcileReport>(
      `/api/v1/assignments/${assignmentId}/automation/check`,
      {},
      options,
    ),

  submissions: (
    assignmentId: string,
    query: { state?: string; limit?: number; offset?: number },
    options?: Opts,
  ): Promise<ApiResult<AssignmentSubmissionPage>> => {
    const params = new URLSearchParams()
    if (query.state) params.set('state', query.state)
    if (query.limit !== undefined) params.set('limit', String(query.limit))
    if (query.offset !== undefined) params.set('offset', String(query.offset))
    const suffix = params.size ? `?${params.toString()}` : ''
    return apiGet<AssignmentSubmissionPage>(
      `/api/v1/assignments/${assignmentId}/submissions/rows${suffix}`,
      options,
    )
  },

  results: (
    assignmentId: string,
    query: { limit?: number; offset?: number },
    options?: Opts,
  ): Promise<ApiResult<AssignmentResults>> => {
    const params = new URLSearchParams()
    if (query.limit !== undefined) params.set('limit', String(query.limit))
    if (query.offset !== undefined) params.set('offset', String(query.offset))
    const suffix = params.size ? `?${params.toString()}` : ''
    return apiGet<AssignmentResults>(
      `/api/v1/assignments/${assignmentId}/results${suffix}`,
      options,
    )
  },

  releaseResults: (
    assignmentId: string,
    body: { released: boolean; reason?: string },
    options?: Opts,
  ): Promise<ApiResult<Assignment>> =>
    apiPost<Assignment>(`/api/v1/assignments/${assignmentId}/results/release`, body, options),

  review: (assignmentId: string, options?: Opts): Promise<ApiResult<AssignmentReviewPage>> =>
    apiGet<AssignmentReviewPage>(`/api/v1/assignments/${assignmentId}/review`, options),

  activity: (
    assignmentId: string,
    query: { limit?: number; offset?: number },
    options?: Opts,
  ): Promise<ApiResult<AssignmentActivityPage>> => {
    const params = new URLSearchParams()
    if (query.limit !== undefined) params.set('limit', String(query.limit))
    if (query.offset !== undefined) params.set('offset', String(query.offset))
    const suffix = params.size ? `?${params.toString()}` : ''
    return apiGet<AssignmentActivityPage>(
      `/api/v1/assignments/${assignmentId}/activity${suffix}`,
      options,
    )
  },
}

export const submissionService = {
  get: (submissionId: string, options?: Opts): Promise<ApiResult<Submission>> =>
    apiGet<Submission>(`/api/v1/submissions/${submissionId}`, options),

  register: (
    body: { assignment_id: string; student_ref: string; content_hash: string },
    options?: Opts,
  ): Promise<ApiResult<Submission>> => apiPost<Submission>('/api/v1/submissions', body, options),

  uploadDocument: (
    submissionId: string,
    file: File,
    options?: Opts,
  ): Promise<ApiResult<DocumentMeta>> => {
    const form = new FormData()
    form.set('file', file)
    return apiUpload<DocumentMeta>(`/api/v1/submissions/${submissionId}/documents`, form, options)
  },

  results: (submissionId: string, options?: Opts): Promise<ApiResult<JobResults>> =>
    apiGet<JobResults>(`/api/v1/submissions/${submissionId}/results`, options),

  pages: (submissionId: string, options?: Opts): Promise<ApiResult<PageMeta[]>> =>
    apiGet<PageMeta[]>(`/api/v1/submissions/${submissionId}/pages`, options),

  pageImage: (submissionId: string, pageIndex: number, options?: Opts): Promise<ApiResult<Blob>> =>
    apiBlob(`/api/v1/submissions/${submissionId}/pages/${pageIndex}`, options),

  /**
   * The individual-student correction report, rendered by the V5 report
   * generator on the engine. It is a PDF, so it is fetched as a blob and the
   * browser either opens it in a tab or saves it.
   */
  report: (
    submissionId: string,
    detail: ReportDetail,
    options?: Opts,
  ): Promise<ApiResult<Blob>> =>
    apiBlob(`/api/v1/submissions/${submissionId}/report?detail=${detail}`, options),

  jobs: (submissionId: string, options?: Opts): Promise<ApiResult<Job[]>> =>
    apiGet<Job[]>(`/api/v1/submissions/${submissionId}/corrections`, options),
}

/**
 * Whether the engine this build points at actually serves the correction-preview
 * reads below.
 *
 * It is a build-time declaration (`VITE_PREVIEW_ENDPOINT=true`), not a guess and
 * not a probe. The engine on `main` has no `/submissions/{id}/preview` route and
 * no `/documents/{id}/pages/{i}` route, so every deployed build leaves the
 * variable unset and the screen says so plainly instead of requesting a
 * capability it has just declared absent. Set the variable in the same change
 * that ships the endpoint.
 */
export const PREVIEW_ENDPOINT_DEPLOYED = env.previewEndpoint

/**
 * The correction preview's two reads.
 *
 * Both are read-only: one composes the stored correction, criteria and archive;
 * the other serves a rendered page of a document the workspace owns.
 */
export const previewService = {
  get: (submissionId: string, options?: Opts): Promise<ApiResult<CorrectionPreview>> =>
    apiGet<CorrectionPreview>(`/api/v1/submissions/${submissionId}/preview`, options),

  documentPageImage: (
    documentId: string,
    pageIndex: number,
    options?: Opts,
  ): Promise<ApiResult<Blob>> =>
    apiBlob(`/api/v1/documents/${documentId}/pages/${pageIndex}`, options),
}

/** Shown by the correction-preview screen when the engine has no preview route. */
export const PREVIEW_ENDPOINT_NOT_DEPLOYED_REASON =
  'This revision of the engine does not serve GET /api/v1/submissions/{id}/preview, so there is no stored correction to read here. The screen exists; the endpoint that answers it is not part of the backend this build ships.'

export const queueService = {
  list: (workspaceId: string, options?: Opts): Promise<ApiResult<Job[]>> =>
    apiGet<Job[]>(`/api/v1/workspaces/${workspaceId}/corrections`, options),

  detail: (jobId: string, options?: Opts): Promise<ApiResult<JobDetail>> =>
    apiGet<JobDetail>(`/api/v1/corrections/${jobId}`, options),

  cancel: (jobId: string, options?: Opts): Promise<ApiResult<Job>> =>
    apiPost<Job>(`/api/v1/corrections/${jobId}/cancel`, {}, options),

  retry: (jobId: string, options?: Opts): Promise<ApiResult<Job>> =>
    apiPost<Job>(`/api/v1/corrections/${jobId}/retry`, {}, options),

  /** Re-mark a refused run as a new job; a repeat returns the one in progress. */
  recover: (jobId: string, body: { reason: string }, options?: Opts): Promise<ApiResult<Job>> =>
    apiPost<Job>(`/api/v1/corrections/${jobId}/recover`, body, options),

  create: (
    body: { assignment_id: string; submission_id: string },
    options?: Opts,
  ): Promise<ApiResult<Job>> => apiPost<Job>('/api/v1/corrections', body, options),
}

export const resultsService = {
  override: (
    questionResultId: string,
    body: { awarded_marks: number; reason: string; expected_record_version?: number },
    options?: Opts,
  ): Promise<ApiResult<JobResults>> =>
    apiPost<JobResults>(`/api/v1/results/${questionResultId}/override`, body, options),

  review: (
    jobId: string,
    questionId: string,
    body: {
      decision: 'UPHOLD' | 'CHANGE' | 'INDEPENDENT'
      awarded_marks?: number
      reason: string
    },
    options?: Opts,
  ): Promise<ApiResult<JobResults>> =>
    apiPost<JobResults>(
      `/api/v1/corrections/${jobId}/reviews/${encodeURIComponent(questionId)}`,
      body,
      options,
    ),

  approve: (
    jobId: string,
    body: { note?: string; expected_record_version?: number },
    options?: Opts,
  ): Promise<ApiResult<JobResults>> =>
    apiPost<JobResults>(`/api/v1/corrections/${jobId}/approve`, body, options),
}

/** The engine's own liveness and readiness answers. */
export type EngineHealth = { status: string; service: string; version: string }

export type EngineReadiness = { status: string; database: string }

export const healthService = {
  live: (options?: Opts): Promise<ApiResult<EngineHealth>> => apiGet<EngineHealth>('/health', options),

  ready: (options?: Opts): Promise<ApiResult<EngineReadiness>> =>
    apiGet<EngineReadiness>('/ready', options),
}

/**
 * Every subsystem, observed separately.
 *
 * `unknown` is a real answer: this build has no observation. It is deliberately
 * distinct from `unavailable`, which means the subsystem was seen to be down.
 */
export type SubsystemState = 'ok' | 'degraded' | 'unavailable' | 'unknown' | 'not_implemented'

export type SubsystemStatus = {
  state: SubsystemState
  summary: string
  detail: string | null
}

export type FeatureStatus = {
  name: string
  state: 'available' | 'degraded' | 'unavailable' | 'not_implemented'
  reason: string
}

/**
 * Whether the component exists, what it is doing now, and whether it can do its
 * job — three separate facts the engine reports separately.
 */
export type ComponentDeployment = 'deployed' | 'not_deployed' | 'not_configured' | 'unknown'

export type ComponentOperational =
  | 'available'
  | 'starting'
  | 'degraded'
  | 'unavailable'
  | 'unverified'
  | 'unknown'

export type ComponentReadiness =
  | 'ready'
  | 'not_ready'
  | 'not_applicable'
  | 'unavailable'
  | 'unknown'

export type ComponentHealth = {
  name: string
  deployment: ComponentDeployment
  operational: ComponentOperational
  readiness: ComponentReadiness
  checked_at: string
  last_success_at: string | null
  last_failure_at: string | null
  last_failure: string | null
  diagnostic: string
}

export type SystemStatus = {
  checked_at: string
  service: string
  version: string
  environment: string
  /** Release provenance from the artifact's own metadata; null when absent. */
  commit?: string | null
  release?: string | null
  built_at?: string | null
  migration_head?: string | null
  api: SubsystemStatus
  engine: SubsystemStatus
  readiness: SubsystemStatus
  database: SubsystemStatus
  worker: SubsystemStatus
  provider: SubsystemStatus
  /** Absent only if an older engine build answers without component detail. */
  components?: ComponentHealth[]
  features: FeatureStatus[]
}

export const statusService = {
  read: (options?: Opts): Promise<ApiResult<SystemStatus>> =>
    apiGet<SystemStatus>('/status', options),
}

/** SHA-256 of a file, hex encoded — the submission's content identity. */
export async function sha256File(file: File): Promise<string> {
  const digest = await crypto.subtle.digest('SHA-256', await file.arrayBuffer())
  return Array.from(new Uint8Array(digest))
    .map((byte) => byte.toString(16).padStart(2, '0'))
    .join('')
}

/**
 * Manual correction: an ordinary correction job created from uploaded files.
 *
 * The intake endpoint runs the same scheme, blueprint and marking services as
 * the assignment workflow. It returns only after the job is stored, so the page
 * can begin polling persisted progress immediately.
 */
export const manualCorrectionService = {
  create: (
    body: {
      studentFile: File
      schemeFile: File
      questionPaper?: File | null
      studentRef?: string
      board?: string
      subject?: string
      qualification?: string
      paperCode?: string
      markingMode?: string
    },
    options?: Opts,
  ): Promise<ApiResult<Job>> => {
    const form = new FormData()
    form.set('student_file', body.studentFile)
    form.set('scheme_file', body.schemeFile)
    if (body.questionPaper) form.set('question_paper', body.questionPaper)
    form.set('student_ref', body.studentRef ?? '')
    form.set('board', body.board ?? '')
    form.set('subject', body.subject ?? '')
    form.set('qualification', body.qualification ?? '')
    form.set('paper_code', body.paperCode ?? '')
    form.set('marking_mode', body.markingMode ?? '')
    return apiUpload<Job>('/api/v1/manual-corrections', form, options)
  },

  list: (options?: Opts): Promise<ApiResult<Job[]>> =>
    apiGet<Job[]>('/api/v1/manual-corrections', options),

  progress: (jobId: string, options?: Opts): Promise<ApiResult<JobProgress>> =>
    apiGet<JobProgress>(`/api/v1/corrections/${jobId}/progress`, options),
}

export const messagingService = {
  directory: (q: string | undefined, options?: Opts): Promise<ApiResult<MessagingDirectoryUser[]>> => {
    const suffix = q?.trim() ? `?q=${encodeURIComponent(q.trim())}` : ''
    return apiGet<MessagingDirectoryUser[]>(`/api/v1/messaging/directory${suffix}`, options)
  },

  conversations: (
    q: string | undefined,
    options?: Opts,
  ): Promise<ApiResult<MessagingConversation[]>> => {
    const suffix = q?.trim() ? `?q=${encodeURIComponent(q.trim())}` : ''
    return apiGet<MessagingConversation[]>(`/api/v1/messaging/conversations${suffix}`, options)
  },

  createDirect: (
    userId: string,
    options?: Opts,
  ): Promise<ApiResult<MessagingConversation>> =>
    apiPost<MessagingConversation>(
      '/api/v1/messaging/conversations/direct',
      { user_id: userId },
      options,
    ),

  createChannel: (
    body: { title: string; topic?: string | null; post_policy?: 'EVERYONE' | 'MANAGERS' },
    options?: Opts,
  ): Promise<ApiResult<MessagingConversation>> =>
    apiPost<MessagingConversation>('/api/v1/messaging/channels', body, options),

  updateChannel: (
    conversationId: string,
    body: {
      title?: string
      topic?: string | null
      post_policy?: 'EVERYONE' | 'MANAGERS'
      archived?: boolean
    },
    options?: Opts,
  ): Promise<ApiResult<MessagingConversation>> =>
    apiPatch<MessagingConversation>(
      `/api/v1/messaging/channels/${conversationId}`,
      body,
      options,
    ),

  messages: (
    conversationId: string,
    query?: { before?: string; limit?: number },
    options?: Opts,
  ): Promise<ApiResult<MessagingMessagePage>> => {
    const params = new URLSearchParams()
    if (query?.before) params.set('before', query.before)
    if (query?.limit) params.set('limit', String(query.limit))
    const suffix = params.toString() ? `?${params.toString()}` : ''
    return apiGet<MessagingMessagePage>(
      `/api/v1/messaging/conversations/${conversationId}/messages${suffix}`,
      options,
    )
  },

  send: (
    conversationId: string,
    body: {
      body: string
      client_id: string
      reply_to_id?: string | null
      mentioned_user_ids?: string[]
    },
    options?: Opts,
  ): Promise<ApiResult<MessagingMessage>> =>
    apiPost<MessagingMessage>(
      `/api/v1/messaging/conversations/${conversationId}/messages`,
      body,
      options,
    ),

  edit: (messageId: string, body: string, options?: Opts): Promise<ApiResult<MessagingMessage>> =>
    apiPatch<MessagingMessage>(`/api/v1/messaging/messages/${messageId}`, { body }, options),

  remove: (messageId: string, options?: Opts): Promise<ApiResult<MessagingMessage>> =>
    apiRequest<MessagingMessage>(
      `/api/v1/messaging/messages/${messageId}`,
      { method: 'DELETE' },
      options,
    ),

  pin: (
    messageId: string,
    pinned: boolean,
    options?: Opts,
  ): Promise<ApiResult<MessagingMessage>> =>
    apiPatch<MessagingMessage>(
      `/api/v1/messaging/messages/${messageId}/pin`,
      { pinned },
      options,
    ),

  markRead: (conversationId: string, options?: Opts): Promise<ApiResult<unknown>> =>
    apiPost<unknown>(
      `/api/v1/messaging/conversations/${conversationId}/read`,
      {},
      options,
    ),

  setMuted: (
    conversationId: string,
    muted: boolean,
    options?: Opts,
  ): Promise<ApiResult<MessagingConversation>> =>
    apiPatch<MessagingConversation>(
      `/api/v1/messaging/conversations/${conversationId}/membership`,
      { muted },
      options,
    ),

  search: (q: string, options?: Opts): Promise<ApiResult<MessagingSearchHit[]>> =>
    apiGet<MessagingSearchHit[]>(
      `/api/v1/messaging/search?q=${encodeURIComponent(q)}`,
      options,
    ),

  notifications: (
    unreadOnly: boolean,
    options?: Opts,
  ): Promise<ApiResult<MessagingNotification[]>> =>
    apiGet<MessagingNotification[]>(
      `/api/v1/messaging/notifications?unread_only=${unreadOnly ? 'true' : 'false'}`,
      options,
    ),

  unreadCount: (options?: Opts): Promise<ApiResult<MessagingUnreadCount>> =>
    apiGet<MessagingUnreadCount>('/api/v1/messaging/notifications/unread-count', options),

  readNotification: (
    notificationId: string,
    options?: Opts,
  ): Promise<ApiResult<MessagingNotification>> =>
    apiPost<MessagingNotification>(
      `/api/v1/messaging/notifications/${notificationId}/read`,
      {},
      options,
    ),

  readAllNotifications: (options?: Opts): Promise<ApiResult<MessagingUnreadCount>> =>
    apiPost<MessagingUnreadCount>('/api/v1/messaging/notifications/read-all', {}, options),
}
