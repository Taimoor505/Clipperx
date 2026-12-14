# ClipperX

ClipperX turns a long video (a podcast, an interview, a tutorial) into short vertical
clips for TikTok, Reels and Shorts. It transcribes the audio, asks a language model to
choose standalone moments, snaps each clip to whole sentences, frames the speaker for 9:16,
burns in word-synced captions, and exports MP4s with FFmpeg.

It is a tool for a creator who still reviews the clips before posting. It suggests and
edits; it does not predict views, and it does not post anything for you.

## What works today

| Area | Status |
|---|---|
| Import a file or a link (any site yt-dlp supports, via the `vidgrab` submodule) | Works |
| Transcription with word timings (faster-whisper, local, CPU) | Works |
| Clip picking from the transcript (any OpenRouter model; free models by default) | Works |
| Long videos analysed in overlapping 12-minute windows, clips spread over the whole video | Works, tested with a recorded model |
| Clips chosen by sentence id, start on their hook sentence, 18-45 s by default | Works, tested |
| Rubric score per clip (8 criteria, weights in code), confidence, "check this" flags | Works; scores are heuristics |
| Title, on-screen hook line, description and 3-5 hashtags per clip | Works (written by the model) |
| Caption and hashtags per clip for Instagram, TikTok, YouTube, Facebook and X | Works, limits tested; hashtags come from the clip, not live trend data |
| Content types (podcast, interview, tutorial, product, gaming, reaction, talking head) | Works (changes the prompt) |
| Clip picking by Gemini watching the video | Works, needs `GEMINI_API_KEY`; less tested |
| Gameplay highlights from sound and motion (no speech) | Works, experimental |
| Clips at your own timestamps (from a campaign brief) | Works |
| Speaker-following 9:16 crop (face detection + mouth motion) | Works for 1-2 people; heuristic |
| Captions (karaoke, pop, plain), 2-4 words a line, hook line, title, watermark, end card | Works, karaoke timing tested |
| Audio at -14 LUFS / -1.5 dBTP with fades; constant frame rate output | Works, tested |
| Trim, cut silences, speed, colour looks, B-roll you upload, music with ducking, bleeps, intro/outro | Works |
| Automatic check of every render (size, rotation, length, black frames, audio, loudness) | Works, tested |
| Desktop app for Windows (everything local except the clip-picking model) | Works |
| Posting to TikTok / Instagram / YouTube | Not built. Download the MP4 and copy the post caption |
| Stock B-roll fetching | Not built. The model suggests B-roll ideas; you upload the footage |

## How it fits together

```mermaid
flowchart LR
  subgraph Browser or desktop window
    UI[Next.js app<br/>components/ClipperStudio.tsx]
  end
  subgraph API [apps/api: FastAPI]
    UP[/api/uploads<br/>/api/downloads/]
    JOB[/api/jobs/analyze<br/>background job/]
    REN[/api/render/]
  end
  UI -- upload / link --> UP
  UP -- video_id --> UI
  UI -- start + poll --> JOB
  JOB --> W[faster-whisper<br/>word timings]
  W --> LLM[OpenRouter or Gemini<br/>picks moments]
  LLM --> SNAP[snap to sentences<br/>transcript_pipeline.py]
  SNAP -- clips --> UI
  UI -- clip + style --> REN
  REN --> RF[reframe.py<br/>face crop plan]
  REN --> FF[FFmpeg<br/>crop, captions, audio]
  FF -- MP4 --> UI
  UP -. link .-> VG[vidgrab<br/>yt-dlp]
```

- `app/`, `components/`, `lib/`: the one Next.js frontend. It is built three ways: `next dev`
  for development, `next build` (standalone) for the web, and a static export for the desktop app.
- `apps/api/app/`: the backend.
  - `main.py`: HTTP routes and rendering
  - `transcript_pipeline.py`: Whisper, windows, model calls and fallback, sentence snapping
  - `editorial.py`: sentences, prompt, rubric scoring, review flags, spreading clips
    (editorial decisions only; no FFmpeg)
  - `candidates.py`: safe parsing of model answers
  - `render_qa.py`: checks on each finished render
  - `posts.py`: captions and hashtags per platform (limits and campaign tags: `lib/posts.ts`)
  - `reframe.py`: speaker framing
  - `edits.py`: time edits
  - `jobs.py`: background jobs
  - `storage.py`: uploads and cleanup
  - `security.py`: auth and rate limits
  - `config.py`: settings
- `desktop/`: a Windows app (pywebview + PyInstaller) that runs the same backend and the
  static frontend in one process.
- `vidgrab/`: a git submodule (link downloader). **Required.**

## Setup

Clone with the submodule:

```bash
git clone --recurse-submodules https://github.com/Taimoor505/ClipperX.git
# already cloned without it?
git submodule update --init
```

You need Python 3.11 or 3.12, Node.js 20 or newer, and FFmpeg on your PATH.

### Backend

```bash
cd apps/api
python -m venv .venv && . .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt ../../vidgrab
cp .env.example .env                              # then add OPENROUTER_API_KEY
uvicorn app.main:app --port 8000
python -m pytest tests -q                         # tests (need FFmpeg)
```

The backend stops at startup with a clear message if the `vidgrab` submodule is missing.

### Frontend

```bash
cp .env.example .env.local      # NEXT_PUBLIC_BACKEND_URL=http://localhost:8000
npm ci
npm run dev                     # http://localhost:3000
npm run typecheck && npm run lint && npm test && npm run build
```

### Docker (backend)

```bash
git submodule update --init
docker build --build-context vidgrab=vidgrab -f apps/api/Dockerfile.vercel -t clipperx-api apps/api
docker run -p 8000:80 -v clipperx-data:/data -v clipperx-models:/models \
  -e OPENROUTER_API_KEY=... -e CLIPPERX_CORS_ORIGINS=https://your-frontend.example clipperx-api
```

Mount `/data` (uploads, transcripts, presets) and `/models` (Whisper). Without volumes a
redeploy loses them.

### Desktop app (Windows)

See [desktop/README.md](desktop/README.md). Short version:

```powershell
py -3.11 -m venv desktop\.venv
desktop\.venv\Scripts\pip install -r apps\api\requirements.txt .\vidgrab pywebview pystray pillow keyring pyinstaller
.\desktop\build_windows.ps1
```

## Configuration

The backend reads environment variables (or `apps/api/.env`). Every variable has a default.

| Variable | Default | What it does |
|---|---|---|
| `OPENROUTER_API_KEY` | none | Needed for the transcript engine (the default) |
| `OPENROUTER_MODEL` | first of `FREE_MODEL_CHAIN` | Default clip-picking model (the user's choice in the app wins); `auto:free` walks the chain |
| `FREE_MODEL_CHAIN` | Nemotron models | Free models to fall back to, in order |
| `CLIPPERX_MODEL_FALLBACK` | `1` | `0` = fail instead of falling back to a free model |
| `CLIPPERX_MIN_SECONDS` / `CLIPPERX_MAX_SECONDS` | `18` / `45` | Default clip length for every engine |
| `CLIPPERX_SCORE_WEIGHTS` | 20/15/15/15/15/10/10/10 | Rubric weights, e.g. `hook=30,emotion=10`; criteria left out weigh 0 |
| `CLIPPERX_WINDOW_SECONDS` / `CLIPPERX_WINDOW_OVERLAP` | `720` / `120` | Transcript window size and overlap for long videos |
| `CLIP_PICK_TIMEOUT` | `180` | Seconds to wait for one model answer |
| `GEMINI_API_KEY` | none | Needed only for the Gemini engine |
| `GEMINI_MODEL` | none | Default Gemini model when the user doesn't choose one |
| `WHISPER_MODEL` | `small` | `tiny`, `base`, `small`, `medium`, `large-v3` |
| `CLIPPERX_DATA_DIR` | `~/.clipperx` | Uploads, assets, presets, transcripts (Docker: `/data`) |
| `MAX_UPLOAD_MB` / `MAX_DOWNLOAD_MB` | `4096` | Largest upload / link download |
| `CLIPPERX_FILE_TTL_HOURS` | `24` | Uploads are deleted after this long unused |
| `CLIPPERX_ASSET_TTL_HOURS` | `720` | Music/intro files; `0` keeps them |
| `CLIPPERX_MAX_DISK_GB` | `50` | Oldest files go first above this |
| `CLIPPERX_CORS_ORIGINS` | localhost:3000, desktop | Comma-separated frontend origins |
| `CLIPPERX_API_KEY` | none | If set, every call needs `Authorization: Bearer <key>` |
| `CLIPPERX_RATE_LIMIT_PER_HOUR` | `60` | Expensive calls per client per hour; `0` = off |
| `CLIPPERX_DAILY_QUOTA` | `0` (off) | Expensive calls per client per day |
| `CLIPPERX_TRUST_PROXY` | off | `1` = use `X-Forwarded-For` for the client IP |
| `CLIPPERX_MAX_JOBS` | `1` | Analyses run at the same time |

Frontend: `NEXT_PUBLIC_BACKEND_URL` (empty = same origin). API keys never go into the
frontend. If the server sets `CLIPPERX_API_KEY`, each user types it in Settings, and it
stays in their browser.

## Limitations

- **Hosting.** Analysis of an hour of audio takes minutes on a CPU. It runs as a background
  job in the API process, so the API needs a host that keeps a process alive: a VM, Fly.io,
  Cloud Run with min instances, or the desktop app. Serverless functions with short
  timeouts will cut jobs off. Jobs, rate limits and the cleanup schedule live in memory:
  run one API process, and expect a restart to drop running jobs.
- **Scores are heuristics.** The model rates each clip 0-10 on eight criteria (hook,
  emotion, curiosity, standalone context, payoff, shareability, visual potential, ending);
  ClipperX weights them into a 0-100 score in code. That ranks clips within one video. It
  is not a validated prediction of views, and the offline eval only checks that the
  pipeline keeps a recorded answer intact, not that a model chooses well.
- **Zooms** happen only on highlighted words (numbers, names, your vocabulary). With none,
  there are no zooms. The in-app preview shows no zooms and a centred crop; the render
  follows the speaker.
- **Single-pass loudness.** Audio is normalised in one pass: within about 1 LU of -14 LUFS
  on tested clips, not exact.
- **Framing is heuristic.** It uses face detection plus mouth motion. Laughing, off-camera
  speakers and overlapping speech confuse it. Use "Fit" framing, or check the crop, for
  anything that matters.
- **Free models** have daily limits and can be slow or busy. By default another free model
  takes over and the app shows which one answered. Tick "Always use this model" under the
  model menu to stop that: the analysis then fails with the model's error instead. The
  app remembers the model you chose.
- **Gemini engine** timestamps are about one second precise (Gemini samples one frame a
  second), and its captions come from the model rather than from Whisper.
- **No social posting.** ClipperX never says something was published.

## Compared with OpusClip, Klap and similar tools

Those are hosted products with years of tuning, collaborative editors, scheduling and
direct posting. ClipperX is smaller and different:

- **Runs on your machine.** The desktop app keeps the video local. Only the transcript
  text goes to the clip-picking model, and you can pick any OpenRouter model, including
  free ones.
- **Transparent.** You see which model picked each clip and why. Clips are snapped to
  whole sentences in code, so they don't depend on the model getting timestamps right.
- **Fewer features.** No auto-posting, no stock B-roll library, no team workspace.
  Framing and captions are simpler than the best commercial tools.

## Tests

- Backend: `python -m pytest tests -q` in `apps/api`. Covers caption timing, sentence
  snapping, malformed model answers, rotation, uploads, cleanup, auth and rate limits,
  jobs, windows and rubric scoring, a 60-minute transcript with a fake model, loudness,
  frame rate and sync, eased pans, caption line length, render QA, and real FFmpeg renders
  of generated clips.
- Clip-picking eval: `python -m eval.run_eval --offline` in `apps/api` replays recorded
  model answers for two labelled transcripts and reports recall, precision, sentence-start
  and length scores. Without `--offline` it calls the live model (needs `OPENROUTER_API_KEY`).
- Frontend: `npm run typecheck`, `npm run lint`, `npm test`, `npm run build`.
- CI runs all of these, plus the Docker build ([.github/workflows/ci.yml](.github/workflows/ci.yml)).
