import { expect, test } from './support/fixtures'
import type { Page } from '@playwright/test'

/**
 * The manual-correction intake is a long request: the engine reads the scheme,
 * transcribes its mark points and checks them before it answers. This spec pins
 * the two things the page owes the person waiting on it — a clock that visibly
 * moves while the request is open, and an error that distinguishes a provider
 * refusal (which keeps the work already stored and can be resumed) from an
 * application failure.
 *
 * Uploads are intercepted, so no provider quota is spent and no real job exists.
 */

async function signIn(page: Page) {
  await page.addInitScript((value) => {
    window.localStorage.setItem('aetrix:auth', JSON.stringify(value))
  }, {
    access_token: 'test-access-token',
    token_type: 'bearer',
    expires_in: 3600,
    expires_at: 4102444800,
    refresh_token: 'test-refresh-token',
    user: {
      id: '00000000-0000-4000-8000-000000000001',
      aud: 'authenticated',
      role: 'authenticated',
      email: 'owner@aetrix.test',
      email_confirmed_at: '2026-11-01T00:00:00Z',
      app_metadata: { provider: 'google', aetrix_role: 'owner' },
      user_metadata: { full_name: 'Rudro Pratihar' },
      identities: [],
    },
  })
}

type IntakeAnswer =
  | { kind: 'slow'; delayMs: number }
  | { kind: 'provider'; delayMs: number }

async function open(page: Page, answer: IntakeAnswer) {
  await signIn(page)

  await page.route('**/auth/v1/**', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        access_token: 'test-access-token',
        token_type: 'bearer',
        expires_in: 3600,
        expires_at: 4102444800,
        refresh_token: 'test-refresh-token',
        user: {
          id: '00000000-0000-4000-8000-000000000001',
          aud: 'authenticated',
          role: 'authenticated',
          email: 'owner@aetrix.test',
          email_confirmed_at: '2026-11-01T00:00:00Z',
          app_metadata: { provider: 'google', aetrix_role: 'owner' },
          user_metadata: {},
          identities: [],
        },
      }),
    }),
  )

  await page.route('**/api/v1/**', async (route) => {
    const request = route.request()
    const url = request.url()
    const json = (body: unknown, status = 200) =>
      route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })

    if (/\/api\/v1\/me(\?|$)/.test(url)) {
      return json({
        user_id: '00000000-0000-4000-8000-000000000001',
        subject: '00000000-0000-4000-8000-000000000001',
        email: 'owner@aetrix.test',
        display_name: 'Rudro Pratihar',
        tenant_id: '11111111-1111-4111-8111-111111111111',
        workspace_name: 'Development workspace',
        workspace_slug: 'dev',
        role: 'PLATFORM_OWNER',
        ui_role: 'owner',
        capabilities: ['platform_admin', 'review'],
        is_platform_admin: true,
        is_demo: false,
      })
    }
    if (url.includes('/api/v1/manual-corrections') && request.method() === 'POST') {
      await new Promise((resolve) => setTimeout(resolve, answer.delayMs))
      if (answer.kind === 'provider') {
        return json(
          {
            error: {
              code: 'PROVIDER_UNAVAILABLE',
              message:
                'The provider call cannot be completed: the request or response was rejected and no further attempt can help.',
              details: { resumable: true },
            },
          },
          503,
        )
      }
      return json(
        {
          id: 'aaaaaaaa-0000-4000-8000-aaaaaaaaaaaa',
          state: 'CREATED',
          progress: 0,
          created_at: '2026-11-26T10:00:00Z',
          submission_id: 'bbbbbbbb-0000-4000-8000-bbbbbbbbbbbb',
        },
        201,
      )
    }
    if (url.includes('/api/v1/manual-corrections')) return json([])
    return json([])
  })

  await page.goto('/manual-correction', { waitUntil: 'load' })
  await page.locator('#mc-student').setInputFiles({
    name: 'Ch2L3 - Simplifying Expressions.pdf',
    mimeType: 'application/pdf',
    buffer: Buffer.from('%PDF-1.4 student work'),
  })
  await page.locator('#mc-scheme').setInputFiles({
    name: 'Ch2L3MS- Simplifying Expressions.pdf',
    mimeType: 'application/pdf',
    buffer: Buffer.from('%PDF-1.4 mark scheme'),
  })
  await page.getByLabel('Student reference').fill('Script A')
}

test.describe('manual correction intake', () => {
  test('the submit button shows elapsed time while the request is open', async ({ page }) => {
    await open(page, { kind: 'slow', delayMs: 4000 })

    const button = page.getByRole('button', { name: /Start real correction/ })
    await button.click()

    const busy = page.getByRole('button', { name: /Preparing scheme and starting…/ })
    await expect(busy).toBeVisible()
    // 00:00 is the first second; the clock must actually advance.
    await expect(busy).toHaveText(/00:0[1-9]/, { timeout: 10_000 })
    await expect(page.getByText('keep this tab open', { exact: false })).toBeVisible()

    await expect(page.getByText(/is stored/, { exact: false })).toBeVisible({ timeout: 20_000 })
  })

  test('a provider refusal says the stored stages can be resumed', async ({ page }) => {
    await open(page, { kind: 'provider', delayMs: 200 })

    await page.getByRole('button', { name: /Start real correction/ }).click()

    const notice = page.getByRole('alert')
    await expect(notice).toContainText('continues from the stage that failed', { timeout: 10_000 })
    await expect(notice).toContainText('reused')
    // The button is usable again, so the person can resume immediately.
    await expect(page.getByRole('button', { name: /Start real correction/ })).toBeEnabled()
  })
})
