# Mission 10 — baseline (re-established 2026-12-01)

Everything here was measured in this session, not carried over from a previous
report. Where it contradicts Mission 9, the measurement wins.

## Repository

| Fact | Value |
|---|---|
| Branch | `main` |
| HEAD | `48b4d1f2404ee0af3ec41a179f3acf6d70f54821` (unchanged all mission) |
| Dirty paths at start | 159 — 95 modified, 64 untracked, 0 staged, 0 deleted |
| Ignored | 78 (`node_modules`, `.venv`, `dist`, `test-results`, `data`, `.tmp`, logs) |
| Local Alembic heads | `0058_finding_source_identity` (single head) |

The tree matches the Mission 9 end state exactly; nothing was lost or reverted.

## The three migration facts, kept apart

| Fact | Value | Source |
|---|---|---|
| Migration head in the release source | `0058_finding_source_identity` | `ScriptDirectory.get_heads()` over this tree |
| Migration head the **deployed** release expects | `0054_job_input_hash` | `/opt/aetrix/current/RELEASE_METADATA.json` |
| Migration head **applied** to production | `0058_finding_source_identity` | `/ready` → `migration_head` |

Mission 9 called the `0054` metadata a defect. It is not one: `write_release_metadata.py`
computes the head from the artifact's own `migrations/` directory, and the deployed
artifact was built from commit `48b4d1f`, whose committed migrations stop at 0054.
The metadata is truthful about the release it belongs to. The schema is simply
ahead of the code, because migrations 0055–0058 were applied from the working
tree. Deploying the reviewed tree makes metadata and schema agree; nothing else
needs to change, and hardcoding 0058 is neither needed nor acceptable.

## Infrastructure

| Item | State |
|---|---|
| Tailscale | `BackendState: Running`, self `arthur-rip-zn02` online, peer `arm-free-1` 100.87.89.82 |
| SSH | Works non-interactively once the Windows OpenSSH client is used with `~/.ssh/oci_a1_ed25519`; the Git-bundled ssh and the Windows agent both fail |
| VM | `arm-free-1`, Ubuntu 24.04.5, kernel 7.0.0-1017-oracle, aarch64, Python 3.12.3 |
| VM capacity | 48 GB disk, 22 GB free; 11.9 GB RAM, ~10.2 GB available; no swap |
| VM services | `aetrix-api` active, `aetrix-worker` active, `nginx` active |
| Active release | `48b4d1f-local-20261130171048` (`/opt/aetrix/current`), venv inside the release |
| Deploy mechanism | `deploy/aetrix.ps1` → tarball + scp + `aetrix-deploy.sh deploy|activate|rollback|verify`; atomic symlink swap, automatic rollback on a failed gate |

## Production, read-only

| Endpoint | Result |
|---|---|
| `https://aetrix.pages.dev` | 200; serves `index-CwE8jxZD.js` (pre-Mission 8 bundle) |
| `/status` | healthy; commit `48b4d1f`, release `48b4d1f-local-20261130171048`, built 2026-11-30T15:10:52Z, `migration_head` `0054_job_input_hash`, provider ok, worker ok |
| `/ready` | `{"status":"ready","database":"ok","migration_head":"0058_finding_source_identity","migrations_current":false}` |

`migrations_current:false` is the *artifact* being older than the schema, not a
missing migration: `/ready` compares the applied head with the release's expected
head, and the deployed release says 0054.

## Differences from the Mission 9 report

1. **VM access exists.** Mission 9 recorded `BackendState: NoState`; Tailscale is
   now connected and SSH succeeds. Every "BLOCKED_EXTERNAL: ARM64" claim from
   Mission 9 is therefore obsolete.
2. **Production metadata is correct, not broken.** See the table above.
3. **The ten browser failures were real fixture/test drift, not environment.**
   Each was reproduced and classified; three of them were crashes caused by
   fixtures that predate the screens they test (`monitor`, `health`, `projects`).
4. **ARM64 needs `opencv-python-headless`.** RapidOCR pulls the desktop OpenCV
   build, which imports `libGL.so.1`; the headless VM has no libGL and `import cv2`
   fails. Replacing the desktop build with the headless one fixes it (verified).
