# Mission 11 — same examination, new correction engine

Date: 2026-12-01. Status: **run attempted, blocked by the provider.**
Every figure below was measured in this session; nothing is estimated except where
it is labelled as an estimate.

## A. Verdict

**`CORRECTION_BLOCKED`.**

The new engine could not correct the paper, because the Gemini API refused every
request made today — including a 1.8-second text-only probe that carries no
document at all. 17 provider requests were attempted, **0 succeeded**, across
three routed primary models. The last successful provider call on this host was
2026-11-30T19:11:08Z, more than 22 hours before the run.

This is an external provider outage, not a defect in the deployed release, not a
credential-authorization failure, and not a consequence of the scanned material.
The comparison in §7 of the mission is therefore **not possible**: there are no
new results to compare.

## B. What was run, and what was not

| Step | State | Evidence |
|---|---|---|
| Deployed system verified | **done** | §D |
| OCR installed and wired into the pipeline | **done**, deployed | §E |
| Source files hashed | **done** | §C |
| Controlled run launched through the product's own endpoint | **done, twice** | §F |
| Scheme transcription / blueprint / mapping / marking | **blocked** — provider 503 | §F, §G |
| Assignment + submission records | **not created** — intake refused before committing a job | §F |
| Old-vs-new comparison | **not possible** | §H |
| Provider requests | **17 attempted, 0 successful** | §G |

## C. Test material, as actually supplied

`C:\Users\rudro\Downloads\TEST_TMP_2` contains **2 files**, not 6:

| File | Pages | Text layer | SHA-256 |
|---|---:|---|---|
| `Mark scheme/Ch2L3MS- Simplifying Expressions (1).pdf` | 21 | none (image-only) | `bb89f80b9027a73e7815c9839f094af3c270210250783ca8277eff15f7030b13` |
| `Student work/Ch2L3 - Simplifying Expressions (Oct 16, 2026 at 10_43 PM).pdf` | 7 | none (image-only) | `2d4d71a2815ef366d95bd46f26d9bc0ab498ac74a3bfb96c51ae19a7f4dca170` |

The mission specifies 5 student PDFs / 57 pages / 37–39 questions / 89 marks.
The arithmetic explains the gap: 21 scheme pages + 5 × ~7 student pages ≈ 57 is
exactly the described set, and one of those five scripts is what is present.
**4 of 5 student scripts are absent.** The user directed the run to proceed with
the material present, so any comparison can only ever cover 1 of 5.

No file was substituted, re-rendered or modified. The scheme hash was confirmed
byte-identical on the host after transfer.

## D. Deployed system, verified before the run

| Item | Value |
|---|---|
| Frontend | `https://aetrix.pages.dev` |
| Backend release | `f69286e`, `commit f69286e25826…` |
| `/ready` | `{"status":"ready","database":"ok","migration_head":"0058_finding_source_identity","migrations_current":true}` |
| Worker | `active`; `/status` → worker `ok`, database `ok` |
| Contract + nginx | release gate **PASS** |
| Local OCR | `available` — rapidocr-onnxruntime 1.4.4, onnxruntime 1.32.0, opencv-headless 5.1.0.95 |
| Provider | **`PROVIDER_UNAVAILABLE`** — see §G |

`f69286e` is the release that made the run possible at all: it is the commit that
wires OCR into the pipeline (§E). The deployment script reported
`release gate: PASS` and restarted API and worker; OCR was then reinstalled into
the new release's virtualenv (a new release builds a fresh venv) and verified.

## E. OCR: installed, then wired into the pipeline

### E.1 The rollout on `arm-free-1`

Authorized explicitly for this mission. Additive only; no migration, no release
swap at that point.

```
rapidocr-onnxruntime==1.4.4   → installed
opencv-python (desktop)       → removed (needs libGL.so.1, absent on the host)
opencv-python-headless 5.1.0  → installed
onnxruntime 1.32.0            → installed
aetrix-api, aetrix-worker     → restarted, both active
```

Measured on this paper: `ocr.transcribe` of the student script's page 1 returned
`OCR_TEXT`, confidence **0.8535** (floor `MIN_CONFIDENCE = 0.60`), 31 regions,
sample `(d) Expand and simplify (y + 10)(y -2) y°-2y+1oy-20 y8y-20`. Legible but
not clean: both `y°-2y+1oy-20` and `y8y-20` are misreadings of the same working —
the `similar_chars` limitation already documented in `docs/deployment/OCR_ARM64.md`.

### E.2 The wiring, and what it changed

Installing the engine alone changed nothing: `app/correction/ocr.py::transcribe`
had no production caller, so scanned pages stayed `NO_TEXT_LAYER` and the
deterministic reconciliation layer could only report `PAPER_TEXT_LAYER_UNAVAILABLE`.
That was measured here, and the user then authorized the fix.

`backend/app/correction/aetrix/pipeline.py` — commit `f69286e`:

- `_source_page(page, storage, engine=None)` reads a page's text from the stored
  page image with the local OCR engine **when the page has no text layer**;
- the engine is loaded **once per document**, not once per page;
- a reading below the OCR confidence floor is **withheld** rather than compared,
  so a guess is never treated as what the page said;
- `StorageError` is tolerated — a page that cannot be fetched yields no evidence
  instead of failing the job;
- both call sites (`_source_documents`) now pass `working.storage`.

Why read-time and not ingest-time: `documents` pages carry no `text_source` or
`ocr_confidence` column, and migrations were forbidden for this mission, so
filling `text_excerpt` with OCR text at ingest would have destroyed the ability to
tell an OCR read from embedded text. Read-time OCR keeps provenance in the reading
path and leaves stored documents untouched.

Covered by `backend/tests/unit/test_source_page_ocr.py` (4 tests). Verification:
`ruff check app tests` clean; unit suite **1989 passed** (33.94 s); OCR-specific
tests 15 passed. The integration suite could not run locally — no Postgres service
is installed on this workstation.

## F. The controlled run, as executed

The assignment brief names workspace/class `# Aetrix Testing`, which does not
exist in this deployment; the workspace is **Aetrix Pilot**
(`06815117-44cd-484d-a61d-17c231c64aa2`). Creating an assignment against a
Classroom course was therefore not available, so the run used the product's own
**manual-correction** endpoint — `POST /api/v1/manual-corrections`, the endpoint
the UI's manual-correction screen posts to. This is the UI workflow for a paper
with no classroom attached; nothing was inserted into the database directly.

| Attempt | Window (UTC) | Result |
|---|---|---|
| 1 | 17:34:22 → 17:37:52 | `503 PROVIDER_UNAVAILABLE`, batch 1 (pages 1–21), `attempts: 2`, `duration_ms: 210634` |
| 2 | 17:56 → 17:58 | `503 PROVIDER_UNAVAILABLE`, same batch, models `3.6-flash`, `3.8-flash` |

Both attempts were the same two files, uploaded through the API with a signed-in
owner session. The engine's own message, verbatim in part:

> Nothing was extracted: 1 of 1 extraction batch(es) did not complete, so this
> scheme has no complete reading. batch 1 (pages 1-21): No model on the marking
> route returned a usable response. Attempted, in order: gemini-3.6-flash
> (PRIMARY), gemini-4-hydrogen (PRIMARY), gemini-3.8-flash (PRIMARY). Nothing was
> marked: no award was invented and the job stays reviewable and resumable.

The refusal is the correct behaviour: no award was invented, no partial scheme
reading was treated as complete, and the job is resumable from the failed stage.

**No assignment, submission or job record was created.** `GET
/manual-corrections` lists the same five historical jobs as before the run
(newest 2026-11-30T18:32Z); the intake refused before committing one. No
historical row was read-modified, cancelled or reused.

Observation worth recording, not a claim of a defect: the attempt order printed by
the engine begins with `gemini-3.6-flash`, while the configured route is
`gemini-4-hydrogen → gemini-3.8-flash → gemini-3.6-flash`. The scheduler also
reported choosing `gemini-3.6-flash` for load reasons ("11 recent failures"), so
the printed order is plausibly a scheduler-selected start rather than a reordered
primary group. It deserves a look in a later, non-blocked session — it is not
evidence of cross-group routing, and no secondary model was ever called.

## G. Why the run was blocked — measured

| Evidence | Value |
|---|---|
| Provider attempts today | **17** |
| Successful today | **0** |
| Failures today | 17 |
| Last success on this host | 2026-11-30T19:11:08Z |
| Failure categories | `provider_server` (HTTP 503), one `network` timeout |
| Provider message | *"This model is currently experiencing high demand. Spikes in demand are usually temporary. Please try again later."* |
| `operational_status` | `PROVIDER_UNAVAILABLE` |

Decisive probe at 2026-12-01T18:04:48Z — `POST
/admin/providers/models/gemini-3.6-flash/test`, **text only, no document, no
image**:

```
health: HEALTHY        valid: false        category: provider_server
http_status: 503       provider_code: UNAVAILABLE
reached_provider: true latency_ms: 1787
detail: ProviderServerError: The provider is temporarily unavailable.
recommendation: Google returned a server error. The credential was not judged;
                retry shortly.
```

A second probe at 18:10:32Z returned the same 503 `UNAVAILABLE` (2279 ms), so
nothing had changed ten minutes later. Two conclusions follow directly. The failure is **not payload-related**: a
1.8-second text request fails exactly as the 21-page vision batch does. And the
failure is **not a credential judgement**: Google reached the provider and refused
on its side. Egress from the host is healthy — `generativelanguage.googleapis.com`
answered in 0.31 s (403 without a key, as expected) and `google.com` in 0.72 s.

Per the mission's own rule — do not retry 429/503 indefinitely — the run was
stopped here rather than looped. Two attempts plus one probe is the whole of the
retry budget spent against an outage.

## H. Old-versus-new comparison

**Not possible.** There are no new results, no new marks, no new examiner
decisions, no new mapping, no new reconciliation. Nothing on the "TEST NEW" side
of the requested table exists, so no per-question comparison can be honest.

What is established, and can be reused the moment the provider returns:

The scanned scheme's `content_hash` matches two prior scheme versions exactly,
so those historical runs used this dataset:

| Assignment | Scheme version | Scheme `content_hash` | Created | State |
|---|---|---|---|---|
| `Ch2 L3 - Simplifying Expressions` (`dd84ff1f…`) | `4f35c446…` | `bb89f80b…0b13` ✓ | 2026-11-11T09:00Z | 1 submission, job `2b0f182b` CANCELLED |
| `Supervised pilot capture 2026-11-16` (`c2c0f961…`) | `93eece22…` | `bb89f80b…0b13` ✓ | 2026-11-16T05:40Z | 7 submissions (STUDENT_01–05 + 2 duplicates) |

Only `STUDENT_02` in the pilot reached a result (**75/87**, `REVIEW_REQUIRED`);
the other six submissions are `CANCELLED` with no totals.

Student-file identity **cannot** be hash-matched through the API: `GET
/submissions/{id}` exposes only a submission-level `content_hash`, and no endpoint
lists a submission's per-document digests. That part of the association must be
labelled **incomplete** — the scheme is proven identical, the student script is
not proven to be the same file as any historical one.

The pilot's total is out of **87**, not 89 — consistent with `Q16(d)` excluded and
`Q31` weighted 3, but that is an inference from a total, not proof of the
mark-scheme reading.

## I. Request budget, as spent

| Item | Count |
|---|---|
| Cap authorized | 70 |
| Attempt 1 (2 engine attempts × up to 3 models) | 8 |
| Attempt 2 | 4 |
| Model probes (§G) | 2 — 18:04:48Z and 18:10:32Z, both 503 |
| Other fleet attempts earlier today | 3 |
| **Total attempted today** | **17** |
| **Successful** | **0** |

Credential pool: `user-downloads-pool`, 15 registered keys, all reported HEALTHY,
project identity `OPERATOR_DECLARED` / **unverified** — Aetrix pools are per
credential and are *not* separate Google projects, so they must never be summed as
Google capacity. Per-model Aetrix daily budgets are 20 each; `3.6-flash` had
received 4 today, `3.8-flash` 7, `4-hydrogen` 4. No secondary-group model was
called at any point.

## J. What unlocks the run

Nothing in the engine needs changing. When the provider stops returning 503:

1. Re-submit the **same two files** to `POST /manual-corrections`. The intake
   resumes from the failed stage instead of re-reading the scheme, and the stored
   scheme reading from the failed attempt is reused if it completed.
2. Run to a terminal job state, then record per-question results, examiner
   decisions, mapping, reconciliation and dispositions.
3. Build the per-question table against the pilot assignment identified in §H,
   labelling the student association incomplete.

A 5-student comparison additionally needs the 4 absent scripts; without them the
deliverable can only ever compare 1 of 5.

## K. Restrictions honoured

No historical record was modified, cancelled or reused. No migration ran. No
grades were published. No result was released. No correction-engine acceptance,
evidence or validation rule was weakened — the OCR wiring added a source of page
text and withholds low-confidence readings; it loosened nothing. No file was
substituted or altered. No provider quota was spent on a fabricated success: 17
requests were attempted, none returned a usable response, and the report says so.

Change made for this mission and deployed: `backend/app/correction/aetrix/pipeline.py`
+ `backend/tests/unit/test_source_page_ocr.py` (commit `f69286e`). Everything else
in this document is measurement, not modification.
