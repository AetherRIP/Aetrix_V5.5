# Aetrix V5.5 — Mission 10 final report

Date: 2026-12-01. Every number below was measured in this session; nothing is
carried over from an earlier report without being re-checked.

## A. Executive verdict

**`ENGINEERING_COMPLETE_RELEASE_BLOCKED`**

Engineering is finished and verified on the real components: the full browser
suite passes, the ARM64 host is reachable and its OCR engine is validated there,
one real Gemini request succeeded, the schema and the release agree at 0058, and
the release artifact is byte-reproducible. What remains is not engineering: three
consequential production operations (commit, deploy, post-deploy verification)
that the mission's own approval table reserves for explicit authorization, and a
human-certified paper for benchmark truth.

## B. Repository integrity

| Fact | Value |
|---|---|
| Initial HEAD | `48b4d1f2404ee0af3ec41a179f3acf6d70f54821` |
| Final HEAD | unchanged (nothing committed) |
| Initial dirty paths | 159 (95 M, 64 ??) |
| Final dirty paths | 161 (95 M, 66 ??) — the two additions are `docs/release/MISSION10_BASELINE.md`, `MISSION10_VM_ACCESS_REPORT.md`, `MISSION10_RELEASE_PLAN.md`, `MISSION10_FINAL_REPORT.md`, `MISSION10_PATHS.txt`, and the OCR runbook edit |
| Staged / deleted | 0 / 0 |
| Commit identity | none; the release is identified by the artifact digest below |
| Reviewed path list | `docs/release/MISSION10_PATHS.txt` (161 entries) |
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

OCR is **not** installed in the serving release: the deployed release has no
`app/correction/ocr.py`, so it could not report the capability anyway. The
rollout is documented and timed for the release that carries the code.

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

## I. Deployment

Not performed. Production still serves `48b4d1f-local-20261130171048`
(`/status`), `/ready` reports `migrations_current:false` against the old
release's 0054, `https://aetrix.pages.dev` still serves `index-CwE8jxZD.js`, and
the findings API still 404s. The exact sequence, with bundle-identity checks,
release gate and rollback, is `docs/deployment/MISSION10_RELEASE_PLAN.md`.

## J. Remaining blockers

1. **Production deployment** — commit/push, Pages build, VM activation.
   Owner: the user. Impact: the new features (findings review, assignment control
   centre, local OCR) are not in production. Prevents release, not a feature.
2. **Gemini marking on a real paper** — needs a qualified credential decision on
   quota and a certified paper. Impact: marking accuracy stays unverified.
   Limits a feature; does not prevent release.
3. **Benchmark certification** — no authorized teacher has signed; stays
   `blocked_no_certified_papers`. Owner: an authorized teacher. Prevents any
   accuracy claim, not the release.
4. **Secondary examiner live path** — unverified until a real disagreement is
   produced by a real mark. Limits a feature.

## K. Final decision

`ENGINEERING_COMPLETE_RELEASE_BLOCKED` — the release is built, reproducible,
tested on the real browser, the real ARM64 host and one real provider call, and
its schema is already in production. It is not deployed because deployment is the
one operation the mission reserves for explicit authorization.
