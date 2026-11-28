/**
 * Build-time configuration for the authenticated application.
 *
 * The Supabase URL and the publishable (anon) key are browser credentials by
 * design: they are shipped in every Supabase client and are constrained by the
 * project's authentication and row security policies. The service-role key is
 * never referenced in this bundle.
 *
 * `VITE_AETRIX_API_URL` is allowed to be absent. When it is absent the
 * application renders an explicit "no data source" state instead of inventing
 * an endpoint. When it is present it must be the engine's public HTTPS origin
 * (compiled at build time, never a production localhost address).
 */

type RawEnv = Record<string, string | undefined>

const raw = import.meta.env as unknown as RawEnv

function read(name: string): string {
  const value = raw[name]
  return typeof value === 'string' ? value.trim() : ''
}

export const env = {
  supabaseUrl: read('VITE_SUPABASE_URL'),
  supabaseAnonKey: read('VITE_SUPABASE_ANON_KEY'),
  apiBaseUrl: read('VITE_AETRIX_API_URL'),
  /**
   * Whether the engine this build points at serves the correction-preview reads.
   *
   * A build-time fact, for the same reason the engine origin is one: a screen
   * must not ask for a route the engine it was built for does not have. The
   * absent case is the default, so forgetting the variable under-claims rather
   * than probing.
   */
  previewEndpoint: read('VITE_PREVIEW_ENDPOINT').toLowerCase() === 'true',
} as const

/** Authentication can only run when both the project URL and browser key exist. */
export const isSupabaseConfigured = Boolean(env.supabaseUrl && env.supabaseAnonKey)

/**
 * Whether this build was made for an engine with open access enabled
 * (``AETRIX_AUTH__OPEN_ACCESS``).
 *
 * This is a build-time hint, not an authority: the engine still decides who is
 * admitted, and the sign-in page falls back to wording that is true under
 * either policy when the build was not told. It mirrors the engine setting
 * without ever letting the browser grant access.
 */
export const isOpenAccessBuild = read('VITE_AETRIX_OPEN_ACCESS').toLowerCase() === 'true'

/** The engine API is optional until it is deployed. */
export const isApiConfigured = Boolean(env.apiBaseUrl)

/**
 * Returned when this build was compiled without an engine origin. It is a
 * different fact from "the endpoint exists but is not deployed yet", and the
 * two must not share one message: an operator reading the fleet screen needs to
 * know whether the problem is the build or the engine.
 */
export const API_NOT_DEPLOYED_REASON =
  'This build was compiled without an engine origin (VITE_AETRIX_API_URL), so there is no public HTTPS deployment yet.'

/** Shown wherever a screen needs an engine endpoint this build does not have. */
export const API_UNAVAILABLE_REASON =
  'The correction engine does not expose this screen’s data yet, so there is nothing to show.'

export const AUTH_UNAVAILABLE_REASON =
  'Supabase authentication is not configured for this build: VITE_SUPABASE_URL and VITE_SUPABASE_ANON_KEY must be present at build time.'
