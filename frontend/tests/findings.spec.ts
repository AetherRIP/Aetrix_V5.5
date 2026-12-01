import { expect, test, type Page } from '@playwright/test'
import { stubLegalAcceptance } from './support/legal-acceptance'

/**
 * The reviewer findings screen, in a real browser.
 *
 * The engine is stubbed at the network boundary — the same way the layout suite
 * seeds a role — so this verifies the screen's own behaviour: the list, the
 * filters it sends, the evidence it renders, the resolution it submits, the 409
 * conflict it reports, and the read-only path for a role without `review`.
 * It does not prove the engine's answers; the backend suites do that.
 */

const SCHEME = '00000000-0000-4000-8000-0000000000aa'
const TENANT = '00000000-0000-4000-8000-0000000000bb'

const LIST = [
  {
    id: '00000000-0000-4000-8000-0000000000c1',
    scheme_version_id: SCHEME,
    blueprint_version_id: TENANT,
    first_job_id: null,
    last_job_id: null,
    subject: '1',
    question_id: '1',
    code: 'SCHEME_CRITERION_ABSENT',
    scope: 'QUESTION',
    severity: 'BLOCKING',
    blocking: true,
    message: 'The approved criteria record 2 A1 mark points for question 1, but the scheme prints 1.',
    action: 'Compare the printed mark point with the approved criterion.',
    pages: [1],
    detail: {
      outcome: 'CONFIRMED_DISCREPANCY',
      criterion: 'A1',
      printed: 1,
      approved: 2,
      source_quotes: ['A1 cao x = 5'],
    },
    alignment_confidence: null,
    observed_count: 1,
    resolution_status: 'OPEN',
    disposition: null,
    suppression_key: null,
    corrected_scheme_version_id: null,
    resolved_by: null,
    resolved_at: null,
    resolution_note: null,
    created_at: '2026-11-30T10:00:00Z',
    updated_at: '2026-11-30T10:00:00Z',
  },
  {
    id: '00000000-0000-4000-8000-0000000000c2',
    scheme_version_id: SCHEME,
    blueprint_version_id: TENANT,
    first_job_id: null,
    last_job_id: null,
    subject: '2',
    question_id: '2',
    code: 'SCHEME_FOLLOW_THROUGH_MISSING',
    scope: 'QUESTION',
    severity: 'WARNING',
    blocking: false,
    message: 'The scheme marks A1 as follow-through for question 2, but the approved row states no rule.',
    action: null,
    pages: [1],
    detail: { outcome: 'POSSIBLE_DISCREPANCY', criterion: 'A1' },
    alignment_confidence: null,
    observed_count: 1,
    resolution_status: 'OPEN',
    disposition: null,
    suppression_key: null,
    corrected_scheme_version_id: null,
    resolved_by: null,
    resolved_at: null,
    resolution_note: null,
    created_at: '2026-11-30T10:05:00Z',
    updated_at: '2026-11-30T10:05:00Z',
  },
]

const HISTORY = [
  {
    action: 'reconciliation.finding.opened',
    actor_type: 'system',
    actor_id: null,
    detail: {},
    created_at: '2026-11-30T10:00:00Z',
  },
]

function detailOf(finding: (typeof LIST)[number], overrides: Record<string, unknown> = {}) {
  return { ...finding, history: HISTORY, ...overrides }
}

function session(role: string) {
  const now = Math.floor(Date.now() / 1000)
  return {
    access_token: 'test-access-token',
    token_type: 'bearer',
    expires_in: 3600,
    expires_at: 4102444800,
    refresh_token: 'test-refresh-token',
    user: {
      id: '00000000-0000-4000-8000-000000000001',
      aud: 'authenticated',
      role: 'authenticated',
      email: role === 'assistant' ? 'ana@aetrix.test' : 'teacher@aetrix.test',
      email_confirmed_at: new Date(now * 1000).toISOString(),
      phone: '',
      confirmed_at: new Date(now * 1000).toISOString(),
      last_sign_in_at: new Date(now * 1000).toISOString(),
      app_metadata: { provider: 'google', aetrix_role: role },
      user_metadata: { full_name: 'Ana Ruiz', name: 'Ana Ruiz' },
      identities: [],
      created_at: new Date(now * 1000).toISOString(),
      updated_at: new Date(now * 1000).toISOString(),
    },
  }
}

async function seed(
  page: Page,
  options: { capabilities: string[]; role?: string },
) {
  const { capabilities, role = 'supervisor' } = options
  await page.addInitScript((payload) => {
    window.localStorage.setItem('aetrix:auth', JSON.stringify(payload))
  }, session(role))
  await stubLegalAcceptance(page)
  await page.route('**/api/v1/me', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        user_id: '00000000-0000-4000-8000-000000000001',
        subject: 'auth0|teacher',
        email: 'teacher@aetrix.test',
        display_name: 'Ana Ruiz',
        tenant_id: TENANT,
        workspace_name: 'Test workspace',
        workspace_slug: 'test-workspace',
        role: 'TEACHER',
        ui_role: role,
        capabilities,
        is_demo: false,
      }),
    }),
  )
}

test('the findings list, its filters and its evidence render from the engine', async ({
  page,
}) => {
  await seed(page, { capabilities: ['review', 'approve'] })

  const requested: string[] = []
  await page.route('**/reconciliation-findings/*/resolution', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(detailOf(LIST[0])),
    }),
  )
  await page.route('**/reconciliation-findings/*', (route) => {
    const url = route.request().url()
    const id = url.split('/reconciliation-findings/')[1]?.split('?')[0]
    const found = LIST.find((item) => item.id === id) ?? LIST[0]
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(detailOf(found)),
    })
  })
  await page.route('**/scheme-versions/*/reconciliation-findings*', (route) => {
    requested.push(route.request().url())
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(LIST),
    })
  })

  await page.goto(`/schemes/${SCHEME}/findings`)

  await expect(page.getByRole('button', { name: /Q1 · SCHEME_CRITERION_ABSENT/ })).toBeVisible()
  await expect(page.getByRole('button', { name: /Q2 · SCHEME_FOLLOW_THROUGH_MISSING/ })).toBeVisible()
  await expect(page.getByText('1 blocking')).toBeVisible()
  await expect(page.getByText('2 undecided')).toBeVisible()

  // The first finding is selected, and its compared evidence is shown.
  await expect(page.getByRole('heading', { name: /Q1 · SCHEME_CRITERION_ABSENT/ })).toBeVisible()
  await expect(page.getByText('A1 cao x = 5')).toBeVisible()
  await expect(page.getByText('reconciliation.finding.opened')).toBeVisible()

  // Filtering asks the engine for the filtered set, not a client-side guess.
  await page.getByLabel('Status').selectOption('OPEN')
  await expect
    .poll(() => requested.some((url) => url.includes('status=OPEN')))
    .toBe(true)

  await page.getByLabel('Blocking only').check()
  await expect
    .poll(() => requested.some((url) => url.includes('blocking=true')))
    .toBe(true)

  // A different finding brings its own evidence.
  await page.getByRole('button', { name: /Q2 · SCHEME_FOLLOW_THROUGH_MISSING/ }).click()
  await expect(
    page.getByRole('heading', { name: /Q2 · SCHEME_FOLLOW_THROUGH_MISSING/ }),
  ).toBeVisible()

  // Optional evidence capture; the default run writes nothing into the repo.
  const shot = process.env.FINDINGS_SHOT
  if (shot) await page.screenshot({ path: shot, fullPage: true })
})

test('a reviewer records a disposition and the engine confirms it', async ({ page }) => {
  await seed(page, { capabilities: ['review', 'approve'] })

  let submitted: Record<string, unknown> | null = null
  await page.route('**/scheme-versions/*/reconciliation-findings*', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(LIST),
    }),
  )
  await page.route('**/reconciliation-findings/*/resolution', async (route) => {
    submitted = route.request().postDataJSON() as Record<string, unknown>
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(
        detailOf(LIST[0], {
          disposition: 'FALSE_POSITIVE',
          resolution_status: 'RESOLVED',
          resolution_note: 'The scheme prints the answer in the table header.',
        }),
      ),
    })
  })
  await page.route('**/reconciliation-findings/*', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(detailOf(LIST[0])),
    }),
  )

  await page.goto(`/schemes/${SCHEME}/findings`)
  await expect(page.getByRole('heading', { name: /Q1/ })).toBeVisible()

  await page.getByLabel('Disposition').selectOption('FALSE_POSITIVE')
  await page.getByLabel('Reason (required)').fill('The scheme prints the answer in the table header.')
  await page.getByRole('button', { name: 'Record decision' }).click()

  await expect(page.getByRole('status').filter({ hasText: 'The engine recorded the decision' })).toBeVisible()
  expect(submitted).toMatchObject({
    disposition: 'FALSE_POSITIVE',
    note: 'The scheme prints the answer in the table header.',
    expected_resolution_status: 'OPEN',
    corrected_scheme_version_id: null,
  })
})

test('a conflicting decision is reported, not treated as success', async ({ page }) => {
  await seed(page, { capabilities: ['review'] })

  await page.route('**/scheme-versions/*/reconciliation-findings*', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(LIST),
    }),
  )
  await page.route('**/reconciliation-findings/*/resolution', (route) =>
    route.fulfill({
      status: 409,
      contentType: 'application/json',
      body: JSON.stringify({
        detail: 'The finding changed since it was read.',
        error: { code: 'CONFLICT', message: 'The finding changed since it was read.' },
      }),
    }),
  )
  await page.route('**/reconciliation-findings/*', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(detailOf(LIST[0])),
    }),
  )

  await page.goto(`/schemes/${SCHEME}/findings`)
  await page.getByLabel('Disposition').selectOption('CONFIRMED_DEFECT')
  await page.getByLabel('Reason (required)').fill('The scheme really does print two A1 points.')
  await page.getByRole('button', { name: 'Record decision' }).click()

  await expect(page.getByText(/changed while you were deciding/)).toBeVisible()
  await expect(page.getByText(/engine recorded the decision/)).toHaveCount(0)
})

test('a role without review authority can read but not decide', async ({ page }) => {
  await seed(page, { capabilities: [], role: 'assistant' })

  await page.route('**/scheme-versions/*/reconciliation-findings*', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(LIST),
    }),
  )
  await page.route('**/reconciliation-findings/*', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(detailOf(LIST[0])),
    }),
  )

  await page.goto(`/schemes/${SCHEME}/findings`)
  await expect(page.getByRole('heading', { name: /Q1/ })).toBeVisible()
  await expect(
    page.getByText(/Your role can read this finding but cannot decide it/),
  ).toBeVisible()
  await expect(page.getByLabel('Disposition')).toHaveCount(0)
})
