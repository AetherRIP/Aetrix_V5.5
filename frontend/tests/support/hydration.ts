import type { Page } from '@playwright/test'

/**
 * Waits until React has hydrated the page.
 *
 * The document is served as pre-rendered HTML, so `page.goto(..., 'load')`
 * resolves while controls are still inert. A click issued then is swallowed by
 * the browser, and the assertion that follows fails on a page the app never
 * received the interaction for. The root shell sets `data-hydrated` in an
 * effect, which is the one signal that handlers are attached.
 */
export async function waitForHydration(page: Page): Promise<void> {
  await page.waitForFunction(
    () => document.documentElement.dataset.hydrated === 'true',
    undefined,
    { timeout: 30_000 },
  )
}
