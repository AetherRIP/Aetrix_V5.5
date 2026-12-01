# Mission 10 — VM access report (`arm-free-1`)

Mission 9 recorded the ARM64 host as unreachable. It was reachable in this
session, and this is how, so the next session does not rediscover it.

## What blocked Mission 9

- The Tailscale daemon reported `BackendState: NoState` — it could not reach the
  coordination server, so `arm-free-1` was not on the tailnet.
- `~/.ssh/config` deliberately sets no `IdentityFile`, because the documented
  path is the Windows OpenSSH agent (`aetrix-a1`). No agent was running, so the
  config had no usable key.
- The Git-bundled `ssh` that Git Bash puts first on `PATH` is not the client the
  key was issued to and answers `Permission denied (publickey)`.

## What works

```bash
# 1. Tailscale must be Running with the peer online.
"/c/Program Files/Tailscale/tailscale.exe" status

# 2. Use the Windows OpenSSH client and the deployment key explicitly.
/c/Windows/System32/OpenSSH/ssh.exe -o BatchMode=yes \
  -i "C:/Users/<user>/.ssh/oci_a1_ed25519" ubuntu@100.87.89.82 '<command>'
```

Notes that matter:

- `MSYS2_ARG_CONV_EXCL='*'` is needed in Git Bash so `/c/...` arguments are not
  rewritten into Windows paths.
- The key is passphrase-protected in the `aetrix.ps1` flow, but this session's
  client accepted it non-interactively; the passphrase was never read, echoed or
  stored.
- `scp` also has to be the Windows build, and it does **not** understand MSYS
  `/tmp` paths — pass `C:/Users/<user>/AppData/Local/Temp/...` instead.
- `sudo` on this host requires a terminal; batch commands cannot use it. Reading
  `/opt/aetrix/shared/.env` is therefore not possible as `ubuntu` (mode 0640,
  group `aetrix`). Do not try to work around that — use the API.

## Verified host identity

| Fact | Value |
|---|---|
| Hostname | `arm-free-1` |
| OS | Ubuntu 24.04.5 LTS, kernel `7.0.0-1017-oracle` |
| Architecture | `aarch64` |
| Python | 3.12.3 |
| Disk | 48 GB total, 22 GB free |
| Memory | 11.9 GB total, ~10.2 GB available, no swap |
| Services | `aetrix-api` active, `aetrix-worker` active, `nginx` active |
| Active release | `/opt/aetrix/current` → `48b4d1f-local-20261130171048` |
| Release venv | `/opt/aetrix/current/.venv` (no OCR packages installed) |
| Migrations applied | `0058_finding_source_identity` |

## ARM64 OCR validation (this session)

RapidOCR 1.4.4 + ONNX Runtime 1.32.0 + Pillow 13.0.0 installed into a throwaway
venv (`/tmp/ocr-check`), with the release venv's packages reachable through
`PYTHONPATH`, and the validator run against this tree's `app/`:

```text
clean            OCR_TEXT    0.93  2.10s   F1 1.00
low_resolution   OCR_TEXT    0.89  1.68s   F1 0.94
rotated_90       OCR_TEXT    0.93  3.64s   F1 1.00
low_contrast     OCR_TEXT    0.92  2.22s   F1 0.95
blank            OCR_EMPTY     -   1.07s
blurred          OCR_EMPTY     -   1.35s
two_column       OCR_TEXT    0.94  1.58s   F1 0.92
math_notation    OCR_TEXT    0.92  1.41s   F1 0.95
similar_chars    OCR_TEXT    0.84  1.15s   F1 0.00
corrupted        OCR_FAILED    -   0.19s
warm pages: [2.0, 2.01, 1.97] s | peak RSS 436.0 MB
oversized/pixels_above_limit: OCR_FAILED
oversized/bytes_above_limit:  OCR_FAILED
result: OK
```

### The one real ARM64 defect it found

`rapidocr-onnxruntime` depends on the desktop `opencv-python` wheel, whose
`cv2/__init__.py` loads `libGL.so.1`. A headless server has no libGL, so
`import cv2` raised `ImportError: libGL.so.1` and OCR was unusable. Installing
`opencv-python-headless` **alongside** it does not help — the desktop files win:

```text
opencv-python          5.1.0.95
opencv-python-headless 5.1.0.95
ImportError: libGL.so.1
```

Removing the desktop build first fixes it (`cv2 5.1.0`), which is the step now
recorded in `docs/deployment/OCR_ARM64.md`. The `[ocr]` extra cannot express
this, because pip resolves RapidOCR's own dependency; that is why the runbook
carries the two-step and `pyproject.toml` does not promise it.

## Not done in this session

- OCR was **not** installed into the serving release's venv, because that change
  belongs with the release it will serve (the deployed code has no
  `app/correction/ocr.py` to report it).
- No production service was restarted and no release was activated.
