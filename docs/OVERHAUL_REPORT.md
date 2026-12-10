# ClipperX quality overhaul: report

Branch `feat/quality-overhaul`, five commits on top of `b6f1974`:

| Commit | What |
|---|---|
| `ccc0633` | The gameplay highlights engine that was already uncommitted in the working tree, committed as-is first so the overhaul diffs stay readable |
| `a187a54` | Phase 1: truthfulness, correctness, security |
| `ff82246` | Phase 0: one backend, one frontend, honest docs, CI |
| `57df5a5` | Fix: a broken string in the missing-vidgrab message, plus its test |
| `bd08aa4` | Phase 2: editorial engine |
| `a95b0f1` | Phase 3: render finishing and automatic QA |

Phase 1 was committed before Phase 0. The two overlapped, and Phase 1's fixes needed the
code that Phase 0 then moved.

## Status by phase

| Phase | Status |
|---|---|
| 0: consolidation, docs, CI, config | Done, except that the Docker and desktop builds were not run here (see below) |
| 1: honesty, robustness, confirmed bugs | Done. Every bug has a test that failed before its fix |
| 2: editorial engine | Done. Optional visual and audio features for picking clips were **not** added |
| 3: render finishing | Mostly done. Not done: a hook animation, speaker-aware ducking beyond the existing sidechain, B-roll changes (it was already off unless you upload footage) |
| 4: UX | Partly done: rubric, review flags, content type, model shown, QA problems reported. **Not done:** splitting `ClipperStudio.tsx` (about 2,000 lines) into hooks and components, and a UI smoke test |
| 5: tests and scorecard | Done for the automated suite and the offline eval. **Not done:** three real sample renders from real long videos |

## What changed, by phase

### Phase 0
- One backend (`apps/api`) and one frontend (the root Next.js app). Removed: the root
  `app.py`, the root `requirements.txt`, and `apps/web`, which never built. The desktop
  build still works from the same frontend through a static export.
- Renamed the package to `clipperx`. Removed AI Studio leftovers: `metadata.json`, the
  picsum image pattern, the HMR hack and the "SOTA" copy.
- ESLint runs during builds. GitHub Actions run API tests, web checks and the Docker build.
- Python requirements are pinned. Logging is structured, and config is read from `.env`.
- The README was rewritten to state what works and what doesn't. The backend now stops at
  startup with a clear message when the vidgrab submodule is missing.

### Phase 1
- Removed the fake parts:
  - demo clips shown as results
  - the legacy analyze path that sent Gemini only the file title, so its clips were invented
  - the fake publish modal and the fake pipeline modal
  - simulated progress percentages
- Fixed these bugs, each test-first:
  - karaoke timing drift across gaps
  - clips starting mid-sentence
  - a crash on scores like `"92.5"` or `"9/10"`, and on malformed model JSON
  - phone videos rendering sideways
- Platform fixes:
  - uploads are limited in size and must be real video
  - a janitor removes old files on a TTL and enforces a disk cap
  - presets are stored per client
  - CORS is limited to configured origins
  - an optional API key protects the backend
  - rate limits and a daily quota
  - FFmpeg errors are readable
  - background jobs support progress, cancel, dedupe and owner scoping
- Frontend:
  - one guarded pipeline, so starting twice doesn't run twice
  - polling has timeouts, survives network loss and can be cancelled
  - progress shows the real stages
  - errors are shown and never lead to a results screen

### Phase 2
- The model sees numbered sentences and answers with sentence ids, so times come from
  Whisper word timings, not from the model.
- Long videos go through 12-minute windows that overlap by 2 minutes. Picks are spread over
  the whole video and duplicates are removed.
- The model rates 8 criteria from 0 to 10. Code computes the 0–100 score with configurable
  weights; the model also reports a confidence. Clips are flagged for review for low
  confidence, missing context, a weak ending, little payoff, skipped scores, or boundaries
  that moved more than 2 s.
- Each clip starts on its hook sentence; the build-up before it is cut and flagged in the UI.
- The default length is 18–45 s on every engine.
- There are 7 content types.
- The server has a default model and an explicit fallback chain. The user's choice of model
  is respected, and the results say which model picked them.
- Each clip gets:
  - a title
  - an on-screen hook line: at most 8 words, and rejected if it only copies the transcript
  - a description
  - 3–5 hashtags
- An offline eval script (`apps/api/eval`) with two labelled fixtures.

### Phase 3
- Loudness: audio is normalised to −14 LUFS and −1.5 dBTP, with a 30 ms fade in and a
  150 ms fade out. Before this fix the test clip came out at −21.8 LUFS.
- Frame rate: every render is constant frame rate. Before the fix, a variable-frame-rate
  source rendered with frames missing (20 fps average against 30 nominal).
- Reframing: moves inside a shot ease in and out over 0.6 s. Framing changes at a camera cut
  happen on the cut itself.
- Zooms happen only on highlighted words. The zoom that alternated every 4.5 s was removed
  from both the render and the preview.
- Captions run 2–4 words per line, split evenly: 5 words become 3 + 2.
- Every render is checked automatically:
  - output size
  - rotation flag
  - length
  - black frames
  - missing or silent audio
  - loudness
  - clipping peaks

  The result comes back in the `X-ClipperX-QA` header, or in the desktop app's JSON, and
  the app tells the user about any problem it finds.
- Removed the unused canvas player. It was never rendered, but it held a fake sample clip.
  The transcript editor no longer invents demo lines for clips that have no transcript.

## Files

### Created
- Backend modules in `apps/api/app/`: `candidates.py`, `config.py`, `editorial.py`,
  `jobs.py`, `render_qa.py`, `security.py`, `storage.py`.
  - `gameplay_highlights.py` is listed as new in the diff, but it was earlier uncommitted
    work, not part of this overhaul.
- Eval: `apps/api/eval/run_eval.py` and two fixtures.
- Backend tests: `apps/api/tests/` (`conftest.py` plus 6 test files), and
  `apps/api/requirements-dev.txt`.
- Frontend: `lib/api.ts`, `lib/clip.ts`, `lib/pipeline.ts`, `tests/web/pipeline.test.ts`.
- `.github/workflows/ci.yml`, and this report.

### Removed
`app.py`, `requirements.txt`, `metadata.json`, `.eslintrc.json`, `apps/web/*`,
`app/api/analyze/route.web.ts`, `lib/python-script.ts`, `hooks/use-mobile.ts`, and these
components: `AudioStudioDrawer`, `BatchExportDrawer`, `PipelineProgressModal`,
`SocialPublishModal`, `VerticalShortPlayer`.

### Modified
- Backend: `main.py`, `transcript_pipeline.py`, `reframe.py`, `edits.py`, `requirements.txt`,
  `Dockerfile.vercel`, `.dockerignore`.
- Components: `ClipperStudio`, `CampaignSettings`, `CaptionStylePicker`, `TranscriptEditor`,
  `ViralityInsightsModal`.
- Config: `package.json`, `next.config.ts`, `eslint.config.mjs`, `tsconfig.json`,
  `vercel.json`, `.env.example`, `.gitignore`, `app/globals.css`.
- Desktop: `desktop/build_windows.ps1`, `desktop/clipperx_desktop.py`.
- `README.md`.

## Dependencies
- Python: pinned in `apps/api/requirements.txt`. No new runtime packages; `pytest` was added
  for development.
- npm: no packages added. Removed `@google/genai` (the frontend no longer calls Gemini),
  `@hookform/resolvers` and `firebase-tools`.

## Environment variables
All of them are listed in the README's Configuration table. New in this overhaul:
- `CLIPPERX_DATA_DIR`, `CLIPPERX_FILE_TTL_HOURS`, `CLIPPERX_ASSET_TTL_HOURS`,
  `CLIPPERX_MAX_DISK_GB`
- `CLIPPERX_CORS_ORIGINS`, `CLIPPERX_API_KEY`, `CLIPPERX_RATE_LIMIT_PER_HOUR`,
  `CLIPPERX_DAILY_QUOTA`, `CLIPPERX_TRUST_PROXY`
- `CLIPPERX_MAX_JOBS`, `CLIPPERX_MODEL_FALLBACK`
- `CLIPPERX_MIN_SECONDS`, `CLIPPERX_MAX_SECONDS`, `CLIPPERX_SCORE_WEIGHTS`
- `CLIPPERX_WINDOW_SECONDS`, `CLIPPERX_WINDOW_OVERLAP`

## External keys
- `OPENROUTER_API_KEY`: needed for the transcript engine, which is the default.
- `GEMINI_API_KEY`: needed only for the Gemini engine.
- `CLIPPERX_API_KEY`: optional; it protects a hosted backend.

No key is used in frontend code. Users type the access key in the app, and it stays in their
browser.

## Tests actually run (on this machine, 10 Dec 2026)

Run with Windows 11, Python 3.11.9 (`desktop/.venv`), Node 24.13.1 and FFmpeg 9.0.1.

| Check | Result |
|---|---|
| `python -m pytest tests -q` (apps/api) | **75 passed** |
| `python -m eval.run_eval --offline` | 2 fixtures; every metric 1.0 (recall, precision, start, end, sentence starts, length) |
| `npx tsc --noEmit` | passed |
| `npx eslint app components lib` | passed, 0 warnings |
| `npm test` | 4 passed |
| `npm run build` | passed |

The renders in the backend tests are real FFmpeg renders of generated test media:
- test patterns with a tone
- a rotated phone clip
- a portrait clip
- a variable-frame-rate clip

They check size, rotation, audio, length, loudness, frame rate and audio/video sync.

### Not run here
- **Docker build.** The Docker daemon wasn't running on this machine. CI runs the build;
  check the first CI run.
- **Desktop build** (`desktop/build_windows.ps1`). Not run in this overhaul. Its
  hidden-import list was updated for the new modules (`app.editorial`, `app.render_qa`,
  among others).
- **Live eval.** `run_eval` without `--offline` needs a working `OPENROUTER_API_KEY`. The key
  in this environment was rejected ("User not found"), so no live model quality numbers
  exist.
- **Three real sample renders.** No real long video was available here, so none were made.
  To produce them:
  1. Run the app on a real 30–60 minute podcast.
  2. Export 3 clips.
  3. Read the `X-ClipperX-QA` result for each.
  4. Watch them.

## Scorecard

These scores come from the automated tests and the offline eval, not from viewers.

| Criterion | How it is measured | Result |
|---|---|---|
| Clips start on a sentence | eval `sentence_starts`, snapping tests | 1.0 on fixtures |
| Clip length in range | eval `length_ok`, prompt tests | 1.0 on fixtures |
| Recall of labelled moments | eval `recall` (recorded answers) | 1.0 offline; **live: not measured** |
| Karaoke timing | caption timing tests across gaps | passes |
| Upright 1080x1920 output | render tests (rotated, portrait, landscape) | passes |
| Loudness | ebur128 on render | within 1.5 LU of −14, peak ≤ −1 dBFS |
| A/V sync on VFR input | duration delta video vs audio | < 0.1 s |
| 60-minute video coverage | fake-model end-to-end test | first and last clip more than 40 min apart |

## Known limitations
- Scores are heuristics from one model's ratings. They are not view predictions, and the
  UI says so.
- Loudness is normalised in a single pass: close to −14 LUFS, not exact.
- The preview shows a centred crop without zooms; only the render follows the speaker.
- Jobs, rate limits and the janitor live in memory, so run one API process.
- `ClipperStudio.tsx` is still one large component (Phase 4 remainder).
