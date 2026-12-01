/**
 * Typed contracts for the correction engine.
 *
 * These mirror the engine's response models (`backend/app/schemas/*`) field for
 * field, in snake_case, so a screen cannot be written against a shape the API
 * does not return. Optional fields are genuinely optional in the API.
 */

export type EngineRole =
  | 'OWNER'
  | 'ADMIN'
  | 'TEACHER'
  | 'REVIEWER'
  | 'VIEWER'
  | 'PLATFORM_OWNER'

export type UiRole = 'owner' | 'supervisor' | 'assistant' | 'viewer' | 'platform_operator'

export type Me = {
  user_id: string
  subject: string
  email: string | null
  display_name: string | null
  tenant_id: string
  workspace_name: string
  workspace_slug: string
  role: EngineRole
  ui_role: UiRole
  capabilities: string[]
  /**
   * Platform authority from the verified claim — a different fact from the
   * workspace role. Only a PLATFORM_OWNER carries the `platform_admin`
   * capability, so a platform administrator is recognisable only here.
   */
  is_platform_admin?: boolean
  is_demo: boolean
}

export type Workspace = {
  id: string
  name: string
  slug: string
  role: string
  is_demo: boolean
}

export type PlatformTemplateOption = {
  key: string
  label: string
  description: string
}

export type PlatformAuditAccountType = {
  key: string
  label: string
  description: string
  platform_role: string
}

/** One row of `platform_settings`; the engine is the only writer. */
export type PlatformSettings = {
  default_workspace_template: string
  uploaded_script_retention_days: number
  audit_view_allowed_account_types: string[]
  version: number
  created_at: string
  updated_at: string
  updated_by_label: string | null
  updated_by_subject: string | null
  updated_by_user_id: string | null
  available_templates: PlatformTemplateOption[]
  audit_account_types: PlatformAuditAccountType[]
  retention_min_days: number
  retention_max_days: number
}

export type RetentionPreview = {
  retention_days: number
  cutoff: string
  scanned_at: string
  eligible_documents: number
  eligible_pages: number
  eligible_bytes: number
  already_purged_documents: number
  protected: { reason: string; documents: number }[]
}

export type RetentionSweep = {
  purged_documents: number
  purged_pages: number
  purged_bytes: number
  failed_documents: number
  skipped_documents: number
  retention_days: number
  cutoff: string
  completed_at: string
}

export type Member = {
  id: string
  subject: string
  email: string | null
  display_name: string | null
  role: EngineRole
  created_at: string
}

export type SchoolClass = {
  id: string
  name: string
  year_group: string | null
  student_count: number
  created_at: string
}

export type Student = {
  id: string
  student_ref: string
  display_name: string | null
  class_id: string | null
  created_at: string
}

export type Invitation = {
  id: string
  email: string
  role: EngineRole
  status: 'PENDING' | 'ACCEPTED' | 'REVOKED'
  expires_at: string
  accepted_at: string | null
  revoked_at: string | null
  note: string | null
  created_at: string
  acceptance_code?: string
}

export type Exam = {
  id: string
  title: string
  board: string | null
  paper_code: string | null
  created_at: string
}

export type Assignment = {
  id: string
  exam_id: string
  blueprint_version_id: string | null
  scheme_version_id: string | null
  name: string
  completion_threshold: number
  review_mode: 'ECONOMY' | 'BALANCED' | 'ACCURACY'
  /** The Classroom class this assignment belongs to; null on legacy rows. */
  classroom_allocation_id: string | null
  course_id: string | null
  class_name: string | null
  created_at: string
  /** Lifecycle. A DRAFT or ARCHIVED assignment accepts no correction job. */
  status: AssignmentStatus
  instructions: string | null
  due_date: string | null
  published_at: string | null
  closed_at: string | null
  archived_at: string | null
  /** Set when the teacher released grades; correction completion is separate. */
  results_released_at: string | null
}

export type AssignmentStatus = 'DRAFT' | 'PUBLISHED' | 'CLOSED' | 'ARCHIVED'

/**
 * Counts read from stored rows. `null` means the engine cannot answer — an
 * assignment with no class has no roster — and is never rendered as a zero.
 */
export type AssignmentMetrics = {
  roster_students: number | null
  submitted: number
  missing: number | null
  corrected: number
  processing: number
  awaiting_review: number
  failed: number
  not_queued: number
}

export type AssignmentMarkSchemeState = {
  scheme_version_id: string | null
  version: number | null
  status: string | null
  criteria_approved_at: string | null
  ready: boolean
  reason: string | null
  problems: string[]
}

export type RemarkPolicy = 'NEW_ONLY' | 'CHANGED' | 'ALL_ELIGIBLE'

export type AssignmentAutomationState = {
  configured: boolean
  event_driven: boolean
  schedule_minutes: number
  /** Which changed inputs may be re-marked without a person asking again. */
  remark_policy: RemarkPolicy
  paused_at: string | null
  paused_by: string | null
  enabled: boolean
  ready: boolean
  next_check_at: string | null
  due_now: boolean
  last_check_at: string | null
  last_check_trigger: string | null
  last_check_outcome: string | null
  last_check_eligible: number | null
  last_check_queued: number | null
  last_check_existing: number | null
}

export type AssignmentPermissions = {
  can_manage: boolean
  can_review: boolean
  can_release_grades: boolean
}

export type AssignmentActivityItem = {
  id: string
  created_at: string
  action: string
  entity_type: string
  entity_id: string
  actor_type: string
  actor_label: string | null
  detail: Record<string, unknown>
}

export type AssignmentActivityPage = {
  items: AssignmentActivityItem[]
  limit: number
  offset: number
  has_more: boolean
}

export type AssignmentSummary = {
  assignment: Assignment
  metrics: AssignmentMetrics
  mark_scheme: AssignmentMarkSchemeState
  automation: AssignmentAutomationState
  warnings: string[]
}

export type AssignmentOverview = AssignmentSummary & {
  permissions: AssignmentPermissions
  latest_activity: AssignmentActivityItem[]
}

export type AssignmentListPage = {
  items: AssignmentSummary[]
  limit: number
  offset: number
  has_more: boolean
}

export type AssignmentSubmissionRow = {
  submission_id: string
  student_ref: string
  submitted_at: string
  status: string
  late: boolean | null
  job_id: string | null
  job_state: JobState | null
  job_attempts: number
  last_attempt_at: string | null
  total_awarded: number | null
  total_max: number | null
  awaiting_review: number
  failure: string | null
}

export type AssignmentSubmissionPage = {
  items: AssignmentSubmissionRow[]
  limit: number
  offset: number
  has_more: boolean
  due_date: string | null
}

export type AssignmentResultRow = {
  submission_id: string
  student_ref: string
  job_id: string
  job_state: JobState
  /** Marks from decided questions only; null when nothing is decided yet. */
  total_awarded: number | null
  /** The assignment's possible marks for this submission. */
  total_max: number
  /** Marks among the decided questions: the only percentage basis. */
  decided_max: number
  percentage: number | null
  decided: number
  undecided: number
  awaiting_review: number
  reviewed: number
  questions: number
  state: AssignmentResultState
}

export type AssignmentResultState =
  | 'FULLY_MARKED'
  | 'PARTIALLY_MARKED'
  | 'AWAITING_REVIEW'
  | 'NOT_SCORED'
  | 'FAILED'

export type AssignmentResults = {
  items: AssignmentResultRow[]
  limit: number
  offset: number
  has_more: boolean
  released_at: string | null
  awaiting_review: number
  failed: number
}

export type AssignmentReconcileReport = {
  outcome: 'OK' | 'SKIPPED' | 'FAILED'
  reason: string | null
  checked_at: string
  eligible: number
  queued: number
  existing: number
  blocked: { submission_id: string; student_ref: string; reason: string }[]
  queued_job_ids: string[]
}

export type AssignmentReviewItem = {
  submission_id: string
  student_ref: string
  job_id: string
  question_id: string
  max_marks: number
  awarded_marks: number
  confidence: number | null
  review_required: boolean
  student_answer: string | null
  working_summary: string | null
  /** Why this decision is withheld, from the decision's own record. */
  reasons: string[]
  /** `HUMAN_REVIEW` or `TECHNICAL_FAILURE`. */
  classification: string | null
  /** The engine's award; not part of any accepted total until resolved. */
  provisional_awarded_marks: number | null
}

export type AssignmentReviewPage = {
  items: AssignmentReviewItem[]
  total: number
}

/**
 * How much of the individual-student report to render. `summary` stops after
 * the overview, `standard` adds the question breakdown, `detailed` adds the
 * student's work and the approved scheme for every question.
 */
export type ReportDetail = 'summary' | 'standard' | 'detailed'

export type Submission = {
  id: string
  assignment_id: string
  student_ref: string
  status: 'REGISTERED' | 'PROCESSING' | 'PROCESSED' | 'FAILED'
  content_hash: string
  created_at: string
}

export type JobState =
  | 'CREATED'
  | 'VALIDATING'
  | 'PROCESSING_DOCUMENTS'
  | 'BUILDING_BLUEPRINT'
  | 'CORRECTING'
  | 'VERIFYING'
  | 'COHORT_PENDING'
  | 'REVIEW_REQUIRED'
  | 'FINALIZING'
  | 'COMPLETED'
  | 'FAILED'
  | 'CANCELLED'
  | 'RETRY_SUSPENDED'

export type Job = {
  id: string
  assignment_id: string
  submission_id: string
  blueprint_version_id: string
  scheme_version_id: string
  state: JobState
  progress: number
  attempts: number
  max_attempts: number
  cancel_requested: boolean
  error_code: string | null
  error_message: string | null
  retryable: boolean | null
  resume_state: string | null
  created_at: string
  updated_at: string
  started_at: string | null
  finished_at: string | null
  record_version: number
  engine_name: string | null
  engine_version: string | null
  /** AUTOMATED_REFUSED means this run is evidence, not the submission's result. */
  result_source: string | null
  recovery_of_job_id: string | null
  requested_engine_name: string | null
  /** How thoroughly the stored decisions were verified; separate from state. */
  verification_status?: string | null
  /** The model the job was assigned to; a fallback may have answered instead. */
  primary_model?: string | null
}

export type JobEvent = {
  id: string
  event_seq: number
  from_state: string | null
  to_state: string
  detail: Record<string, unknown>
  actor: string
  created_at: string
}

export type JobSubmissionContext = {
  id: string
  assignment_id: string
  student_ref: string
  status: Submission['status']
  content_hash: string
  created_at: string
}

export type JobDocumentContext = {
  id: string
  kind: 'STUDENT' | 'MARK_SCHEME' | 'QUESTION_PAPER'
  original_filename: string
  sha256: string
  mime_type: string
  size_bytes: number
  page_count: number
  status: 'UPLOADED' | 'VALIDATED' | 'REJECTED' | 'PROCESSED'
  ordering_status: 'ORDERED' | 'ORDER_SUSPECT' | 'UNVERIFIED'
  mapping_status: 'UNMAPPED' | 'MAPPED' | 'PARTIAL' | 'UNVERIFIED'
  error_code: string | null
  processed_at: string | null
  created_at: string
}

export type JobProviderCall = {
  provider: string
  model: string
  purpose: string
  success: boolean
  http_status: number | null
  latency_ms: number | null
  input_tokens: number | null
  output_tokens: number | null
  error_class: string | null
  provider_message: string | null
  created_at: string
}

export type JobReviewDecision = {
  question_id: string
  requested_reason: string
  mode: string
  outcome: string | null
  decided_by: string | null
  decided_at: string | null
  created_at: string
}

/** One marking attempt for a job, in the order it was made. */
export type JobModelAttempt = {
  model: string
  /** PRIMARY (assignable), SECONDARY (last resort) or UNKNOWN. */
  group: 'PRIMARY' | 'SECONDARY' | 'UNKNOWN'
  /** Masked Aetrix pool reference; never the key. */
  credential_ref: string | null
  role: string | null
  chain_position: number | null
  attempt_index: number | null
  success: boolean
  routing_decision: string | null
  error_category: string | null
  provider_code: string | null
  http_status: number | null
  latency_ms: number | null
  input_tokens: number | null
  output_tokens: number | null
  cost_usd: number | null
  created_at: string
}

/** One durable request allowance: marking and verification are separate. */
export type JobOperationBudget = {
  id: string
  kind: 'MARKING' | 'VERIFICATION'
  operation_number: number
  attempt_number: number
  status: 'OPEN' | 'CLOSED' | 'EXHAUSTED'
  max_requests: number
  reserved_requests: number
  completed_requests: number
  failed_requests: number
  transient_retries_used: number
  remaining_requests: number
  models_attempted: string[]
  pools: string[]
  previous_operation_id: string | null
  opened_at: string
  closed_at: string | null
}

/** Provider requests this job actually made, from the append-only ledger. */
export type JobSpendingBucket = {
  purpose?: string
  model?: string
  requests: number
  successes: number
  failures: number
  input_tokens: number
  output_tokens: number
  latency_ms: number
  last_request_at: string | null
  models?: string[]
}

export type JobSpending = {
  totals: {
    requests: number
    successes: number
    failures: number
    input_tokens: number
    output_tokens: number
    latency_ms: number
  }
  marking_requests: number
  verification_requests: number
  other_requests: number
  by_purpose: JobSpendingBucket[]
  by_model: JobSpendingBucket[]
  pools: { credential_ref: string | null; requests: number; failures: number }[]
}

export type JobDetail = Job & {
  events: JobEvent[]
  submission: JobSubmissionContext | null
  assignment_name: string | null
  documents: JobDocumentContext[]
  provider_call: JobProviderCall | null
  review_decisions: JobReviewDecision[]
  review_reasons: string[]
  model_attempts: JobModelAttempt[]
  /** Marking and verification request totals, counted from the ledger. */
  spending?: JobSpending
  /** The durable per-operation request allowances for this job. */
  operations?: JobOperationBudget[]
  /** The primary model the job was assigned to; a fallback may have answered instead. */
  primary_model: string | null
}

export type BlueprintCriterion = {
  code: string
  marks: number
  description: string
  expected_answer: string | null
  award_when: string | null
  withhold_when: string | null
  source_page: number | null
  source_quote: string | null
}

export type BlueprintQuestion = {
  question_id: string
  label: string | null
  question_text: string | null
  max_marks: number
  answer_type: string | null
  excluded: boolean
  exclusion_reason: string | null
  subquestions: BlueprintQuestion[]
  special_instructions: string[]
  criteria_refs: string[]
  criteria: BlueprintCriterion[]
}

export type BlueprintStructure = {
  paper_code: string | null
  questions: BlueprintQuestion[]
  total_marks: number
  notes: string[]
}

export type Blueprint = {
  id: string
  exam_id: string
  version: number
  status: 'DRAFT' | 'APPROVED' | 'SUPERSEDED'
  structure: BlueprintStructure
  total_marks: number
  content_hash: string
  source: string
  extraction_metadata: Record<string, unknown>
  approved_at: string | null
  approval_reason: string | null
  created_at: string
}

export type SchemeVersion = {
  id: string
  mark_scheme_id: string
  version: number
  status: 'DRAFT' | 'APPROVED' | 'SUPERSEDED'
  source: string
  content_hash: string
  approved_at: string | null
  criteria_blueprint_version_id: string | null
  criteria_blueprint_hash: string | null
  criteria_approved_at: string | null
  criteria_approval_reason: string | null
  created_at: string
}

export type SchemeCriterion = {
  id: string
  question_id: string
  code: string
  marks: number
  ordinal: number
  description: string
  question_text: string | null
  expected_answer: string | null
  award_conditions: string | null
  withhold_conditions: string | null
  source_page: number | null
  source_quote: string | null
  blueprint_version_id: string | null
}

// One extraction request for a long scheme. The engine splits a scheme into
// batches of at most 24 original pages and reads them in parallel; this is the
// per-batch record the review screen shows.
export type ExtractionBatch = {
  number: number
  pages: number[]
  image_only_pages: number[]
  state: string
  attempts: number
  duration_ms: number
  started_at: string | null
  finished_at: string | null
  model: string | null
  pool_id: string | null
  request_id: string | null
  usage_id: string | null
  input_tokens: number | null
  output_tokens: number | null
  prompt_version: number | null
  error_code: string | null
  error: string | null
}

// A durable extraction job. The browser starts one and then polls it: the job
// id, its stage and its batches all live on the engine, so a reload resumes
// showing the same work instead of losing it.
export type ExtractionJobBatch = {
  number: number
  first_page: number
  last_page: number
  pages: number[]
  image_only_pages: number[]
  state: 'PENDING' | 'RUNNING' | 'SUCCEEDED' | 'FAILED'
  attempts: number
  model: string | null
  pool_id: string | null
  provider_request_id: string | null
  usage_id: string | null
  input_tokens: number | null
  output_tokens: number | null
  duration_ms: number | null
  prompt_version: number | null
  prompt_hash: string | null
  validation_status: string | null
  started_at: string | null
  finished_at: string | null
  error_code: string | null
  error: string | null
}

export type ExtractionJobEvent = {
  from_state: string | null
  to_state: string
  detail: Record<string, unknown>
  actor: string
  created_at: string
}

export type ExtractionJob = {
  id: string
  extraction_type: 'BLUEPRINT' | 'CRITERIA'
  state:
    | 'QUEUED'
    | 'VALIDATING'
    | 'PLANNING'
    | 'RUNNING'
    | 'MERGING'
    | 'VALIDATING_RESULT'
    | 'SUCCEEDED'
    | 'FAILED'
    | 'CANCELLED'
    | 'RETRY_WAIT'
  progress: number
  exam_id: string
  scheme_version_id: string
  blueprint_version_id: string | null
  source_document_id: string | null
  source_document_hash: string | null
  fingerprint: string
  prompt_id: string | null
  prompt_version: number | null
  prompt_hash: string | null
  model: string | null
  plan: Record<string, unknown>
  batch_count: number
  completed_batches: number
  attempts: number
  max_attempts: number
  error_code: string | null
  error_message: string | null
  failure_class: string | null
  retryable: boolean | null
  retry_after: string | null
  cancel_requested: boolean
  result_blueprint_version_id: string | null
  result_summary: Record<string, unknown>
  created_at: string
  started_at: string | null
  finished_at: string | null
  updated_at: string | null
}

export type ExtractionJobDetail = ExtractionJob & {
  batches: ExtractionJobBatch[]
  events: ExtractionJobEvent[]
}

export type ExtractionJobAccepted = {
  job: ExtractionJob
  created: boolean
  status: string
}

export type BlueprintReview = {
  draft: Blueprint | null
  approved: Blueprint | null
  differences: {
    draft_version?: number
    approved_version?: number | null
    added?: string[]
    removed?: string[]
    marks_changed?: { question_id: string; approved: number | null; draft: number | null }[]
    total_marks?: { approved: number | null; draft: number | null }
    page_provenance_changed?: boolean
    identical?: boolean
  }
}

export type SchemeCriteriaExtraction = {
  version: SchemeVersion
  criteria: SchemeCriterion[]
  coverage: {
    complete: boolean
    questions: number
    total_expected: number
    total_criteria: number
    problems: string[]
  }
  batches?: ExtractionBatch[]
}

export type SchemeUpload = {
  scheme: { id: string; exam_id: string; title: string; created_at: string }
  version: SchemeVersion
}

export type DocumentPage = {
  id: string
  page_index: number
  width: number | null
  height: number | null
  quality_status: string
  quality_reasons: Record<string, unknown>[]
  ordering_reasons: Record<string, unknown>[]
  printed_page_number: number | null
  rotation_degrees: number
  duplicate_of_page_id: string | null
  text_excerpt: string | null
  checksum: string
}

export type DocumentMeta = {
  id: string
  submission_id: string | null
  exam_id: string | null
  kind: string
  original_filename: string
  mime_type: string
  size_bytes: number
  page_count: number
  status: string
  sha256: string
  validation_errors: Record<string, unknown>[]
  ordering_status: string
  ordering_reasons: Record<string, unknown>[]
  mapping_status: string
  mapping_reasons: Record<string, unknown>[]
  error_code: string | null
  created_at: string
  pages: DocumentPage[]
}

export type CriterionResult = {
  id: string
  code: string
  awarded: boolean
  reason: string | null
  evidence: Record<string, unknown>[]
}

export type Evidence = {
  id: string
  kind: string
  quote: string | null
  page_id: string | null
  bbox: Record<string, unknown> | null
}

export type QuestionResult = {
  id: string
  question_id: string
  max_marks: number
  awarded_marks: number
  status: 'AWARDED' | 'ZERO' | 'UNMARKED' | 'REVIEW_REQUIRED' | 'EXCLUDED'
  student_answer: string | null
  working_summary: string | null
  confidence: number | null
  review_required: boolean
  /** The engine's explicit claim. `null` only on rows written before the column. */
  processing_state: 'MARKED' | 'CONFIRMED_ZERO' | 'UNMARKED' | 'NEEDS_REVIEW' | null
  /** The model's own award, kept when normalisation or a teacher changed the stored one. */
  raw_awarded_marks: number | null
  normalised_awarded_marks: number | null
  normalisation_anomaly: string | null
  scheme_concerns: { code?: string; message?: string }[]
  criteria: CriterionResult[]
  evidence: Evidence[]
  /** Which required checks ran for this question, and how they ended. */
  verification: QuestionVerification | null
  /**
   * This decision's own acceptance outcome. The server computes it once, so the
   * Results tab, the report and the review queue cannot disagree about whether
   * a mark counts. `null` only for a response stored before the field existed.
   */
  acceptance: QuestionAcceptance | null
}

/** One decision's acceptance, as the server classified it. */
export type QuestionAcceptance = {
  classification:
    | 'ACCEPTED'
    | 'HUMAN_REVIEW'
    | 'TECHNICAL_FAILURE'
    | 'NOT_PROCESSED'
    | (string & {})
  /** Why the decision was withheld; empty when it was accepted. */
  reasons: string[]
}

export type VerificationKind =
  | 'MATHEMATICAL'
  | 'INTEGRITY'
  | 'DOUBLE_CHECK'
  | 'TRANSCRIPTION'
  | 'SCHEME_MATHEMATICAL'
  | 'EVIDENCE'
  /** The question solved from its own statement, before any scheme answer. */
  | 'INDEPENDENT_MATH'
  /** The approved scheme's answer audited against that independent solution. */
  | 'SCHEME_AUDIT'
  /** The accuracy rules the scheme states, applied to the written answer. */
  | 'MARKING_POLICY'
  /** A kind this build does not know yet is still displayed, never relabelled. */
  | (string & {})

export type Verification = {
  question_id: string
  kind: VerificationKind
  status: string
  detail: Record<string, unknown>
}

/** The engine's derived verification state for one question. */
export type QuestionVerification = {
  question_id: string
  status:
    | 'FULLY_VERIFIED'
    | 'PARTIALLY_VERIFIED'
    | 'REVIEW_REQUIRED'
    | 'VERIFICATION_FAILED'
    | 'VERIFICATION_NOT_REQUIRED'
    | string
  required: string[]
  verified: string[]
  contradicted: string[]
  unverifiable: string[]
  missing: string[]
  not_applicable: string[]
  reasons: string[]
}

export type ReviewDecision = {
  question_id: string
  requested_reason: string
  outcome: string | null
  first_award: number | null
  second_award: number | null
  decided_by: string | null
  decided_at: string | null
}

export type JobResults = {
  job_id: string
  submission_id: string
  assignment_id: string
  student_ref: string
  job_state: JobState
  /**
   * Verification completeness, independent of `job_state`: a `COMPLETED` paper
   * is normally only `PARTIALLY_VERIFIED` because the expensive checks are
   * sampled.
   */
  verification_status: string | null
  /** `AUTOMATED_REFUSED` means this run is evidence, not the submission's result. */
  result_source: string | null
  /**
   * What the independent second marking stage did: `COMPLETED`, `DISABLED`,
   * `NOT_REQUIRED` (no eligible question or no budget) or `UNAVAILABLE` (no
   * permitted independent model). Distinct from "no verdicts were stored".
   */
  double_check_status?: string | null
  /** A newer run was refused by the result guard and is deliberately not shown. */
  refused_newer_job_id: string | null
  questions: QuestionResult[]
  verifications: Verification[]
  reviews: ReviewDecision[]
  totals: {
    /** Awarded and available marks over *accepted* questions only. */
    awarded: number
    total: number
    questions: number
    decided: number
    undecided: number
    scoreable: number
    complete: boolean
    unanswered: number
    review_required: number
    /** Decisions accepted by the engine, one per question. */
    accepted: number
    /** Decisions waiting for a person. */
    human_review: number
    /** Decisions the engine could not complete; not zero-mark decisions. */
    technical_failure: number
    /** Questions no decision reached at all. */
    not_processed: number
    /** Maximum marks held by decisions awaiting review. */
    withheld_marks: number
    /** Maximum marks held by decisions that failed technically. */
    technical_marks: number
    approved: boolean
    state: string
  }
  /** Set when the whole paper is held; every decision is then unreleasable. */
  paper_hold: string | null
  paper_hold_reason: string | null
  approved_at: string | null
  approved_by: string | null
  record_version: number
}

export type PageMeta = {
  page_index: number
  document_id: string
  quality_status: string
  width: number | null
  height: number | null
}

/* ── Correction preview ──────────────────────────────────────────────────
 * The three stored sources behind one correction. Every field is a record the
 * engine already holds; `null` means the record is absent and the preview says
 * so rather than filling it in.
 */

export type PreviewDocument = {
  id: string
  kind: string
  original_filename: string
  sha256: string
  size_bytes: number
  page_count: number
  ordering_status: string
  ordering_reasons: Record<string, unknown>[]
  mapping_status: string
  mapping_reasons: Record<string, unknown>[]
}

export type PreviewSchemeDocument = {
  document_id: string | null
  original_filename: string | null
  page_count: number
  content_hash_matches: boolean
  exam_document_filename: string | null
  exam_document_size_bytes: number | null
  note: string
}

export type PreviewCriterion = {
  code: string
  ordinal: number
  marks: number
  description: string
  expected_answer: string | null
  required_evidence: string | null
  award_conditions: string | null
  withhold_conditions: string | null
  dependencies: string[]
  alternatives: Record<string, unknown>[]
  source_page: number | null
  source_quote: string | null
}

export type PreviewDecision = {
  code: string
  scheme_ordinal: number | null
  scheme_marks: number | null
  awarded: boolean | null
  awarded_marks: number | null
  reason: string | null
  evidence: string[]
  component_description: string | null
  ambiguous: boolean
  note: string | null
}

export type PreviewVerification = {
  kind: string
  status: string
  detail: Record<string, unknown>
}

export type PreviewArchive = {
  provider_response_id: string
  content_sha256: string
  model: string | null
  finish_reason: string | null
  response_source: string
  created_at: string
}

export type PreviewLocation = {
  page_index: number
  confidence: number
  method: string
  quality_status: string
  width: number | null
  height: number | null
}

export type PreviewQuestion = {
  question_id: string
  label: string
  question_text: string | null
  special_instructions: string[]
  max_marks: number
  awarded_marks: number
  raw_awarded_marks: number | null
  status: string
  processing_state: string
  review_required: boolean
  student_answer: string | null
  working_summary: string | null
  confidence: number | null
  answer_check: string | null
  notes: string | null
  response_source: string | null
  response_sequence: number | null
  prompt_version: string | null
  scheme_criteria: PreviewCriterion[]
  criteria: PreviewDecision[]
  scheme_marks: number
  component_total: number | null
  component_consistent: boolean | null
  location: PreviewLocation | null
  mapping_note: string | null
  verifications: PreviewVerification[]
  review_reasons: string[]
  concerns: { code?: string; message?: string }[]
  archive: PreviewArchive | null
}

export type PreviewPaper = {
  exam_id: string
  exam_title: string
  board: string | null
  paper_code: string | null
  assignment_id: string
  assignment_name: string
  blueprint_version_id: string
  scheme_version_id: string
  blueprint_total_marks: number
  marking_mode: string | null
  engine_name: string | null
  engine_version: string | null
  primary_model: string | null
  secondary_model: string | null
  prompt_version: string | null
  job_state: JobState
  result_source: string | null
  guard_decision: string | null
  guard_reason: string | null
  questions_reviewed: number
  attention: number
  paper_awarded: number
  paper_total: number
  decided_awarded: number
  decided_total: number
  decided: number
  scoreable: number
  undecided: number
  review_required: number
  approved: boolean
  approved_at: string | null
  approved_by: string | null
}

export type PreviewStudent = {
  submission_id: string
  job_id: string
  student_ref: string
  awarded_marks: number
  total_marks: number
  review_required: number
  job_state: string
  result_source: string | null
  current: boolean
}

export type PreviewWarning = { code: string; message: string }

export type CorrectionPreview = {
  job_id: string
  submission_id: string
  student_ref: string
  paper: PreviewPaper
  student_document: PreviewDocument | null
  scheme_document: PreviewSchemeDocument
  students: PreviewStudent[]
  questions: PreviewQuestion[]
  warnings: PreviewWarning[]
}

export type Dashboard = {
  assignments: number
  submissions: number
  jobs_active: number
  awaiting_review: number
  failed_jobs: number
  approved_results: number
  recent_jobs: {
    id: string
    submission_id: string
    student_ref: string | null
    state: JobState
    progress: number
    error_code: string | null
    updated_at: string
  }[]
}

export type InboxItem = {
  id: string
  kind: 'REVIEW_REQUIRED' | 'JOB_FAILED'
  title: string
  detail: string
  created_at: string
  job_id: string
  submission_id: string | null
  read: boolean | null
}

export type ReportRow = {
  assignment_id: string
  name: string
  submissions: number
  jobs_completed: number
  awaiting_review: number
  failed: number
  approved: number
  total_marks: number
  mean_percent: number | null
  state: 'OK' | 'INSUFFICIENT_DATA'
}

export type GradebookCell = {
  assignment_id: string
  submission_id: string | null
  job_id: string | null
  job_state: JobState | null
  awarded: number | null
  total: number
  approved: boolean
  review_required: number
}

export type Gradebook = {
  assignments: {
    id: string
    name: string
    total_marks: number
    approved_jobs: number
    provisional_jobs: number
  }[]
  students: {
    student_ref: string
    cells: GradebookCell[]
    approved_awarded: number
    approved_possible: number
  }[]
  approved_jobs: number
  provisional_jobs: number
  mean_percent: number | null
  state: 'OK' | 'INSUFFICIENT_DATA'
}

export type CohortQuestion = {
  question_id: string
  max_marks: number | null
  max_marks_min: number
  max_marks_max: number
  sample_size: number
  approved_sample: number
  provisional_sample: number
  pending_count: number
  average_marks: number | null
  average_percent: number | null
  median_percent: number | null
  full_marks: number
  zero_marks: number
  partial_marks: number
  struggling_count: number
  struggling_percent: number | null
  distribution: { marks: number; count: number }[]
  state: 'OK' | 'INSUFFICIENT_SAMPLE' | 'NO_RESULTS'
  attention: boolean
}

export type CohortStudent = {
  student_ref: string
  job_id: string
  job_state: JobState
  approved: boolean
  decided: number
  awarded: number
  possible: number
  percentage: number | null
  full_marks: number
  zero_marks: number
  low_question_ids: string[]
  support_flagged: boolean
  evidence: string
}

export type CohortRead = {
  assignment: {
    id: string
    name: string
    class_name: string | null
    course_id: string | null
    scope: 'CLASS' | 'WORKSPACE'
  }
  overview: {
    eligible_submissions: number
    included_students: number
    completed_corrections: number
    pending_corrections: number
    approved_jobs: number
    provisional_jobs: number
    pending_reviews: number
    mean_percent: number | null
    approved_mean_percent: number | null
    questions_requiring_attention: number
    topics_requiring_attention: number | null
    state: 'OK' | 'PROVISIONAL' | 'INSUFFICIENT_DATA'
  }
  questions: CohortQuestion[]
  topics: {
    state: 'unavailable' | 'available'
    reason: string | null
    items: { name: string; sample_size: number; average_percent: number | null }[]
  }
  students: CohortStudent[]
  trends: {
    state: 'OK' | 'INSUFFICIENT_DATA'
    reason: string | null
    points: {
      assignment_id: string
      name: string
      created_at: string
      mean_percent: number | null
      included_students: number
      approved_jobs: number
      state: string
    }[]
    question_changes: {
      question_id: string
      max_marks: number
      previous_assignment_id: string
      previous_percent: number
      current_percent: number
      delta_percent: number
    }[]
  }
  completeness: {
    submissions_total: number
    excluded_submissions: number
    eligible_submissions: number
    with_marked_job: number
    pending_corrections: number
    decided_rows: number
    pending_rows: number
    excluded_rows: number
    approved_jobs: number
    provisional_jobs: number
  }
  rules: Record<string, string>
}

export type AuditEvent = {
  id: string
  /** When the engine wrote the event. */
  created_at: string
  action: string
  entity_type: string
  entity_id: string
  actor_type: string
  actor_id: string | null
  actor_label: string | null
  request_id: string | null
  before_hash: string | null
  after_hash: string | null
  tenant_id: string | null
  tenant_name: string | null
  detail: Record<string, unknown>
}

/** Filters accepted by the audit read endpoints. All are optional. */
export type AuditQuery = {
  action?: string
  entity_type?: string
  entity_id?: string
  actor?: string
  actor_type?: 'USER' | 'SYSTEM' | 'WORKER'
  /** ISO timestamp, inclusive. */
  date_from?: string
  /** ISO timestamp, inclusive. */
  date_to?: string
  /** Id of the last event on the previous page. */
  before?: string | null
  limit?: number
  /** Platform reads only: narrow to one workspace. */
  workspace_id?: string
}

export type AuditEventPage = {
  items: AuditEvent[]
  has_more: boolean
  next_before: string | null
  limit: number
  /** When this page was read; distinct from every event's created_at. */
  retrieved_at: string
}

export type Notification = {
  id: string
  kind:
    | 'REVIEW_REQUIRED'
    | 'JOB_FAILED'
    | 'RESULT_APPROVED'
    | 'INVITATION_PENDING'
  title: string
  detail: string
  created_at: string
  job_id: string | null
  submission_id: string | null
  invitation_id: string | null
  read: boolean | null
}

export type MarkingHistoryRow = {
  job_id: string
  submission_id: string
  assignment_id: string
  assignment_name: string | null
  student_ref: string | null
  state: JobState
  progress: number
  attempts: number
  max_attempts: number
  error_code: string | null
  error_message: string | null
  awarded: number
  total: number
  review_required: number
  approved: boolean
  approved_at: string | null
  approved_by_label: string | null
  updated_at: string
}

export type MarkingHistoryPage = {
  items: MarkingHistoryRow[]
  total: number
  limit: number
  offset: number
}

export type StudentImportIssue = {
  kind: 'SKIPPED' | 'ERROR'
  row: number
  student_ref: string | null
  message: string
}

export type StudentImportResult = {
  total_rows: number
  created: number
  skipped: number
  failed: number
  classes_created: number
  issues: StudentImportIssue[]
  created_refs: string[]
}

/* ── Manual correction progress ─────────────────────────────────────────── */

export type ProgressQuestion = {
  question_id: string
  max_marks: number
  status: string
  processing_state: string | null
  awarded_marks: number | null
  confidence: number | null
  review_required: boolean
  verification_status: string | null
  result_id: string | null
}

export type ProgressStage = {
  stage: string
  outcome: string
  at: string
  prompt_version: string | null
  detail: Record<string, unknown>
}

export type ProgressEvent = {
  seq: number
  from_state: string | null
  state: string
  detail: Record<string, unknown>
  actor: string
  at: string
}

export type JobProgress = {
  job_id: string
  submission_id: string
  assignment_id: string
  state: JobState
  progress: number
  started_at: string | null
  finished_at: string | null
  updated_at: string
  last_updated_at: string
  elapsed_seconds: number | null
  total_questions: number
  completed_questions: number
  processing_questions: number
  review_questions: number
  failed_questions: number
  pending_questions: number
  awarded_marks: number
  available_marks: number
  estimated_remaining_seconds: number | null
  questions: ProgressQuestion[]
  stages: ProgressStage[]
  events: ProgressEvent[]
  documents: {
    id: string
    kind: string
    filename: string
    status: string
    pages: number
    error_code: string | null
  }[]
  error_code: string | null
  error_message: string | null
  retryable: boolean | null
  result_source: string | null
  verification_status: string | null
}

/* ── Workspace messaging ───────────────────────────────────────────────── */

export type MessagingDirectoryUser = {
  id: string
  display_name: string
  email: string | null
  role: EngineRole
}

export type MessagingReply = {
  id: string
  sender_name: string
  body: string
  deleted: boolean
}

export type MessagingMessage = {
  id: string
  conversation_id: string
  sender_id: string
  sender_name: string
  sender_role: EngineRole
  body: string
  created_at: string
  edited_at: string | null
  deleted: boolean
  pinned: boolean
  can_edit: boolean
  can_delete: boolean
  reply_to: MessagingReply | null
}

export type MessagingConversation = {
  id: string
  kind: 'DIRECT' | 'CHANNEL'
  title: string
  topic: string | null
  post_policy: 'EVERYONE' | 'MANAGERS'
  channel_key: string | null
  peer: MessagingDirectoryUser | null
  last_message: string | null
  last_message_at: string | null
  unread_count: number
  member_count: number
  muted: boolean
  can_post: boolean
  can_manage: boolean
  archived: boolean
}

export type MessagingMessagePage = {
  items: MessagingMessage[]
  has_more: boolean
  next_before: string | null
}

export type MessagingSearchHit = {
  message_id: string
  conversation_id: string
  conversation_title: string
  sender_name: string
  body: string
  created_at: string
}

export type MessagingNotification = {
  id: string
  kind: 'DIRECT' | 'MENTION' | 'REPLY' | 'ANNOUNCEMENT'
  conversation_id: string
  conversation_title: string
  message_id: string
  actor_name: string
  preview: string
  created_at: string
  read_at: string | null
}

export type MessagingUnreadCount = {
  unread: number
  read: number
}
