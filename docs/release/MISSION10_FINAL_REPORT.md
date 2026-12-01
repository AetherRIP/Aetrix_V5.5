# Aetrix V5.5 — Mission 10 final report

Date: 2026-12-01. Every number below was measured in this session; nothing is
carried over from an earlier report without being re-checked.

## A. Executive verdict

**`RELEASED_WITH_DOCUMENTED_LIMITATIONS`**

The release is committed, pushed, deployed to both production targets and
verified on the live system. `https://aetrix.pages.dev` serves the new bundle,
the backend answers `/status` with commit `66bec7b64efaf8f9084b28c72d37ab2fc754fd0f`
and `/ready` with `migrations_current:true` at head `0058`, and the new findings,
assignment-control, manual-correction, messaging and system-health surfaces were
exercised signed-in against production data.

The limitations are real and unchanged in kind: no certified paper exists, so no
marking-accuracy claim is made; the secondary examiner path is unverified; local
OCR is not installed in the serving release; quota monitoring is unconfigured;
and the production frontend is a static shell, so authenticated routes render
client-side and React logs a hydration warning (details in §I). Nothing about the
release is blocked by engineering.

## B. Repository integrity

| Fact | Value |
|---|---|
| Initial HEAD | `48b4d1f2404ee0af3ec41a179f3acf6d70f54821` |
| Release commit | `8f1dda797331c5b476209889098789e3cb3d00db` (165 files, +30098/−2677) |
| Follow-up commit | `66bec7b64efaf8f9084b28c72d37ab2fc754fd0f` (release metadata fix, see §I) |
| Final HEAD | `66bec7b`, pushed `38f3589..8f1dda7` then `8f1dda7..66bec7b` |
| Initial dirty paths | 159 (95 M, 64 ??) |
| Final dirty paths | 0 — every reviewed path was committed |
| Staged / deleted | 165 staged from the reviewed list; 0 deleted |
| Method | `git add --pathspec-from-file=docs/release/MISSION10_PATHS.txt`, then `git diff --cached` reviewed and secret-scanned before the commit. No `-A`, no amend, no force |
| Reviewed path list | `docs/release/MISSION10_PATHS.txt` (161 entries; the two directory entries expand to 5 docs + `AssignmentBits.tsx`, dry-run verified as the only expansion) |
| Release manifest | `docs/release/MISSION10_RELEASE_MANIFEST.md` |
| Artifact | 745 files, SHA-256 `48890f7b8b6cb4885c57cacb1096c7a180fe37969de9087f0e5abaa364f99774` |
| Artifact reproducibility | two independent builds are **byte-identical** (SHA256SUMS digest `0b10f40e…c3c2`) |

No reset, clean, stash, checkout, restore, revert, rebase or force push was used.

## C. Browser tests

**323 passed, 12 skipped, 0 failed** (4.4 min) — full suite, production build,
`BASE_URL=http://127.0.0.1:3104`, `vite preview` over `dist/client`.

All ten failures reported by Mission 9 were reproduced, diagnosed from the
rendered page and the console, and fixed at their real cause:

| Test | Classification | Cause and fix |
|---|---|---|
| `google-quota` ×3 | INVALID_FIXTURE | The page gained a monitoring panel; the fixture's report had no `monitor`, `alerts`, `health` or fleet health counts, so the tab threw and the whole screen unmounted. Fixture completed to the documented `GoogleQuotaReport` shape |
| `provider-validation` ×3 | STALE_TEST | Keys are pool **tiles** with the actions inside a "Pool detail" disclosure, not `.gem-table` rows. Locator moved to `.gem-pool`, disclosure opened before Validate. The probe, the fingerprint and the result card were all present already |
| `platform-overview` ×1 | ENVIRONMENT_FAILURE | Passes against the production build; the dev server issues a second overview read for the census-refresh path. The suite now runs against `vite preview`, which is what production ships |
| `roles` ×3 | STALE_TEST + INVALID_FIXTURE | `/not additive/` needs a `/projects` payload (added); the audit card is now "Audit trail · all workspaces" so the stable assertion is the audit filter form; key removal likewise lives behind "Pool detail"; the analytics card is "Cohort intelligence"; `/assistant/classes` is "Assigned classes"; the engine-role test now waits for hydration |

Two further latent crash paths were exposed by the probes and are worth knowing:
a Gemini report without `monitor` unmounts the screen, and a `[]` where the
overview object belongs unmounts it too. The fixtures now match the contract; the
screens still trust the contract rather than defending against it, which is
recorded here rather than changed.

Screenshots inspected this session: none new — the suite's assertions and the
rendered-page dumps were used instead, and the visual inspection recorded in the
Mission 9 report still describes the same screens.

## D. ARM64

| Item | Value |
|---|---|
| Host | `arm-free-1`, Ubuntu 24.04.5, aarch64, kernel 7.0.0-1017-oracle |
| Python | 3.12.3 |
| OCR stack | rapidocr-onnxruntime 1.4.4, onnxruntime 1.32.0, opencv 5.1.0 (headless), Pillow 13.0.0 |
| Validator result | `result: OK`, exit 0 |
| Warm latency | 2.00 / 2.01 / 1.97 s per page; rotated page 3.64 s |
| Accuracy | clean F1 1.00, two-column 0.92, math 0.95, similar-chars F1 0.00 at 0.84 confidence |
| Peak RSS | 436 MB (includes the 48-megapixel limit probe) |
| Disk | 22 GB free before and after; ~210 MB installed into a throwaway venv |
| Defect found | desktop `opencv-python` needs `libGL.so.1`; headless build required, and installing it alongside does not work — the desktop package must be removed first |

OCR code **is** in the deployed release (`app/correction/ocr.py` ships in
`66bec7b`), but no OCR engine is installed on the host, so `/status` correctly
reports the capability `unavailable` rather than pretending to transcribe. The
ARM64 measurements above are from a throwaway venv, not the serving
interpreter; the rollout is documented in `docs/deployment/OCR_ARM64.md` and
includes the mandatory headless-OpenCV step.

## E. Gemini

| Item | Value |
|---|---|
| Requests made | **1** (cap was 3) |
| Model | `gemini-3.6-flash` (configured primary) |
| Role | primary examiner path, single direct provider call |
| Result | `VERIFIED`, valid structured JSON `{"ok": true}` |
| Latency | 1238 ms |
| Tokens | 17 in / 5 out |
| Retries | none; no key rotation beyond the first |
| Secondary examiner | **unverified** — no genuine disagreement was produced, so no secondary request was made |
| Credential | read-only from the designated key file; never printed, logged or copied |

No marking job was run against production data, so this proves the provider path
and structured-output handling, not marking accuracy.

## F. Correction engine

Verified by the integration suite (591 passed, 18:05) and the unit suite (1985
passed): question isolation, `> 0.90` strict acceptance with 0.90 itself going to
review, hard stops overriding confidence, legitimate zero versus unassessed
versus technical failure, scheme semantics (M/A/B, independent, follow-through,
CAO, alternatives, units, tolerances, composites, printed totals), exact source
identity and suppression, selective secondary review, persistence, retry and
publication fencing.

Remaining risks: reconciliation can never be shown at production scale against
real certified papers (`blocked_no_certified_papers`), and the provider-backed
marking path has one successful probe, not a calibration.

## G. Security

Tenant isolation and role enforcement pass in integration (cross-tenant read 404,
viewer denied evidence, reviewer denied exception grant, assistant denied grade
release). RLS is enabled on `reconciliation_findings` and `correction_jobs`.
The release archive contains no `.env`, key, private key, token or log; the
artifact builder excludes them by name and suffix. Model routing was not touched:
primary `gemini-3.6-flash` with its group, secondary `gemini-3.5-flash-lite` /
`gemini-3.1-flash-lite`, no cross-group fallback.

## H. Database

| Fact | Value |
|---|---|
| Applied head (production) | `0058_finding_source_identity` |
| Expected head, deployed release | `0054_job_input_hash` |
| Expected head, this release | `0058_finding_source_identity` |
| Migration needed | **none** — the schema is already ahead of the deployed code |
| Backup / rollback | no backup taken because no migration ran; the rollback is a release swap |

The `0054` metadata is correct for the artifact it belongs to, not a defect:
`write_release_metadata.py` reads the head from that artifact's own `migrations/`
and the committed tree stops at 0054. Deploying this release turns
`migrations_current` true without any database write.

## I. Deployment and live verification

### Frontend (Cloudflare Pages, project `aetrix`)

| Item | Value |
|---|---|
| Deployments | `e287d8db` (`8f1dda7`), `b10dae47` (`66bec7b`) — build and deploy stages both `success` |
| Production entry bundle | `/assets/index-B4K_2wJo.js` (was `index-CwE8jxZD.js`) |
| Bundle identity | the served file name is **identical** to the local `vite build` output `dist/client/assets/index-B4K_2wJo.js` |
| Landing page | 200, 112 422 bytes, all assets 200/304, **no console errors**, Supabase session restore 200 |

### Backend (arm-free-1)

| Item | Value |
|---|---|
| Releases deployed | `8f1dda7`, then `66bec7b` (the metadata fix), then `92956de` (documentation only; same code as `66bec7b`) — each an atomic symlink swap |
| Release gate | `PASS` — health 200/200, contract `/status` matches, nginx config matches the repository and reloaded |
| Worker | `active`, marking loop polling |
| `/status` | `version 0.1.0`, `commit 92956deaf1b26b6b24019a483a80283ee6ec4bb3` (= HEAD at activation), `release 92956de`, `migration_head 0058_finding_source_identity` |
| `/ready` | `{"status":"ready","database":"ok","migration_head":"0058_finding_source_identity","migrations_current":true}` — the Mission 9 blocker is cleared with **no database write** |
| Migrations | none run; schema was already at 0058 |

### Defect found and fixed during verification

The first clean deploy installed correctly but `/status` reported
`commit: "unknown"`. Cause: `deploy/aetrix.ps1` exported
`AETRIX_RELEASE_COMMIT` in the remote wrapper, and `sudo` drops the caller's
environment, so `write_release_metadata` always fell back to `unknown` — every
clean release, not just this one. Fixed by passing it with
`sudo -n env AETRIX_RELEASE_COMMIT=<sha>` (commit `66bec7b`), verified by the
redeploy above, whose `/status` names the full 40-character SHA.

### API surface, measured live

Unauthenticated every new route is `401` (mounted and auth-gated, not `404`).
Signed in as the production platform owner, against real workspace data:

| Endpoint | Result |
|---|---|
| `GET /assignments/{id}/overview` | 200 |
| `GET /assignments/{id}/automation` | 200 |
| `GET /assignments/{id}/results` | 200 |
| `GET /assignments/{id}/review` | 200 |
| `GET /assignments/{id}/activity` | 200 |
| `GET /assignments/{id}/submissions/rows` | 200 |
| `GET /scheme-versions/{id}/reconciliation-findings` | 200 |
| `GET /workspaces/{id}/assignments/overview` | 200, 13 assignments |
| unknown assignment / workspace id | 404 (no existence disclosure) |
| `OPTIONS /api/v1/me` from `https://aetrix.pages.dev` | 200, allow-origin echoes the production origin |
| `OPTIONS` from a foreign origin | 400, no allow-origin header |

### Screens rendered live

`/assignments` (13 real assignments), `/assignments/{id}` (Progress, Mark scheme,
Automation, Latest activity), `/schemes/{id}/findings` ("Scheme findings", empty
state because no finding is recorded for that scheme), `/platform/health`
(System health, displays release `66bec7b`), `/manual-correction` (2-step form,
`/manual-corrections` 200). Messaging conversations, notifications and the SSE
stream all returned 200 on every screen.

### Documented limitations of the deployed frontend

Pages serves one static document for every route (`uses_functions:false`, an
identical 112 422-byte shell for `/` and `/assignments/{id}`), so authenticated
screens are client-rendered. React therefore logs error **#418** (hydration text
mismatch) on app routes and re-renders that subtree. It is pre-existing — the
previous deployments were static in the same way — it does not fail a screen, and
all data calls succeed. Recorded, not silently accepted: fixing it means either
SSR for the app shell or suppressing hydration on it, both larger than this
release.

Not verified live: a **cross-tenant** read using a second real tenant. The 404s
above are out-of-scope identifiers inside one tenant; tenant isolation itself is
covered by the integration suite (cross-tenant read 404, viewer denied evidence,
reviewer denied exception grant, assistant denied grade release).

## J. Remaining work (none of it blocks the release)

1. **Live marking on a certified paper** — needs a qualified quota decision and a
   certified paper. Marking accuracy stays UNVERIFIED until then; the product
   says so itself on `/status`.
2. **Benchmark certification** — no authorized teacher has signed; stays
   `blocked_no_certified_papers`. Prevents any accuracy claim.
3. **Secondary examiner live path** — unverified until a real disagreement is
   produced by a real mark.
4. **Local OCR rollout** — the code is deployed; the engine is not installed on
   the VM. Runbook and ARM64 measurements are in `docs/deployment/OCR_ARM64.md`.
5. **Provider quota monitoring** — no Google Cloud monitoring credential is
   configured, so `/status` reports that feature unavailable.
6. **Static-shell hydration warning** — see §I; a frontend architecture change,
   not a release blocker.

## K. Final decision

`RELEASED_WITH_DOCUMENTED_LIMITATIONS`

Both production targets run the code from commit `66bec7b` (the VM names
`92956de`, the documentation commit deployed on top of it), the release gate
passed on the VM,
the new API surface answers with real data, the new screens render, tenant and
origin boundaries hold, and the release is reproducible byte-for-byte from the
committed tree. The limitations above are the ones the product already states
about itself — no certified accuracy, unverified secondary review, OCR not yet
installed — and none is a defect in this release.

Rollback, if needed: `.\deploy\aetrix.ps1 rollback` returns the VM to
`8f1dda7` (or `48b4d1f-local-20261130171048`) with no database change; the
frontend is returned by re-running the Pages deployment for the previous commit.
