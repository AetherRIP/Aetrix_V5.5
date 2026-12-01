# Local OCR on the ARM64 host — validation and rollout

A page with no text layer is marked unverifiable until a local OCR engine is
installed in the backend environment. This runbook is the check that has to happen
**on `arm-free-1`**, and the rollout that follows it. Everything here is additive:
the engine is an optional extra, and removing it returns the deployment to its
current behaviour (scanned pages unverifiable, native-text pages unaffected).

## Status

| | Where | State |
|---|---|---|
| Engine implementation | repository | Done; provenance, confidence floor, rotation, column reconstruction, 25 MB / 40 MP limits |
| Real fixtures | this workstation (x86-64, Windows) | Verified — see `backend/scripts/validate_ocr_environment.py` output in the Mission 9 report |
| Automated tests | this workstation | `backend/tests/integration/test_ocr_real_engine.py` — 8 tests, passing with the engine installed |
| **ARM64 host** | `arm-free-1` | **Verified 2026-12-01** — see the measured ARM64 table below |

## What the install costs

Measured from the installed 1.4.4 deployment:

| Package | On disk | Note |
|---|---:|---|
| `rapidocr-onnxruntime` | 16.4 MB | bundles the detection/recognition models |
| `onnxruntime` | 54.7 MB | inference runtime |
| `opencv-python` | 132.4 MB | a desktop OpenCV build; the package's own dependency |
| `shapely`, `pyclipper`, others | ~4 MB | geometry and post-processing |

Roughly **210 MB of disk and 120 MB of download**. Model files are inside the
wheel, so no model download happens at runtime. This is why the rollout is a
deliberate step and not part of the default install: confirm the host has the
space and the operator accepts the download before running it.

Runtime: ~65–95 MB additional RSS in the process that reads pages, ~3–4 s for a
warm page and ~4–8 s for the first page or a rotated page (the model loads once
per process; a rotated page is read twice). CPU-bound, single page at a time.

## 1 · Preflight (read-only)

```bash
ssh ubuntu@139.185.60.57        # or `ssh arm-free-1` with the agent loaded

uname -m                        # expect aarch64
ls -l /opt/aetrix/current       # the active release
/opt/aetrix/current/.venv/bin/python -V
df -h /opt                      # expect well over 1 GB free
free -m
/opt/aetrix/current/.venv/bin/python -c "import onnxruntime"   # expect ImportError today
```

`pip` must resolve `onnxruntime` and `opencv-python` wheels for `aarch64`. Both
projects publish aarch64 manylinux wheels for current versions; if a wheel is
missing, `pip` will try a source build, which needs a compiler and is **not**
something to attempt on the production host — stop and report instead.

## 2 · Validate without touching the serving release

Install into a throwaway virtual environment that can still see the release's
own packages, so the running service is untouched while compatibility is proven:

```bash
cd /opt/aetrix/current
python3 -m venv --system-site-packages /tmp/ocr-check
/tmp/ocr-check/bin/pip install "rapidocr-onnxruntime==1.4.4"
# RapidOCR depends on the desktop opencv-python build, which imports libGL.so.1.
# A headless server has no libGL, so `import cv2` fails until the headless build
# replaces it. Installing both is not enough — the desktop files win — so the
# desktop package has to be removed:
/tmp/ocr-check/bin/pip uninstall -y opencv-python
/tmp/ocr-check/bin/pip install opencv-python-headless
/tmp/ocr-check/bin/python -c "import cv2, onnxruntime; print(cv2.__version__, onnxruntime.__version__)"
/tmp/ocr-check/bin/python scripts/validate_ocr_environment.py
```

The script generates its own fixtures, prints one row per case, exercises both
size limits with real input, and exits `0` only when every expected outcome held.
A run on this workstation produced:

```text
clean            OCR_TEXT    0.94  4.34s   6 regions  6 lines F1 0.91
low_resolution   OCR_TEXT    0.91  3.65s   6 regions  6 lines F1 0.84
rotated_90       OCR_TEXT    0.94  7.89s   6 regions  6 lines F1 0.91
low_contrast     OCR_TEXT    0.94  4.20s   6 regions  6 lines F1 0.95
blank            OCR_EMPTY     -   2.20s   0 regions  0 lines F1 0.00
blurred          OCR_EMPTY     -   2.31s   0 regions  0 lines F1 0.00
two_column       OCR_TEXT    0.96  3.26s   6 regions  6 lines F1 0.92
math_notation    OCR_TEXT    0.94  3.22s   5 regions  5 lines F1 1.00
similar_chars    OCR_TEXT    0.88  2.55s   1 regions  1 lines F1 0.00
corrupted        OCR_FAILED    -   0.40s   0 regions  0 lines F1 0.00
oversized/pixels_above_limit: OCR_FAILED — 8000x6000 above the 40000000-pixel limit
oversized/bytes_above_limit:  OCR_FAILED — 25000001 bytes above the 25000000-byte limit
result: OK
```

### Measured on `arm-free-1` (Ubuntu 24.04.5, aarch64, Python 3.12.3, 4 OCPU / 12 GB)

The same script, run on the host, produced (`cv2 5.1.0`, `onnxruntime 1.32.0`, Pillow 13.0.0):

```text
clean            OCR_TEXT    0.93  2.10s   6 regions  6 lines F1 1.00
low_resolution   OCR_TEXT    0.89  1.68s   6 regions  6 lines F1 0.94
rotated_90       OCR_TEXT    0.93  3.64s   6 regions  6 lines F1 1.00
low_contrast     OCR_TEXT    0.92  2.22s   6 regions  6 lines F1 0.95
blank            OCR_EMPTY     -   1.07s   0 regions  0 lines F1 0.00
blurred          OCR_EMPTY     -   1.35s   0 regions  0 lines F1 0.00
two_column       OCR_TEXT    0.94  1.58s   6 regions  6 lines F1 0.92
math_notation    OCR_TEXT    0.92  1.41s   5 regions  5 lines F1 0.95
similar_chars    OCR_TEXT    0.84  1.15s   1 regions  1 lines F1 0.00
corrupted        OCR_FAILED    -   0.19s   0 regions  0 lines F1 0.00
warm pages: [2.0, 2.01, 1.97] s | peak RSS 436.0 MB
oversized/pixels_above_limit: OCR_FAILED — 8000x6000 above the 40000000-pixel limit
oversized/bytes_above_limit:  OCR_FAILED — 25000001 bytes above the 25000000-byte limit
result: OK
```

ARM64 is faster than the workstation here (warm 1.6–2.2 s, rotated 3.6 s) and peak
RSS 436 MB is dominated by the 48-megapixel limit probe and the retained
fixtures, not by a single page.

`similar_chars` is a known limitation, not a bug to hide: `0 O o 1 l I 5 S 8 B 2 Z`
reads with high confidence and does not match. OCR confidence is therefore kept
separate from marking confidence, and the text is still only compared when it
clears the confidence floor — a reviewer sees it either way.

Run the automated suite there too:

```bash
cd /opt/aetrix/current/backend
PYTHONPATH=. /tmp/ocr-check/bin/python -m pytest tests/integration/test_ocr_real_engine.py -q
```

## 3 · Roll out

Only after the preflight passes. This modifies the active release's environment,
so take the release identity first (`cat /opt/aetrix/deploy/active`) and run it in
a quiet window:

```bash
/opt/aetrix/current/.venv/bin/pip install -e ".[ocr]"
systemctl restart aetrix-api
sleep 3
curl -s localhost:8000/status | python3 -c "import json,sys; print([f for f in json.load(sys.stdin)['features'] if f['name']=='Local OCR'])"
```

`/status` now carries the observation:

- `{"name": "Local OCR", "state": "available", ...}` — the engine imports in the
  serving process.
- `{"name": "Local OCR", "state": "unavailable", "reason": "No local OCR engine is installed ..."}` —
  it does not; scanned pages stay unverifiable.

Also check `/ready` still reports `migrations_current: true` and that a native-text
PDF job still completes without loading the model (the import is lazy).

## 4 · Rollback

```bash
/opt/aetrix/current/.venv/bin/pip uninstall -y rapidocr-onnxruntime onnxruntime opencv-python
systemctl restart aetrix-api
curl -s localhost:8000/status | python3 -c "import json,sys; print([f for f in json.load(sys.stdin)['features'] if f['name']=='Local OCR'])"
rm -rf /tmp/ocr-check
```

The deployment returns to its current behaviour: native-text pages unaffected,
scanned pages unverifiable, no error state and no fabricated text.

## 5 · What this does not establish

Installing the engine does not make OCR *accurate* on real school scans. The
fixtures above are generated pages with a known answer; a genuine scanner, a
handwritten annotation or a rotated photograph of a page will be harder, and the
similar-character limitation above applies to every one of them. Treat the
rollout as "the capability is present and bounded", not as "scanned papers are
now marked reliably".
