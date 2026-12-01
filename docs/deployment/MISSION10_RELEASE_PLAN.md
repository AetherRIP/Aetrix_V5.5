# Mission 10 — release plan (prepared, awaiting authorization)

Everything up to the first production command is done and verified. This file is
the exact sequence that follows authorization, so the operation is reviewable
before it runs.

## Release identity

| Item | Value |
|---|---|
| Source | working tree at `48b4d1f` + 159 reviewed paths (Mission 10 manifest) |
| Artifact | `aetrix-release-m10.tar.gz` — 745 files |
| Artifact SHA-256 | `48890f7b8b6cb4885c57cacb1096c7a180fe37969de9087f0e5abaa364f99774` |
| SHA256SUMS digest | `0b10f40e596b92bf727cb34447e189e3e15415d0f72274abc7147cf785d3c3c2` |
| Reproducibility | two builds are **byte-identical** |
| Expected migration head | `0058_finding_source_identity` (from the release's own `migrations/`) |

The archive contains no `.env`, key, venv, `node_modules`, build output, log or
database.

## Step 1 — commit (needs authorization)

The release is a commit because Cloudflare Pages builds from `main` and the VM
deploy prefers a commit id. Staging is explicit, never `git add -A`.

```bash
git switch -c release/mission-10            # or commit on main, your choice
git add $(cat docs/release/MISSION10_PATHS.txt)   # the 159 reviewed paths
git diff --cached --stat                    # review
git diff --cached | grep -nE 'AIza|BEGIN .*PRIVATE KEY|_SECRET|PASSWORD=' || true
git commit -m "Aetrix V5.5: findings review, assignment control centre, local OCR"
```

Refusals: no `--amend`, no force push, no staging of `.env`, `.venv`, `dist`,
`test-results`, logs or the release archive.

## Step 2 — push and frontend (needs authorization)

```bash
git push origin release/mission-10   # or main
```

Cloudflare Pages project `aetrix`, build `npm ci && npm run build`, output
`dist/client`. The deployment is verified by bundle identity, not by the build
log:

```bash
curl -s https://aetrix.pages.dev | grep -oE 'assets/index-[A-Za-z0-9_-]+\.js'
ls frontend/dist/client/assets | grep -E '^index-.*\.js$'
curl -sI https://aetrix.pages.dev | head -1                    # 200
curl -s -o /dev/null -w '%{http_code}' https://aetrix.pages.dev/_app  # route serves the SPA
```

## Step 3 — backend (needs authorization)

```powershell
.\deploy\aetrix.ps1 deploy          # committed HEAD; refuses a dirty tree
```

Internally: `git archive HEAD backend` → tarball → `scp` → `aetrix-deploy.sh
deploy <rid> <tarball>` → new venv → `pip install` → atomic symlink swap →
`systemctl restart aetrix-api aetrix-worker` → health + contract + nginx gate,
with automatic rollback to `previous` on any failure (exit 2).

Then:

```bash
curl -s https://arm-free-1.tail06bb75.ts.net/status   # release == new rid, migration_head 0058
curl -s https://arm-free-1.tail06bb75.ts.net/ready    # migrations_current true
```

`migrations_current` becomes `true` without touching the database, because the
schema is already at 0058 and the new release's metadata will say so.

### OCR on the host (optional, same window)

```bash
cd /opt/aetrix/current
./.venv/bin/pip install -e ".[ocr]"
./.venv/bin/pip uninstall -y opencv-python
./.venv/bin/pip install opencv-python-headless
systemctl restart aetrix-api
curl -s localhost:8000/status | grep -o '"Local OCR"[^}]*'
```

If it fails, `pip uninstall -y rapidocr-onnxruntime onnxruntime opencv-python-headless`
returns the release to "scanned pages unverifiable" with no other effect.

## Step 4 — post-deployment verification (read-only)

1. `https://aetrix.pages.dev` 200, new bundle identity.
2. Sign-in completes (real Supabase session).
3. `/status` release and commit = the new release; `/ready` `migrations_current:true`.
4. `GET /api/v1/reconciliation-findings/...` no longer 404 for an authorized
   tenant (probe with a disposable tenant, not a real student record).
5. Reviewer screen lists findings; evidence read authorized; cross-tenant read 404.
6. Assignments and manual-correction screens load; messaging panel opens and closes.
7. Browser console free of errors on those screens.
8. `/status` features show `Local OCR` truthfully (available only if step 3b ran).

## Rollback

| Layer | Action |
|---|---|
| Backend | `.\deploy\aetrix.ps1 rollback` → symlink back to `48b4d1f-local-20261130171048`, services restart, health gate |
| Frontend | Cloudflare Pages → Deployments → previous production deployment → "Rollback to this deployment" |
| Database | **nothing to reverse**: no migration ran; schema already at 0058 and the previous release reads it (0055–0058 are additive) |
| OCR | uninstall the three packages, restart `aetrix-api` |

Rollback criteria: `/status` unhealthy after activation, `/ready` failing, the
findings route erroring for an authorized tenant, a 5xx rate visible in
`/opt/aetrix/shared/logs/api.log`, or the worker not active.

## What this plan does not claim

A successful deploy is not marking accuracy. Live marking still needs a
human-certified paper (`blocked_no_certified_papers`), and one provider probe is
not a calibration.
