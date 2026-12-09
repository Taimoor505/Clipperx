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
| Clips snapped to whole sentences, overlaps removed | Works, tested |
| Clip picking by Gemini watching the video | Works, needs `GEMINI_API_KEY`; less tested |
| Gameplay highlights from sound and motion (no speech) | Works, experimental |
| Clips at your own timestamps (from a campaign brief) | Works |
| Speaker-following 9:16 crop (face detection + mouth motion) | Works for 1-2 people; heuristic |
| Captions (karaoke, pop, plain), hook line, title, watermark, end card | Works, karaoke timing tested |
| Trim, cut silences, speed, colour looks, B-roll you upload, music with ducking, bleeps, intro/outro | Works |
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
  - `transcript_pipeline.py`: Whisper, prompts, sentence snapping
  - `candidates.py`: safe parsing of model answers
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
| `OPENROUTER_MODEL` | `auto:free` | Default clip-picking model; `auto:free` walks `FREE_MODEL_CHAIN` |
| `FREE_MODEL_CHAIN` | Nemotron models | Free models to try in order |
| `GEMINI_API_KEY` | none | Needed only for the Gemini engine |
| `GEMINI_MODEL` | none | Forces one Gemini model for every request |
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
- **Scores are heuristics.** The model's scores rank clips against each other in one video.
  They are not validated predictions of views or virality.
- **Framing is heuristic.** It uses face detection plus mouth motion. Laughing, off-camera
  speakers and overlapping speech confuse it. Use "Fit" framing, or check the crop, for
  anything that matters.
- **Free models** have daily limits and can be slow or busy. The app shows which model
  answered.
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
  jobs, and real FFmpeg renders of generated clips.
- Frontend: `npm run typecheck`, `npm run lint`, `npm test`, `npm run build`.
- CI runs all of these, plus the Docker build ([.github/workflows/ci.yml](.github/workflows/ci.yml)).
