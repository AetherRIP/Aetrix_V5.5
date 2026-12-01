import { expect, test, type Page, type APIRequestContext } from '@playwright/test'
import fs from 'node:fs'
import { stubLegalAcceptance } from './support/legal-acceptance'

/**
 * The reviewer screen against the real engine.
 *
 * Nothing here is stubbed except the legal-acceptance read, a Supabase REST call
 * unrelated to findings. The list, filters, detail, dispositions and conflicts
 * all come from a running engine over a disposable seeded database, and every
 * session is a real HS256 token that engine verifies.
 *
 * Seed the database with `backend/scripts/seed_ui_fixture.py`, then set
 * `FINDINGS_LIVE_SEED` and `LIVE_API`. Without them the suite is skipped, so a
 * normal `playwright test` run does not require a local engine.
 */

const seedPath = process.env.FINDINGS_LIVE_SEED
const API = process.env.LIVE_API ?? 'http://127.0.0.1:8011'
const seed =
  seedPath && fs.existsSync(seedPath)
    ? (JSON.parse(fs.readFileSync(seedPath, 'utf8')) as {
        tenant_id: string
        scheme_version_id: string
        corrected_scheme_version_id: string
        empty_scheme_version_id: string
        other_tenant_id: string
        other_scheme_version_id: string
        finding_ids: string[]
        owner_token: string
        reviewer_token: string
        viewer_token: string
        outsider_token: string
      })
    : null

test.skip(!seed, 'needs a seeded engine (FINDINGS_LIVE_SEED)')

function session(token: string, subject: string) {
  return {
    access_token: token,
    token_type: 'bearer',
    expires_in: 28800,
    expires_at: 4102444800,
    refresh_token: 'live-refresh',
    user: {
      id: '00000000-0000-4000-8000-000000000001',
      aud: 'authenticated',
      role: 'authenticated',
      email: `${subject}@aetrix.test`,
      email_confirmed_at: new Date().toISOString(),
      phone: '',
      confirmed_at: new Date().toISOString(),
      last_sign_in_at: new Date().toISOString(),
      app_metadata: { provider: 'email', tenant_id: seed!.tenant_id },
      user_metadata: { full_name: 'Ana Ruiz' },
      identities: [],
      created_at: new Date().toISOString(),
      updated_at: new Date().toISOString(),
    },
  }
}

async function signIn(page: Page, token: string, subject: string) {
  await page.addInitScript((payload) => {
    window.localStorage.setItem('aetrix:auth', JSON.stringify(payload))
  }, session(token, subject))
  // Only the Supabase legal-acceptance read is answered locally.
  await stubLegalAcceptance(page)
}

function findingUrl(id: string) {
  return `${API}/api/v1/reconciliation-findings/${id}/resolution`
}

function post(api: APIRequestContext, token: string, id: string, data: unknown) {
  return api.post(findingUrl(id), {
    headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
    data,
  })
}

test('a reviewer reads real persisted findings, evidence and history', async ({ page }) => {
  await signIn(page, seed!.owner_token, 'owner-ui-alpha')
  const urls: string[] = []
  page.on('request', (request) => {
    if (request.url().includes('reconciliation-findings')) urls.push(request.url())
  })

  await page.goto(`/schemes/${seed!.scheme_version_id}/findings`)

  await expect(page.getByRole('button', { name: /Q1 · SCHEME_CRITERION_ABSENT/ })).toBeVisible()
  await expect(page.getByRole('button', { name: /Q2 · SCHEME_FOLLOW_THROUGH_MISSING/ })).toBeVisible()
  await expect(page.getByRole('button', { name: /Q6 · SCHEME_CAO_MISSING/ })).toBeVisible()
  await expect(page.getByText('1 blocking')).toBeVisible()
  await expect(page.getByText('6 undecided')).toBeVisible()

  await expect(page.getByRole('heading', { name: /Q1 · SCHEME_CRITERION_ABSENT/ })).toBeVisible()
  await expect(page.getByText('A1 cao x = 5')).toBeVisible()
  await expect(
    page.getByText('No decision has been recorded for this finding yet.'),
  ).toBeVisible()

  await page.getByLabel('Status').selectOption('RESOLVED')
  await expect(page.getByText('No findings match these filters')).toBeVisible()
  expect(urls.some((url) => url.includes('status=RESOLVED'))).toBe(true)
})

test('the empty state is honest for a scheme version with no findings', async ({ page }) => {
  await signIn(page, seed!.owner_token, 'owner-ui-alpha')
  await page.goto(`/schemes/${seed!.empty_scheme_version_id}/findings`)
  await expect(page.getByText('No findings match these filters')).toBeVisible()
})

test('a viewer is refused the evidence entirely', async ({ page }) => {
  await signIn(page, seed!.viewer_token, 'viewer-ui')
  await page.goto(`/schemes/${seed!.scheme_version_id}/findings`)

  await expect(page.getByText('This action requires a reviewer role.')).toBeVisible()
  await expect(page.getByLabel('Disposition')).toHaveCount(0)
  await expect(page.getByRole('button', { name: /Q1/ })).toHaveCount(0)
})

test('a confirmed defect is persisted by the engine and survives a reload', async ({ page }) => {
  await signIn(page, seed!.owner_token, 'owner-ui-alpha')
  await page.goto(`/schemes/${seed!.scheme_version_id}/findings`)
  await expect(page.getByRole('heading', { name: /Q1/ })).toBeVisible()

  await page.getByLabel('Disposition').selectOption('CONFIRMED_DEFECT')
  await page
    .getByLabel('Reason (required)')
    .fill('The scheme really does print a single A1 against two approved rows.')
  await page.getByRole('button', { name: 'Record decision' }).click()

  await expect(
    page.getByRole('status').filter({ hasText: 'The engine recorded the decision' }),
  ).toBeVisible()

  await page.reload()
  await expect(page.getByRole('heading', { name: /Q1/ })).toBeVisible()
  await expect(page.getByText(/Confirmed defect/).first()).toBeVisible()
})

test('an accepted exception leaves the finding at accepted risk', async ({ page }) => {
  await signIn(page, seed!.owner_token, 'owner-ui-alpha')
  await page.goto(`/schemes/${seed!.scheme_version_id}/findings`)
  await page.getByRole('button', { name: /Q3 · SCHEME_ALTERNATIVE_MISSING/ }).click()
  await expect(page.getByRole('heading', { name: /Q3/ })).toBeVisible()

  await page.getByLabel('Disposition').selectOption('ACCEPTED_EXCEPTION')
  await page.getByLabel('Reason (required)').fill('The alternative is covered by the rubric note.')
  await page.getByRole('button', { name: 'Record decision' }).click()

  await expect(
    page.getByRole('status').filter({ hasText: 'The engine recorded the decision' }),
  ).toBeVisible()

  await page.reload()
  await expect(page.getByText(/Accepted exception/).first()).toBeVisible()
})

test('a fixed defect records the correcting scheme version', async ({ page }) => {
  await signIn(page, seed!.owner_token, 'owner-ui-alpha')
  await page.goto(`/schemes/${seed!.scheme_version_id}/findings`)
  await page.getByRole('button', { name: /Q4 · SCHEME_UNIT_MISSING/ }).click()
  await expect(page.getByRole('heading', { name: /Q4/ })).toBeVisible()

  await page.getByLabel('Disposition').selectOption('FIXED_DEFECT')
  // The correcting version is required: without it the button stays disabled.
  await expect(page.getByRole('button', { name: 'Record decision' })).toBeDisabled()
  await page
    .getByLabel('Corrected scheme version id')
    .fill(seed!.corrected_scheme_version_id)
  await page.getByLabel('Reason (required)').fill('Version 2 prints the missing unit.')
  await page.getByRole('button', { name: 'Record decision' }).click()

  await expect(
    page.getByRole('status').filter({ hasText: 'The engine recorded the decision' }),
  ).toBeVisible()

  await page.reload()
  await expect(page.getByText(/Fixed defect/).first()).toBeVisible()
  // A reload selects the first finding, so the corrected one is reopened here.
  await page.getByRole('button', { name: /Q4 · SCHEME_UNIT_MISSING/ }).click()
  await expect(page.getByText(seed!.corrected_scheme_version_id).first()).toBeVisible()
})

test('a reviewer may dismiss a finding but may not grant an exception', async ({ page }) => {
  await signIn(page, seed!.reviewer_token, 'reviewer-ui')
  await page.goto(`/schemes/${seed!.scheme_version_id}/findings`)

  // A reviewer can record a false positive.
  await page.getByRole('button', { name: /Q5 · SCHEME_TOLERANCE_MISSING/ }).click()
  await page.getByLabel('Disposition').selectOption('FALSE_POSITIVE')
  await page.getByLabel('Reason (required)').fill('The tolerance is printed in the rubric header.')
  await page.getByRole('button', { name: 'Record decision' }).click()
  await expect(
    page.getByRole('status').filter({ hasText: 'The engine recorded the decision' }),
  ).toBeVisible()

  // The engine, not the screen, refuses an exception from a reviewer.
  await page.getByRole('button', { name: /Q6 · SCHEME_CAO_MISSING/ }).click()
  await page.getByLabel('Disposition').selectOption('ACCEPTED_EXCEPTION')
  await page.getByLabel('Reason (required)').fill('A reviewer must not grant this.')
  await page.getByRole('button', { name: 'Record decision' }).click()

  await expect(page.locator('[role="status"][data-tone="error"]')).toBeVisible()
  await expect(
    page.getByRole('status').filter({ hasText: 'The engine recorded the decision' }),
  ).toHaveCount(0)
})

test('a stale decision returns 409 and the screen reloads the current state', async ({
  page,
  request,
}) => {
  await signIn(page, seed!.owner_token, 'owner-ui-alpha')
  await page.goto(`/schemes/${seed!.scheme_version_id}/findings`)
  await page.getByRole('button', { name: /Q2 · SCHEME_FOLLOW_THROUGH_MISSING/ }).click()
  await expect(page.getByRole('heading', { name: /Q2/ })).toBeVisible()

  const first = await post(request, seed!.owner_token, seed!.finding_ids[1], {
    disposition: 'FALSE_POSITIVE',
    note: 'Resolved through the API to force a stale view.',
    expected_resolution_status: 'OPEN',
  })
  expect(first.status()).toBe(200)

  await page.getByLabel('Disposition').selectOption('CONFIRMED_DEFECT')
  await page.getByLabel('Reason (required)').fill('The scheme really omits the rule.')
  await page.getByRole('button', { name: 'Record decision' }).click()

  await expect(page.getByText(/changed while you were deciding/)).toBeVisible()
  await expect(page.getByRole('heading', { name: /Q2/ })).toBeVisible()
})

test('another tenant cannot read these findings', async ({ request }) => {
  const response = await request.get(
    `${API}/api/v1/scheme-versions/${seed!.scheme_version_id}/reconciliation-findings`,
    { headers: { Authorization: `Bearer ${seed!.outsider_token}` } },
  )
  // Cross-tenant reads look nonexistent rather than forbidden.
  expect(response.status()).toBe(404)

  const own = await request.get(
    `${API}/api/v1/scheme-versions/${seed!.other_scheme_version_id}/reconciliation-findings`,
    { headers: { Authorization: `Bearer ${seed!.outsider_token}` } },
  )
  expect(own.status()).toBe(200)
  expect(await own.json()).toEqual([])
})
