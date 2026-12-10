"""
ClipperX Backend Worker — FastAPI + Gemini Multimodal API + FFmpeg 9:16 Pipeline
"""

import hashlib
import json
import logging
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, Field
try:
    from vidgrab import DownloadManager
    from vidgrab.server import build_router as build_download_router
except ModuleNotFoundError as _exc:  # pragma: no cover - exercised by a fresh clone
    raise SystemExit(
        "ClipperX needs the vidgrab link downloader, which lives in a git submodule.\n"
        "  git submodule update --init      (or clone with --recurse-submodules)\n"
        "  pip install ./vidgrab\n"
        f"Original error: {_exc}"
    )

from app import (candidates, config, editorial, edits, gameplay_highlights, jobs, reframe, render_qa,
                 security, storage, transcript_pipeline)

config.setup_logging()
log = logging.getLogger("clipperx.api")


@asynccontextmanager
async def lifespan(_app):
    storage.ensure_dirs()
    storage.start_janitor()
    missing = [tool for tool in ("ffmpeg", "ffprobe") if not shutil.which(tool)]
    if missing:
        log.error("missing tools=%s: rendering and analysis will fail until FFmpeg is installed", missing)
    yield


app = FastAPI(
    lifespan=lifespan,
    title="ClipperX API",
    version="2.1.0",
    description="Finds standalone moments in long videos and renders them as vertical clips.",
)

# Added first = runs inside CORS, so 401/429 answers still carry CORS headers
app.add_middleware(security.SecurityMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.CORS_ORIGINS,
    # No cookies are used; credentials stay off so a "*" origin list can never leak them
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "X-API-Key", "X-ClipperX-Client", "Content-Type"],
    expose_headers=["X-ClipperX-Layout", "X-ClipperX-QA"],
)

GEMINI_CLIP_DETECTION_PROMPT = """Watch the attached long video. It is {content_guidance}

Find up to {max_clips} standalone segments that work as vertical short clips:
1. Duration: between {min_seconds:g} and {max_seconds:g} seconds per clip.
2. Hook: the first seconds open with a strong statement, surprising fact, opinion or reaction.
3. Standalone: a viewer who has not seen the rest understands it; no unexplained references.
4. Structure: opening, development and payoff. End on a finished thought, never before the conclusion.
5. Boundaries: start and end at sentence pauses, never mid-word.
6. Word timings: break each caption line into words ("word", "start_time", "end_time" in seconds from the clip start).

Score every clip 0-10 on: hook, emotion, curiosity, standalone, payoff, shareability, visual, ending.
Be strict: 5 is average, 8 or more is rare. confidence: 0-1, how sure you are the clip works alone.
Also write: title (max 8 words), hook_line (on-screen text, max 8 words, not copied from the speech),
description (1-2 sentences), hashtags (3-5), explanation (why it works or what is weak).

Return ONLY a raw JSON array in this format:
[
  {{
    "clip_id": 1,
    "title": "Catchy title",
    "start_time": "00:04:12.500",
    "end_time": "00:04:48.200",
    "duration_seconds": 35.7,
    "scores": {{"hook": 7, "emotion": 6, "curiosity": 7, "standalone": 8, "payoff": 7, "shareability": 6, "visual": 6, "ending": 8}},
    "confidence": 0.7,
    "hook_transcript": "First sentence spoken",
    "hook_line": "On-screen hook",
    "description": "Post text",
    "hashtags": ["#example"],
    "explanation": "Why this moment works",
    "transcript_lines": [
      {{
        "start_offset": 0.0,
        "end_offset": 3.2,
        "text": "Spoken caption line",
        "words": [
          {{"word": "Spoken", "start_time": 0.0, "end_time": 0.55}},
          {{"word": "caption", "start_time": 0.55, "end_time": 1.15}},
          {{"word": "line", "start_time": 1.15, "end_time": 1.60}}
        ]
      }}
    ]
  }}
]
"""

# Uploaded source videos are kept here so /api/render can reuse them by id
UPLOAD_DIR = config.UPLOAD_DIR
storage.ensure_dirs()
VIDEO_ID_PATTERN = re.compile(r"^[0-9a-f]{32}\.(mp4|mov|webm|mkv)$")

# Link imports: vidgrab downloads here, then /api/downloads/{id}/import moves the file
# into UPLOAD_DIR so every analyze/render endpoint can use it by video_id
downloads = DownloadManager(
    UPLOAD_DIR / "downloads",
    max_parallel=2,
    connections=8,
    max_height=1080,
    media_only=True,
    max_bytes=config.MAX_DOWNLOAD_MB * 1024 * 1024,
)


YOUTUBE_URL_PATTERN = re.compile(
    r"^https://(www\.|m\.)?(youtube\.com/(watch\?v=|shorts/|live/)|youtu\.be/)[\w-]{11}"
)
MAX_CLIPS_LIMIT = 40
# Word-level timing for many clips overflows a single Gemini response; above this
# count clips come back with caption lines only (render falls back to line captions)
WORD_TIMING_CLIP_LIMIT = 12


GAMEPLAY_CLIP_DETECTION_PROMPT = """You are watching a raw video game recording with no commentary and no cutscenes. Find the best standalone moments to post as short vertical clips. Judge them by what happens on screen and by the game audio (gunfire, crashes, sirens, explosions, music swells).

Good moments: police chases and escapes, crashes and wrecks, shootouts, stunts and big jumps, explosions, near misses and close calls, wanted-level escalation, funny physics, glitches or fails, and anything surprising or satisfying to watch.
Skip: menus, loading screens, map screens, pause screens, and quiet driving or walking where nothing happens.

Rules:
1. Duration: between {min_seconds:g} and {max_seconds:g} seconds per clip.
2. Hook: start 1 to 3 seconds before the action begins, so the payoff lands in the first few seconds of the clip.
3. Ending: end shortly after the payoff settles (the crash stops, the chase is lost, the fight is over), not in the middle of the action.
4. Identify up to {max_clips} clips. Clips must not overlap. Fewer, stronger clips beat filler.
5. virality_score: how likely a viewer is to watch to the end and share it.

Return ONLY a raw JSON array in this format:
[
  {{
    "clip_id": 1,
    "title": "Short punchy title, max 8 words",
    "start_time": "00:04:12.500",
    "end_time": "00:04:41.000",
    "duration_seconds": 28.5,
    "virality_score": 88,
    "hook_transcript": "",
    "reasoning": "What happens in the clip, in one or two sentences"
  }}
]
Leave "hook_transcript" as an empty string and do not include "transcript_lines": there is no speech to caption.
"""

# Gemini sees ~1 frame per second, so its gameplay timestamps are only that precise
GAMEPLAY_PAD_SECONDS = 1.0


def build_clip_prompt(
    max_clips: int,
    word_timing: bool,
    title: str,
    duration: Optional[float],
    content_type: str = "podcast",
    min_seconds: float = 18,
    max_seconds: float = 45,
) -> str:
    if content_type == "gameplay":
        prompt = GAMEPLAY_CLIP_DETECTION_PROMPT.format(
            min_seconds=min_seconds, max_seconds=max_seconds, max_clips=max_clips
        )
        prompt += f"\n\nVideo Title: {title}\n"
        if duration:
            prompt += (
                f"Total Duration: {duration:.1f} seconds "
                f"(all timestamps must fall between 00:00:00.000 and {seconds_to_timestamp(duration)}).\n"
            )
        return prompt + "Spread clips across the whole video. Order them from highest to lowest virality_score."

    prompt = GEMINI_CLIP_DETECTION_PROMPT.format(
        content_guidance=editorial.CONTENT_GUIDANCE.get(content_type, editorial.CONTENT_GUIDANCE["podcast"]),
        max_clips=max_clips, min_seconds=min_seconds, max_seconds=max_seconds,
    )
    if not word_timing:
        prompt += (
            "\nOMIT the \"words\" arrays entirely; give only caption lines "
            "(start_offset, end_offset, text) to keep the response compact."
        )
    prompt += f"\n\nVideo Title: {title}\n"
    if duration:
        prompt += (
            f"Total Duration: {duration:.1f} seconds "
            f"(all timestamps must fall between 00:00:00.000 and {seconds_to_timestamp(duration)}).\n"
            f"If the video is shorter than {min_seconds:g} seconds, return one clip covering the whole video.\n"
        )
    prompt += "Clips must not overlap each other. Spread them across the whole video."
    return prompt


def generate_clips(
    client: genai.Client,
    model_name: str,
    contents: list,
    media_resolution: Optional[types.MediaResolution] = None,
) -> List[dict]:
    # Overload (500/503) is usually transient; back off and retry. 429 is not retried:
    # on the free tier it is often a daily quota that only resets hours later.
    try:
        for attempt in range(5):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.2,
                        max_output_tokens=65536,
                        media_resolution=media_resolution,
                    ),
                )
                break
            except genai_errors.APIError as exc:
                if exc.code not in (500, 503) or attempt == 4:
                    raise
                time.sleep(5 * 2**attempt)
    except genai_errors.APIError as exc:
        raise HTTPException(status_code=502, detail=f"Gemini error ({model_name}): {exc.message}")

    try:
        clips = candidates.parse_gemini_clips(response.text or "")
    except candidates.MalformedResponse as exc:
        raise HTTPException(status_code=502, detail=f"Gemini ({model_name}) sent back no usable clips: {exc}")

    clips.sort(key=lambda c: c["virality_score"], reverse=True)
    for i, clip in enumerate(clips, start=1):
        clip["clip_id"] = i  # Gemini sometimes repeats ids across many clips
    return clips


# The Gemini Files API rejects files over 2 GB; leave headroom
GEMINI_MAX_UPLOAD_BYTES = 1_900 * 1024 * 1024
# At default resolution an hour of video is ~1M tokens (the whole context window);
# low resolution cuts that to roughly a third
GEMINI_LOW_RES_AFTER_SECONDS = 20 * 60


def make_gemini_proxy(source: Path) -> Path:
    """
    Small analysis-only copy for Gemini: 360p at 1 fps (Gemini samples 1 fps anyway) with
    mono audio. Timing is unchanged, so clip timestamps still match the original file.
    Only keyframes are decoded, which makes this fast even for hour-long 4K sources.
    """
    proxy = source.with_name(f"{source.stem}.gemini.mp4")
    if proxy.exists() and proxy.stat().st_size > 0:
        return proxy
    run_ffmpeg([
        "ffmpeg", "-y", "-skip_frame", "nokey", "-i", str(source),
        "-vf", "fps=1,scale=-2:360",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
        "-c:a", "aac", "-b:a", "48k", "-ac", "1",
        "-movflags", "+faststart", str(proxy),
    ])
    return proxy


def pad_gameplay_clips(clips: List[dict], duration: Optional[float]) -> List[dict]:
    """Widens each clip by GAMEPLAY_PAD_SECONDS on both sides, inside the video."""
    for clip in clips:
        start = edits.parse_seconds(clip["start_time"])
        end = edits.parse_seconds(clip["end_time"])
        if start is None or end is None or end <= start:
            continue
        start = max(0.0, start - GAMEPLAY_PAD_SECONDS)
        end = end + GAMEPLAY_PAD_SECONDS
        if duration:
            end = min(duration, end)
        clip["start_time"] = seconds_to_timestamp(start)
        clip["end_time"] = seconds_to_timestamp(end)
        clip["duration_seconds"] = round(end - start, 3)
        clip["transcript_lines"] = []
    return clips


def store_upload(video: UploadFile) -> tuple:
    """Saves an uploaded video under UPLOAD_DIR (size-limited, checked); returns (video_id, path)."""
    try:
        return storage.store_video(video.file, video.filename or "")
    except storage.StorageError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))


def resolve_source(video: Optional[UploadFile], video_id: Optional[str]) -> tuple:
    """Accepts a fresh upload or the id of a stored/imported video; returns (video_id, path, name)."""
    if video is not None:
        new_id, path = store_upload(video)
        return new_id, path, video.filename or "Uploaded video"
    if video_id:
        if not VIDEO_ID_PATTERN.match(video_id) or not (UPLOAD_DIR / video_id).exists():
            raise HTTPException(
                status_code=404,
                detail="This video is no longer on the server (files are removed after a while). Add it again.",
            )
        storage.touch(UPLOAD_DIR / video_id)
        return video_id, UPLOAD_DIR / video_id, video_id
    raise HTTPException(status_code=400, detail="Provide either `video` or `video_id`.")


def resolve_model(requested: Optional[str]) -> str:
    """The model the user chose; GEMINI_MODEL is only the default when they chose none."""
    return (requested or "").strip() or os.environ.get("GEMINI_MODEL") or "gemini-flash-latest"


def run_ffmpeg(cmd: List[str], cwd: Optional[Path] = None) -> None:
    """Runs FFmpeg; failures become a 500 with the useful tail of FFmpeg's own message."""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, errors="replace")
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="FFmpeg isn't installed on the server (or not on PATH).")
    if proc.returncode != 0:
        lines = [l for l in proc.stderr.strip().splitlines() if l.strip()]
        # The last lines say what went wrong; the banner and stream dump before them don't
        log.warning("ffmpeg failed code=%s tail=%s", proc.returncode, " | ".join(lines[-3:])[:500])
        raise HTTPException(
            status_code=500,
            detail="FFmpeg failed: " + "\n".join(lines[-8:])[-1500:],
        )


def probe_rotation(stream: dict) -> int:
    """Display rotation in degrees (0, 90, 180, 270) from a display matrix or a rotate tag."""
    for side in stream.get("side_data_list") or []:
        if "rotation" in side:
            try:
                return int(round(float(side["rotation"]))) % 360
            except (TypeError, ValueError):
                pass
    try:
        return int((stream.get("tags") or {}).get("rotate", 0)) % 360
    except (TypeError, ValueError):
        return 0


def probe_video_stream(path: Path) -> tuple:
    """
    Returns (width, height, fps_expr) of the first video stream as it is DISPLAYED: phone
    footage stored 1920x1080 with a 90/270 degree rotation tag is reported as 1080x1920.
    FFmpeg rotates frames on decode, so every crop/fit calculation must use these sizes.
    """
    proc = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height,r_frame_rate:stream_side_data=rotation:stream_tags=rotate",
            "-of", "json",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    try:
        stream = json.loads(proc.stdout)["streams"][0]
        fps = stream.get("r_frame_rate") or "30"
        width, height = int(stream["width"]), int(stream["height"])
    except (ValueError, KeyError, IndexError, TypeError):
        return 1920, 1080, "30"
    if probe_rotation(stream) in (90, 270):
        width, height = height, width
    return width, height, fps


def probe_duration_seconds(path: Path) -> float:
    proc = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    try:
        return float(proc.stdout.strip())
    except ValueError:
        return 0.0


def seconds_to_timestamp(total: float) -> str:
    safe = max(0.0, total)
    hrs = int(safe // 3600)
    mins = int((safe % 3600) // 60)
    secs = safe % 60
    return f"{hrs:02d}:{mins:02d}:{secs:06.3f}"


class WordTimingModel(BaseModel):
    word: str
    start_time: float
    end_time: float


class TranscriptLineModel(BaseModel):
    start_offset: float
    end_offset: float
    text: str
    words: Optional[List[WordTimingModel]] = None


NUMBER_PATTERN = re.compile(r"[\d$%€£]")
PRESET_ACTIVE_COLORS = {"Hormozi Pop": "#FFFF00", "Cyber Neon": "#00FFFF", "Red Highlight": "#FF0000"}
# Bundled (open licence) so captions look the same in Docker and the desktop app
CAPTION_FONTS = ("Anton", "Bebas Neue", "Archivo Black", "Poppins ExtraBold", "Bangers", "Lilita One",
                 "Impact", "Arial Black")
# ASS sizes text by the font's line height, so fonts with tall line spacing look small:
# scale each to Impact's capital height (the original caption look)
FONT_SCALE = {"Anton": 1.31, "Bebas Neue": 1.2, "Archivo Black": 1.27, "Poppins ExtraBold": 1.61,
              "Bangers": 1.58, "Lilita One": 1.05, "Impact": 1.0, "Arial Black": 1.28}
CAPTION_POSITIONS = {"bottom": 14, "lower": 30, "middle": 46, "top": 72}  # % of the video area, from the bottom
CORNER_ALIGN = {"top-left": 7, "top-right": 9, "bottom-left": 1, "bottom-right": 3, "center": 5}
FONTS_DIR = next(
    (p for p in (Path(os.environ.get("CLIPPERX_FONTS_DIR") or "-"), Path(__file__).resolve().parent.parent / "fonts")
     if p.is_dir()),
    Path("-"),
)


def ass_color(hex_color: str, alpha: int = 0) -> str:
    """'#RRGGBB' to ASS '&HAABBGGRR' (ASS is blue-green-red, alpha 0 is opaque)."""
    h = (hex_color or "").lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", h):
        h = "FFFFFF"
    return f"&H{alpha:02X}{h[4:6]}{h[2:4]}{h[0:2]}".upper()


class CaptionStyle(BaseModel):
    """How captions look; every field has a default so a partial JSON object works."""
    font: str = "Anton"
    size: float = Field(1.0, ge=0.5, le=1.8)  # multiple of the default size
    text_color: str = "#FFFFFF"  # words not yet spoken (karaoke) / every word (no animation)
    active_color: str = ""  # spoken / current word; empty takes the caption preset's colour
    highlight_color: str = "#3DDC84"  # numbers, money, names and brands
    outline_color: str = "#000000"
    uppercase: bool = True
    words_per_line: int = Field(0, ge=0, le=12)  # 0 = edits.DEFAULT_WORDS_PER_LINE (2-4, balanced)
    animation: str = "karaoke"  # karaoke | pop | none
    position: str = "lower"  # bottom | lower | middle | top
    y: Optional[float] = Field(None, ge=3, le=95)  # custom height, % of the video area from the bottom
    box: bool = False  # a dark box behind each line

    def font_name(self) -> str:
        return self.font if self.font in CAPTION_FONTS else "Anton"


def parse_caption_style(raw: str, preset: str) -> CaptionStyle:
    try:
        style = CaptionStyle(**json.loads(raw or "{}"))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"caption_style isn't valid: {exc}")
    if not style.active_color:
        style.active_color = PRESET_ACTIVE_COLORS.get(preset, "#FFFF00")
    if style.animation not in ("karaoke", "pop", "none"):
        style.animation = "karaoke"
    return style


def _ass_text(text: str) -> str:
    """Plain text safe for an ASS event: braces would start override tags."""
    return text.replace("{", "(").replace("}", ")").replace("\\", "/").replace("\n", " ").strip()


def _is_keyword(word: str, terms: set) -> bool:
    bare = re.sub(r"[^\w$%€£']", "", word).lower()
    return bool(NUMBER_PATTERN.search(word)) or (bare and bare in terms)


def keyword_terms(highlight_terms: Optional[List[str]]) -> set:
    return {
        re.sub(r"[^\w$%€£']", "", part).lower()
        for term in (highlight_terms or [])
        for part in term.split()
        if len(part) > 2
    }


def fmt_ass_time(seconds: float) -> str:
    safe = max(0.0, seconds)
    hrs = int(safe // 3600)
    mins = int((safe % 3600) // 60)
    secs = safe % 60
    return f"{hrs}:{mins:02d}:{secs:05.2f}"


def _text_lines(text: str, font_size: int, box_width: int) -> int:
    """Roughly how many lines `text` wraps to: bold display fonts run about 0.55 em per character."""
    per_line = max(8, int(box_width / (font_size * 0.55)))
    return max(1, -(-len(text) // per_line))


def generate_ass_subtitles(
    transcript_lines: List[dict],
    output_ass_path: Path,
    preset: str = "Hormozi Pop",
    width: int = 1080,
    height: int = 1920,
    margin_v: int = 480,
    highlight_terms: Optional[List[str]] = None,
    hook_text: str = "",
    hook_seconds: float = 3.0,
    hook_margin_top: int = 160,
    style: Optional[CaptionStyle] = None,
    title_text: str = "",
    watermark_text: str = "",
    watermark_position: str = "bottom-right",
    watermark_margin: tuple = (60, 60),  # (from the top, from the bottom) in pixels
    end_text: str = "",
    end_seconds: float = 3.0,
    duration: float = 0.0,
) -> None:
    """
    Writes an Advanced SubStation Alpha (.ASS) file with every text element of the clip:
    - captions `margin_v` from the bottom, animated karaoke (\\k fill), pop (current word
      grows) or none; numbers, money and `highlight_terms` (names, brands) in a highlight colour
    - `title_text`: a boxed title at the top for the whole clip; `hook_text` boxed below it
      (or at the top) for the first `hook_seconds`
    - `watermark_text` (an @handle) small and semi-transparent in a corner
    - `end_text`: an end card over a dimmed frame for the last `end_seconds` of `duration`
    """
    style = style or parse_caption_style("{}", preset)
    font = style.font_name()
    unit = min(width, height) / 1080 * FONT_SCALE.get(font, 1.0)
    font_size = round(72 * unit * style.size)
    outline = max(3, round(5 * min(width, height) / 1080 * style.size))
    side = round(width * 0.055)
    hook_size = round(72 * unit * 0.95)
    title_size = round(72 * unit * 0.8)
    mark_size = round(72 * unit * 0.5)
    end_size = round(72 * unit * 1.2)
    text_c, active_c = ass_color(style.text_color), ass_color(style.active_color)
    key_c, outline_c = ass_color(style.highlight_color), ass_color(style.outline_color)
    terms = keyword_terms(highlight_terms)
    # Karaoke shows SecondaryColour before a word is said and PrimaryColour after
    primary, secondary = (active_c, text_c) if style.animation == "karaoke" else (text_c, text_c)
    border, back = (3, "&H66000000") if style.box else (1, "&H80000000")

    title_top = hook_margin_top
    if title_text.strip():
        lines = _text_lines(title_text, title_size, width - 2 * side)
        hook_margin_top = title_top + round(lines * title_size * 1.25 + title_size * 0.9)
    mark_align = CORNER_ALIGN.get(watermark_position, 3)
    mark_v = watermark_margin[0] if mark_align in (7, 9) else watermark_margin[1]

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font},{font_size},{primary},{secondary},{outline_c},{back},-1,0,0,0,100,100,0,0,{border},{outline},2,2,{side},{side},{margin_v},1
Style: Hook,{font},{hook_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,3,{round(hook_size * 0.28)},0,8,{side},{side},{hook_margin_top},1
Style: Title,{font},{title_size},&H00000000,&H00000000,&H00FFFFFF,&H00FFFFFF,-1,0,0,0,100,100,0,0,3,{round(title_size * 0.3)},0,8,{side},{side},{title_top},1
Style: Mark,{font},{mark_size},&H70FFFFFF,&H70FFFFFF,&H90000000,&H00000000,-1,0,0,0,100,100,1,0,1,{max(1, round(2 * unit))},0,{mark_align},{side},{side},{mark_v},1
Style: End,{font},{end_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,{max(3, round(6 * unit))},0,5,{side},{side},0,1
Style: Shade,Arial,10,&H50000000,&H50000000,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    end_start = max(0.0, duration - end_seconds) if end_text.strip() and duration else None
    caption_end = end_start if end_start is not None else float("inf")
    full = fmt_ass_time(duration or 24 * 3600)
    events: List[str] = []
    if title_text.strip():
        events.append(f"Dialogue: 1,{fmt_ass_time(0)},{full},Title,,0,0,0,,{_ass_text(title_text)}")
    if hook_text.strip():
        events.append(
            f"Dialogue: 1,{fmt_ass_time(0)},{fmt_ass_time(hook_seconds)},Hook,,0,0,0,,{_ass_text(hook_text)}"
        )
    if watermark_text.strip():
        events.append(f"Dialogue: 4,{fmt_ass_time(0)},{full},Mark,,0,0,0,,{_ass_text(watermark_text)}")
    if end_start is not None:
        shade = f"{{\\p1}}m 0 0 l {width} 0 {width} {height} 0 {height}{{\\p0}}"
        fade = "{\\fad(250,0)}"
        events.append(f"Dialogue: 2,{fmt_ass_time(end_start)},{full},Shade,,0,0,0,,{fade}{shade}")
        events.append(
            f"Dialogue: 3,{fmt_ass_time(end_start)},{full},End,,0,0,0,,{fade}{_ass_text(end_text)}"
        )

    def show(word: str) -> str:
        text = _ass_text(word)
        return text.upper() if style.uppercase else text

    def colored(word: str, color: str, base: str) -> str:
        # Both karaoke colours set, so the word keeps its colour before and after it's said
        return f"{{\\1c{color}\\2c{color}}}{show(word)}{{\\1c{base}\\2c{secondary}}}"

    for line in transcript_lines:
        start, end = line["start_offset"], min(line["end_offset"], caption_end)
        if end - start < 0.05:
            continue
        words = line.get("words") or []
        if not words:
            events.append(
                f"Dialogue: 0,{fmt_ass_time(start)},{fmt_ass_time(end)},Default,,0,0,0,,{show(line['text'])}"
            )
            continue
        if style.animation == "pop":
            # One event per word: the line stays, the current word takes the active colour and pops
            for i, w in enumerate(words):
                w_start = start if i == 0 else w["start_time"]
                w_end = min(words[i + 1]["start_time"] if i + 1 < len(words) else end, caption_end)
                if w_end - w_start < 0.02:
                    continue
                tokens = []
                for j, other in enumerate(words):
                    if j == i:
                        pop = "\\fscx80\\fscy80\\t(0,90,\\fscx112\\fscy112)\\t(90,170,\\fscx100\\fscy100)"
                        tokens.append(f"{{\\1c{active_c}{pop}}}{show(other['word'])}{{\\1c{text_c}\\fscx100\\fscy100}}")
                    elif _is_keyword(other["word"], terms):
                        tokens.append(colored(other["word"], key_c, text_c))
                    else:
                        tokens.append(show(other["word"]))
                events.append(
                    f"Dialogue: 0,{fmt_ass_time(w_start)},{fmt_ass_time(w_end)},Default,,0,0,0,,{' '.join(tokens)}"
                )
            continue
        tokens = []
        # Karaoke: each word's highlight starts at its spoken time. Durations come from
        # cumulative centiseconds since the line start, so gaps between words are included
        # and rounding never drifts; a leading gap becomes an empty syllable.
        marks = [round((w["start_time"] - start) * 100) for w in words]
        marks.append(max(marks[-1] + 1, round((words[-1]["end_time"] - start) * 100)))
        for i, w in enumerate(words):
            word = colored(w["word"], key_c, primary) if _is_keyword(w["word"], terms) else show(w["word"])
            if style.animation == "karaoke":
                lead = f"{{\\k{marks[0]}}}" if i == 0 and marks[0] > 0 else ""
                word = f"{lead}{{\\k{max(1, marks[i + 1] - marks[i])}}}{word}"
            tokens.append(word)
        events.append(
            f"Dialogue: 0,{fmt_ass_time(start)},{fmt_ass_time(end)},Default,,0,0,0,,{' '.join(tokens)}"
        )

    output_ass_path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")


@app.get("/api/health")
async def health_check():
    ffmpeg_bin = shutil.which("ffmpeg")
    return {
        "status": "ok",
        "service": "clipperx-fastapi-worker",
        "ffmpeg_available": bool(ffmpeg_bin),
        "ffmpeg_path": ffmpeg_bin,
        "apiKeyConfigured": bool(os.environ.get("GEMINI_API_KEY")),
        "openrouterKeyConfigured": bool(os.environ.get("OPENROUTER_API_KEY")),
        "whisperModel": transcript_pipeline.WHISPER_MODEL,
        "defaultOpenrouterModel": transcript_pipeline.DEFAULT_OPENROUTER_MODEL,
    }


@app.post("/api/analyze-video")
def analyze_uploaded_video(
    video: Optional[UploadFile] = File(None),
    video_id: Optional[str] = Form(None),
    selectedModel: str = Form(""),
    max_clips: int = Form(10),
    content_type: str = Form("podcast"),  # "gameplay": no speech, pick on-screen events
    min_seconds: float = Form(transcript_pipeline.MIN_CLIP_SECONDS),
    max_seconds: float = Form(transcript_pipeline.MAX_CLIP_SECONDS),
):
    """
    Uploads the real video to the Gemini Files API, detects viral clips with word-level
    timing, and keeps a local copy so /api/render can cut it by `video_id`.
    """
    gameplay = content_type == "gameplay"
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise HTTPException(
            status_code=500,
            detail="GEMINI_API_KEY environment variable is not configured.",
        )

    video_id, stored_path, source_name = resolve_source(video, video_id)
    duration = probe_duration_seconds(stored_path)
    client = genai.Client(api_key=api_key)
    model_name = resolve_model(selectedModel)
    max_clips = max(1, min(MAX_CLIPS_LIMIT, max_clips))

    long_video = bool(duration and duration > GEMINI_LOW_RES_AFTER_SECONDS)
    upload_path = stored_path
    if long_video or stored_path.stat().st_size > GEMINI_MAX_UPLOAD_BYTES:
        upload_path = make_gemini_proxy(stored_path)
        if upload_path.stat().st_size > GEMINI_MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail="This video is too large for Gemini even after compressing. "
                "Use the Transcript engine instead.",
            )
        mime_type = "video/mp4"
    else:
        mime_type = (video.content_type if video else None) or (
            mimetypes.guess_type(stored_path.name)[0] or "video/mp4"
        )

    jobs.report("upload", None, "Sending the video to Gemini")
    try:
        gemini_file = client.files.upload(file=str(upload_path), config={"mime_type": mime_type})
    except genai_errors.APIError as exc:
        raise HTTPException(status_code=502, detail=f"Gemini upload failed: {exc.message}")
    try:
        deadline = time.time() + 900
        while gemini_file.state and gemini_file.state.name == "PROCESSING":
            if time.time() > deadline:
                raise HTTPException(status_code=504, detail="Gemini file processing timed out.")
            jobs.report("upload", None, "Gemini is processing the video")
            time.sleep(3)
            try:
                gemini_file = client.files.get(name=gemini_file.name)
            except genai_errors.APIError as exc:
                raise HTTPException(status_code=502, detail=f"Gemini error: {exc.message}")
        if gemini_file.state and gemini_file.state.name == "FAILED":
            raise HTTPException(status_code=502, detail="Gemini could not process this video.")

        jobs.report("rank", None, "Gemini is watching the video and choosing moments")
        prompt = build_clip_prompt(
            max_clips=max_clips,
            word_timing=max_clips <= WORD_TIMING_CLIP_LIMIT,
            title=source_name,
            duration=duration,
            content_type=content_type,
            min_seconds=min_seconds,
            max_seconds=max_seconds,
        )
        clips = generate_clips(
            client,
            model_name,
            [gemini_file, prompt],
            media_resolution=types.MediaResolution.MEDIA_RESOLUTION_LOW if long_video else None,
        )
        if gameplay:
            clips = pad_gameplay_clips(clips, duration)
    finally:
        try:
            client.files.delete(name=gemini_file.name)
        except Exception:
            pass
        if upload_path != stored_path:
            upload_path.unlink(missing_ok=True)

    return {
        "clips": clips,
        "model": model_name,
        "video_id": video_id,
        "duration_seconds": duration,
    }


@app.post("/api/analyze-gameplay")
def analyze_gameplay(
    video: Optional[UploadFile] = File(None),
    video_id: Optional[str] = Form(None),
    max_clips: int = Form(10),
    min_seconds: float = Form(15),
    max_seconds: float = Form(60),
):
    """
    Gameplay with no speech: finds action from loudness and motion spikes locally, then a
    free OpenRouter vision model (if a key is set) ranks and titles the candidates.
    """
    max_clips = max(1, min(MAX_CLIPS_LIMIT, max_clips))
    min_seconds = min(max(min_seconds, 5.0), 170.0)
    max_seconds = min(max(max_seconds, min_seconds + 5), 180.0)
    video_id, stored_path, _ = resolve_source(video, video_id)
    duration = probe_duration_seconds(stored_path)
    started = time.time()
    try:
        result = gameplay_highlights.analyze(
            stored_path, duration, max_clips, min_seconds, max_seconds
        )
    except gameplay_highlights.GameplayError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return {
        **result,
        "video_id": video_id,
        "duration_seconds": duration,
        "timings": {"analyze_seconds": round(time.time() - started, 1)},
    }


@app.post("/api/analyze-transcript")
def analyze_with_transcript(
    video: Optional[UploadFile] = File(None),
    video_id: Optional[str] = Form(None),
    llm_model: str = Form(transcript_pipeline.DEFAULT_OPENROUTER_MODEL),
    max_clips: int = Form(10),
    vocabulary: str = Form(""),  # names/terms, comma separated: guests, brands, shows
    min_seconds: float = Form(transcript_pipeline.MIN_CLIP_SECONDS),  # the campaign's clip length rules
    max_seconds: float = Form(transcript_pipeline.MAX_CLIP_SECONDS),
    content_type: str = Form("podcast"),
):
    """
    Transcribes the upload locally with Whisper, then lets an OpenRouter text model pick
    clips from the transcript. Captions use Whisper's measured word timings.
    """
    if not os.environ.get("OPENROUTER_API_KEY"):
        raise HTTPException(
            status_code=500,
            detail="OPENROUTER_API_KEY environment variable is not configured.",
        )
    max_clips = max(1, min(MAX_CLIPS_LIMIT, max_clips))
    min_seconds = min(max(min_seconds, 5.0), 170.0)
    max_seconds = min(max(max_seconds, min_seconds + 5), 180.0)
    video_id, stored_path, _ = resolve_source(video, video_id)
    duration = probe_duration_seconds(stored_path)
    workdir = Path(tempfile.mkdtemp(prefix="clipperx_transcribe_"))
    try:
        started = time.time()
        terms = transcript_pipeline.parse_vocabulary(vocabulary)
        segments = transcript_pipeline.cached_transcript(stored_path, terms)
        transcript_reused = segments is not None
        if segments is None:
            segments = transcript_pipeline.transcribe(stored_path, workdir, terms)
            transcript_pipeline.save_transcript(stored_path, segments, terms)
        transcribe_seconds = time.time() - started
        if not segments:
            raise HTTPException(status_code=422, detail="No speech was found in this video.")
        jobs.report("rank", None, "Choosing the strongest moments")
        started = time.time()
        notes: List[str] = []
        candidates, llm_model = transcript_pipeline.pick_clips(
            segments, max_clips, llm_model, min_seconds, max_seconds,
            content_type=content_type, notes=notes,
        )
        select_seconds = time.time() - started
        jobs.report("build", None, "Snapping clips to whole sentences")
        clips = transcript_pipeline.build_clips(
            candidates, segments, duration, min_seconds, max_seconds, max_count=max_clips
        )
    except transcript_pipeline.PipelineError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    if not clips:
        raise HTTPException(status_code=422, detail="The model found no usable clips in this video.")
    return {
        "clips": clips,
        "model": llm_model,
        "warnings": notes,
        "score_weights": editorial.load_weights(),
        "video_id": video_id,
        "duration_seconds": duration,
        "timings": {
            "transcribe_seconds": round(transcribe_seconds, 1),
            "transcript_reused": transcript_reused,
            "select_seconds": round(select_seconds, 1),
        },
    }


@app.post("/api/clips-from-timestamps")
def clips_from_timestamps(
    video: Optional[UploadFile] = File(None),
    video_id: Optional[str] = Form(None),
    timestamps: str = Form(...),  # one clip per line, e.g. "54:38 to 56:22 "hook line""
    vocabulary: str = Form(""),
):
    """
    Clips at the moments the user (or the campaign brief) gives, no AI picking. Only those
    parts are transcribed, unless the whole video's transcript is already saved.
    """
    moments = transcript_pipeline.parse_timestamps(timestamps)
    if not moments:
        raise HTTPException(status_code=400, detail="No timestamps found. Put each clip on its own line, like 54:38 to 56:22.")
    if len(moments) > MAX_CLIPS_LIMIT:
        raise HTTPException(status_code=400, detail=f"At most {MAX_CLIPS_LIMIT} clips at once.")
    video_id, stored_path, _ = resolve_source(video, video_id)
    duration = probe_duration_seconds(stored_path)
    late = [m for m in moments if duration and m["ranges"][0][0] >= duration]
    if late:
        raise HTTPException(
            status_code=400,
            detail=f"{len(late)} timestamp(s) start after the video ends ({seconds_to_timestamp(duration)[:8]}). "
                   "Check that you added the right video.",
        )
    terms = transcript_pipeline.parse_vocabulary(vocabulary)
    workdir = Path(tempfile.mkdtemp(prefix="clipperx_transcribe_"))
    try:
        started = time.time()
        segments = transcript_pipeline.cached_transcript(stored_path, terms)
        transcript_reused = segments is not None
        if segments is None:
            ranges = [r for m in moments for r in m["ranges"]]
            segments = transcript_pipeline.transcribe_ranges(stored_path, workdir, ranges, terms)
        clips = transcript_pipeline.build_timestamp_clips(moments, segments, duration)
    except transcript_pipeline.PipelineError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return {
        "clips": clips,
        "model": "your timestamps",
        "video_id": video_id,
        "duration_seconds": duration,
        "timings": {"transcribe_seconds": round(time.time() - started, 1), "transcript_reused": transcript_reused},
    }


# --- Uploads and background analysis jobs -------------------------------------------------

@app.post("/api/uploads")
def upload_video(video: UploadFile = File(...)):
    """Stores a source video (size-limited and checked) so jobs and renders can use its id."""
    video_id, path, name = resolve_source(video, None)
    return {"video_id": video_id, "name": name, "duration_seconds": probe_duration_seconds(path)}


ANALYSIS_ENGINES = ("transcript", "timestamps", "gameplay", "gemini")


def _job_error(exc: Exception) -> tuple:
    if isinstance(exc, HTTPException):
        return exc.status_code, str(exc.detail)
    if isinstance(exc, transcript_pipeline.PipelineError):
        return 502, str(exc)
    if isinstance(exc, gameplay_highlights.GameplayError):
        return 422, str(exc)
    log.exception("unexpected job error", exc_info=exc)
    return 500, f"Something went wrong on the server: {type(exc).__name__}: {exc}"[:400]


@app.post("/api/jobs/analyze")
def start_analysis_job(
    request: Request,
    video_id: str = Form(...),
    engine: str = Form("transcript"),  # transcript | timestamps | gameplay | gemini
    max_clips: int = Form(10),
    min_seconds: float = Form(transcript_pipeline.MIN_CLIP_SECONDS),
    max_seconds: float = Form(transcript_pipeline.MAX_CLIP_SECONDS),
    llm_model: str = Form(""),
    vocabulary: str = Form(""),
    timestamps: str = Form(""),
    selectedModel: str = Form(""),
    content_type: str = Form("podcast"),
):
    """
    Starts clip analysis of an uploaded/imported video in the background and returns its job
    id at once. Poll GET /api/jobs/{job_id}; the finished job's `result` is the same object the
    matching /api/analyze-* endpoint returns.
    """
    if engine not in ANALYSIS_ENGINES:
        raise HTTPException(status_code=400, detail=f"engine must be one of {', '.join(ANALYSIS_ENGINES)}.")
    resolve_source(None, video_id)  # fail fast on an unknown/expired id
    llm_model = llm_model or transcript_pipeline.DEFAULT_OPENROUTER_MODEL

    def work():
        if engine == "timestamps":
            return clips_from_timestamps(video=None, video_id=video_id, timestamps=timestamps, vocabulary=vocabulary)
        if engine == "gameplay":
            return analyze_gameplay(video=None, video_id=video_id, max_clips=max_clips,
                                    min_seconds=min_seconds, max_seconds=max_seconds)
        if engine == "gemini":
            return analyze_uploaded_video(video=None, video_id=video_id, selectedModel=selectedModel,
                                          max_clips=max_clips, content_type=content_type,
                                          min_seconds=min_seconds, max_seconds=max_seconds)
        return analyze_with_transcript(video=None, video_id=video_id, llm_model=llm_model,
                                       max_clips=max_clips, vocabulary=vocabulary,
                                       min_seconds=min_seconds, max_seconds=max_seconds,
                                       content_type=content_type)

    dedupe = json.dumps([video_id, engine, max_clips, min_seconds, max_seconds, llm_model, vocabulary,
                         timestamps, selectedModel, content_type])
    job = jobs.manager.submit("analyze", owner_of(request), dedupe, work, _job_error)
    return job.public()


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str, request: Request):
    job = jobs.manager.get(job_id, owner_of(request))
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job (finished jobs are kept for an hour).")
    return job.public()


@app.delete("/api/jobs/{job_id}")
def cancel_job(job_id: str, request: Request):
    job = jobs.manager.cancel(job_id, owner_of(request))
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job.")
    return job.public()


@app.post("/api/downloads/{job_id}/import")
def import_download(job_id: str):
    """Turns a finished link download into a stored video usable by analyze/render endpoints."""
    job = downloads.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown download.")
    if job.status != "done" or not job.path or not job.path.exists():
        raise HTTPException(status_code=409, detail="This download isn't finished.")

    suffix = job.path.suffix.lower().lstrip(".")
    if suffix in ("mp4", "mov", "webm", "mkv"):
        video_id = f"{uuid.uuid4().hex}.{suffix}"
        shutil.move(str(job.path), UPLOAD_DIR / video_id)
    else:
        # .flv, .ts, .3gp etc.: rewrap the same streams in MP4 without re-encoding
        video_id = f"{uuid.uuid4().hex}.mp4"
        run_ffmpeg(["ffmpeg", "-y", "-i", str(job.path), "-c", "copy", str(UPLOAD_DIR / video_id)])
        job.path.unlink(missing_ok=True)
    title = job.title
    downloads.remove(job_id)
    return {
        "video_id": video_id,
        "title": title,
        "duration_seconds": probe_duration_seconds(UPLOAD_DIR / video_id),
    }


app.include_router(build_download_router(downloads), prefix="/api/downloads")


@app.post("/api/analyze-url")
def analyze_youtube_url(
    url: str = Form(...),
    selectedModel: str = Form(""),
    max_clips: int = Form(10),
    content_type: str = Form("podcast"),
    min_seconds: float = Form(transcript_pipeline.MIN_CLIP_SECONDS),
    max_seconds: float = Form(transcript_pipeline.MAX_CLIP_SECONDS),
):
    """
    Detects clips in a public YouTube video. Gemini fetches the video itself, so nothing is
    downloaded here and there is no `video_id`: rendering needs the file to be uploaded.
    """
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise HTTPException(
            status_code=500,
            detail="GEMINI_API_KEY environment variable is not configured.",
        )
    if not YOUTUBE_URL_PATTERN.match(url.strip()):
        raise HTTPException(status_code=400, detail="Only public YouTube video links are supported.")

    client = genai.Client(api_key=api_key)
    model_name = resolve_model(selectedModel)
    max_clips = max(1, min(MAX_CLIPS_LIMIT, max_clips))
    prompt = build_clip_prompt(
        max_clips=max_clips,
        word_timing=max_clips <= WORD_TIMING_CLIP_LIMIT,
        title=url.strip(),
        duration=None,
        content_type=content_type,
        min_seconds=min_seconds,
        max_seconds=max_seconds,
    )
    video_part = types.Part(file_data=types.FileData(file_uri=url.strip()))
    clips = generate_clips(client, model_name, [video_part, prompt])
    if content_type == "gameplay":
        clips = pad_gameplay_clips(clips, None)
    return {"clips": clips, "model": model_name, "video_id": None}


# Output canvases per aspect ratio
CANVAS_SIZES = {"9:16": (1080, 1920), "4:5": (1080, 1350), "1:1": (1080, 1080), "16:9": (1920, 1080)}
IMAGE_TYPES = (".png", ".jpg", ".jpeg", ".webp")
MAX_IMAGE_BYTES = 10 * 1024 * 1024
# Corners, plus centred spots for watermarks a campaign wants "away from the corners"
LOGO_POSITIONS = ("top-left", "top-right", "bottom-left", "bottom-right", "top-center", "center", "bottom-center")


def even(value: float) -> int:
    return max(2, int(round(value / 2)) * 2)


def store_image(upload: Optional[UploadFile], workdir: Path, name: str) -> Optional[Path]:
    """Saves a banner/logo upload; returns its path, or None when nothing was sent."""
    if upload is None or not upload.filename:
        return None
    suffix = Path(upload.filename).suffix.lower()
    if suffix not in IMAGE_TYPES:
        raise HTTPException(status_code=400, detail=f"{name.title()} must be a PNG, JPG or WebP image.")
    path = workdir / f"{name}{suffix}"
    with path.open("wb") as f:
        shutil.copyfileobj(upload.file, f)
    if path.stat().st_size > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=400, detail=f"{name.title()} image is over 10 MB.")
    return path


def save_to_output(rendered: Path, output_dir: Path, filename: str) -> Path:
    """Moves a render into the desktop app's clips folder under a safe, unused name."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", Path(filename).name).strip(" .") or "clip.mp4"
    if not name.lower().endswith(".mp4"):
        name += ".mp4"
    output_dir.mkdir(parents=True, exist_ok=True)
    dest = output_dir / name
    n = 1
    while dest.exists():
        dest = output_dir / f"{Path(name).stem} ({n}).mp4"
        n += 1
    shutil.move(str(rendered), dest)
    return dest


BROLL_VIDEO_TYPES = (".mp4", ".mov", ".webm", ".mkv")
MAX_BROLL_ITEMS = 12


def store_broll(files: List[UploadFile], spec_json: str, workdir: Path) -> List[dict]:
    """Pairs each uploaded B-roll file with its {start, duration, mode} from `spec_json`."""
    try:
        specs = json.loads(spec_json or "[]")
    except ValueError:
        raise HTTPException(status_code=400, detail="broll_json isn't valid JSON.")
    files = [f for f in files if f is not None and f.filename]
    if len(files) != len(specs):
        raise HTTPException(status_code=400, detail="Send one broll_json entry per B-roll file.")
    if len(files) > MAX_BROLL_ITEMS:
        raise HTTPException(status_code=400, detail=f"At most {MAX_BROLL_ITEMS} B-roll inserts per clip.")
    items = []
    for i, (upload, spec) in enumerate(zip(files, specs)):
        suffix = Path(upload.filename).suffix.lower()
        if suffix not in IMAGE_TYPES + BROLL_VIDEO_TYPES:
            raise HTTPException(status_code=400, detail=f"B-roll {upload.filename} must be an image or a video.")
        path = workdir / f"broll{i}{suffix}"
        with path.open("wb") as f:
            shutil.copyfileobj(upload.file, f)
        try:
            start = max(0.0, float(spec.get("start", 0)))
            duration = min(max(float(spec.get("duration", 2.5)), 0.5), 15.0)
        except (TypeError, ValueError, AttributeError):
            raise HTTPException(status_code=400, detail="B-roll start/duration must be numbers.")
        items.append({
            "path": path, "start": start, "duration": duration,
            "mode": "pip" if spec.get("mode") == "pip" else "full",
            "is_image": suffix in IMAGE_TYPES,
        })
    return items


def fit_inside(src_w: int, src_h: int, box_w: int, box_h: int) -> tuple:
    scale = min(box_w / src_w, box_h / src_h)
    return even(src_w * scale), even(src_h * scale)


def probe_has_audio(path: Path) -> bool:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True,
    )
    return bool(proc.stdout.strip())


def fps_value(fps_expr: str) -> float:
    try:
        num, _, den = str(fps_expr).partition("/")
        value = float(num) / float(den or 1)
        return value if 1 <= value <= 240 else 30.0
    except (ValueError, ZeroDivisionError):
        return 30.0


# --- Saved campaign files (music, intros, outros) and campaign presets --------------------

ASSET_DIR = config.ASSET_DIR
CLIENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def owner_of(request: Request) -> str:
    """
    Whose presets/jobs these are: the browser's random client id (X-ClipperX-Client, kept in
    its local storage) or, without one, the caller's key/IP. The desktop app has one user.
    """
    client = request.headers.get("x-clipperx-client", "")
    if CLIENT_ID_PATTERN.match(client):
        return "client:" + client
    return security.client_identity(request)


def presets_path(request: Request) -> Path:
    if config.PRESETS_FILE:  # desktop: one user, one file
        return Path(config.PRESETS_FILE)
    digest = hashlib.sha256(owner_of(request).encode()).hexdigest()[:32]
    return config.PRESETS_DIR / f"{digest}.json"
AUDIO_TYPES = (".mp3", ".m4a", ".aac", ".wav", ".ogg", ".opus", ".flac")
ASSET_ID_PATTERN = re.compile(r"^[0-9a-f]{32}\.[a-z0-9]{2,5}$")
MAX_ASSET_BYTES = 500 * 1024 * 1024
MAX_PRESETS_BYTES = 40 * 1024 * 1024


@app.post("/api/assets")
def upload_asset(file: UploadFile = File(...)):
    """Keeps a campaign file (music, intro/outro video, image) so renders can refer to it by id."""
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in IMAGE_TYPES + BROLL_VIDEO_TYPES + AUDIO_TYPES:
        raise HTTPException(status_code=400, detail="Send an image, a video or an audio file.")
    ASSET_DIR.mkdir(parents=True, exist_ok=True)
    tmp = ASSET_DIR / f"upload-{uuid.uuid4().hex}{suffix}"
    digest, size = hashlib.sha256(), 0
    with tmp.open("wb") as f:
        while chunk := file.file.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_ASSET_BYTES:
                f.close()
                tmp.unlink(missing_ok=True)
                raise HTTPException(status_code=400, detail="That file is over 500 MB.")
            digest.update(chunk)
            f.write(chunk)
    asset_id = f"{digest.hexdigest()[:32]}{suffix}"
    dest = ASSET_DIR / asset_id
    if dest.exists():
        tmp.unlink(missing_ok=True)  # the same file was saved before
    else:
        tmp.replace(dest)
    return {"asset_id": asset_id, "name": file.filename, "bytes": size}


def asset_path(asset_id: str, kinds: tuple, label: str) -> Optional[Path]:
    if not asset_id:
        return None
    path = ASSET_DIR / asset_id
    if not ASSET_ID_PATTERN.match(asset_id) or not path.exists():
        raise HTTPException(status_code=404, detail=f"The {label} file is missing; add it again.")
    storage.touch(path)
    if path.suffix not in kinds:
        raise HTTPException(status_code=400, detail=f"The {label} must be a {'video' if kinds == BROLL_VIDEO_TYPES else 'audio'} file.")
    return path


@app.get("/api/assets/{asset_id}")
def get_asset(asset_id: str):
    path = ASSET_DIR / asset_id
    if not ASSET_ID_PATTERN.match(asset_id) or not path.exists():
        raise HTTPException(status_code=404, detail="Unknown asset.")
    return FileResponse(path, media_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream")


@app.get("/api/presets")
def list_presets(request: Request):
    try:
        return json.loads(presets_path(request).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"presets": []}


@app.put("/api/presets")
async def save_presets(request: Request):
    """Replaces the saved campaign presets: {"presets": [{"name": ..., ...settings}]}."""
    body = await request.body()
    if len(body) > MAX_PRESETS_BYTES:
        raise HTTPException(status_code=400, detail="Presets are too large; use smaller banner/logo images.")
    try:
        data = json.loads(body)
        assert isinstance(data.get("presets"), list)
    except (ValueError, AssertionError, AttributeError):
        raise HTTPException(status_code=400, detail='Send {"presets": [...]}.')
    target = presets_path(request)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    tmp.replace(target)
    return {"saved": len(data["presets"])}


# --- Rendering ---------------------------------------------------------------------------

COLOR_FILTERS = {
    "none": "",
    "warm": "colorbalance=rs=0.06:gs=0.01:bs=-0.06,eq=saturation=1.08",
    "cool": "colorbalance=rs=-0.05:bs=0.06,eq=saturation=1.04",
    "contrast": "eq=contrast=1.12:saturation=1.15",
    "vivid": "eq=contrast=1.05:saturation=1.35",
    "cinematic": "eq=contrast=1.08:saturation=0.88,colorbalance=rh=0.04:bh=-0.04:rs=-0.02:bs=0.04",
    "bw": "hue=s=0,eq=contrast=1.1",
}
WATERMARK_POSITIONS = tuple(CORNER_ALIGN)


def extend_from_transcript(input_path: Path, vocabulary: List[str], words: List[dict],
                           start_s: float, end_s: float, new_start: float, new_end: float) -> List[dict]:
    """
    Adds caption words for time a trim added before/after the original clip, from the saved
    transcript (the clip only carries its own words). Words the user edited stay as they are.
    """
    if new_start >= start_s and new_end <= end_s:
        return words
    segments = transcript_pipeline.cached_transcript(input_path, vocabulary or None) or []
    extra = []
    for seg in segments:
        for w in seg.get("words") or []:
            outside = (new_start <= w["start"] < start_s) or (end_s < w["end"] <= new_end)
            if outside:
                extra.append({"word": w["word"].strip(), "start_time": round(w["start"] - new_start, 3),
                              "end_time": round(w["end"] - new_start, 3)})
    return sorted(words + extra, key=lambda w: w["start_time"])


def add_intro_outro(main: Path, intro: Optional[Path], outro: Optional[Path], workdir: Path,
                    W: int, H: int, fps: float) -> Path:
    """Joins intro + clip + outro, each scaled to the canvas; silent parts get silent audio."""
    parts = [p for p in (intro, main, outro) if p]
    inputs, chains, n = [], [], len(parts)
    for i, part in enumerate(parts):
        inputs += ["-i", str(part)]
    labels = []
    extra = n
    for i, part in enumerate(parts):
        chains.append(
            f"[{i}:v]scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,"
            f"setsar=1,fps={fps:.3f},format=yuv420p[v{i}]"
        )
        if probe_has_audio(part):
            audio = f"[{i}:a]"
        else:
            inputs += ["-f", "lavfi", "-t", f"{probe_duration_seconds(part):.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
            audio = f"[{extra}:a]"
            extra += 1
        chains.append(f"{audio}aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}]")
        labels.append(f"[v{i}][a{i}]")
    chains.append(f"{''.join(labels)}concat=n={n}:v=1:a=1[v][a]")
    joined = workdir / "joined.mp4"
    run_ffmpeg([
        "ffmpeg", "-y", *inputs, "-filter_complex", ";".join(chains), "-map", "[v]", "-map", "[a]",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(joined),
    ], cwd=workdir)
    return joined


@app.post("/api/render")
def render_vertical_short(
    video: Optional[UploadFile] = File(None),
    video_id: Optional[str] = Form(None),
    start_time: str = Form("00:00:00.000"),
    end_time: str = Form("00:00:45.000"),
    burn_captions: bool = Form(True),
    dynamic_zoom: bool = Form(True),
    caption_preset: str = Form("Hormozi Pop"),
    transcript_json: str = Form("[]"),
    aspect_ratio: str = Form("9:16"),
    framing: str = Form("auto"),  # auto | speaker | fit
    banner: Optional[UploadFile] = File(None),
    banner_position: str = Form("bottom"),  # bottom | top | background
    logo: Optional[UploadFile] = File(None),
    logo_position: str = Form("top-right"),
    logo_size: float = Form(0.16),  # share of the canvas width
    logo_opacity: float = Form(0.9),
    save: bool = Form(False),  # desktop app: write into CLIPPERX_OUTPUT_DIR instead of returning
    filename: str = Form(""),
    highlight_terms: str = Form(""),  # names/brands to colour in captions, comma separated
    hook_text: str = Form(""),  # boxed line at the top for the first hook_seconds
    hook_seconds: float = Form(3.0),
    broll: Optional[List[UploadFile]] = File(None),  # images/videos cut in over the clip
    broll_json: str = Form("[]"),  # [{"start": s, "duration": s, "mode": "full"|"pip"}] per file
    caption_style: str = Form("{}"),  # CaptionStyle JSON: font, size, colours, animation, position...
    title_text: str = Form(""),  # boxed title at the top for the whole clip
    watermark_text: str = Form(""),  # e.g. "@yourhandle", small and semi-transparent
    watermark_position: str = Form("bottom-right"),
    end_text: str = Form(""),  # end card, e.g. "Follow for more"
    end_seconds: float = Form(3.0),
    trim_start: float = Form(0.0),  # seconds added to the start (negative starts earlier)
    trim_end: float = Form(0.0),  # seconds added to the end (positive ends later)
    cut_silences: bool = Form(False),
    silence_gap: float = Form(0.6),  # pauses longer than this are cut
    speed: float = Form(1.0),
    color_filter: str = Form("none"),
    punch_zoom: bool = Form(False),  # zoom in briefly on highlighted words
    progress_bar: str = Form("none"),  # none | top | bottom
    progress_color: str = Form("#F2B705"),
    bleep_words: str = Form(""),  # comma separated; "word*" matches every word starting so
    bleep_mode: str = Form("beep"),  # beep | mute
    music_asset: str = Form(""),  # ids from /api/assets
    music_volume: float = Form(0.12),
    music_duck: bool = Form(True),  # music dips while people talk
    intro_asset: str = Form(""),
    outro_asset: str = Form(""),
    segments_json: str = Form(""),  # [[start, end], ...] from the clip start: keep only these parts
):
    """
    Renders one clip in a single FFmpeg pass (plus one to join an intro/outro):
    - framing: "speaker" crops a full-height shot that follows whoever is talking; "fit" shows
      the whole frame over a blurred copy; "auto" picks speaker crop when the clip is mostly
      people on camera
    - optional campaign banner as a header/footer (the video area shrinks to make room), or
      "background": the banner fills the frame behind the whole video
    - optional logo in a corner; B-roll images/videos over the video at given moments
    - captions in a chosen style, a hook line, a title, a text watermark and an end card
    - edits: trim, cut silences, speed, colour filter, punch-in zooms, progress bar,
      bleeped words, background music that ducks under speech
    """
    if aspect_ratio not in CANVAS_SIZES:
        raise HTTPException(status_code=400, detail=f"aspect_ratio must be one of {', '.join(CANVAS_SIZES)}.")
    if framing not in ("auto", "speaker", "fit"):
        raise HTTPException(status_code=400, detail="framing must be auto, speaker or fit.")
    if banner_position not in ("bottom", "top", "background") or logo_position not in LOGO_POSITIONS:
        raise HTTPException(status_code=400, detail="Unknown banner or logo position.")
    if watermark_position not in WATERMARK_POSITIONS or progress_bar not in ("none", "top", "bottom"):
        raise HTTPException(status_code=400, detail="Unknown watermark or progress bar position.")
    if color_filter not in COLOR_FILTERS or bleep_mode not in ("beep", "mute"):
        raise HTTPException(status_code=400, detail="Unknown colour filter or bleep mode.")
    speed = min(max(speed, 0.75), 1.5)
    style = parse_caption_style(caption_style, caption_preset)

    workdir = Path(tempfile.mkdtemp(prefix="clipperx_render_"))
    ass_path = workdir / "clip.ass"
    final_path = workdir / "short.mp4"

    if video_id:
        if not VIDEO_ID_PATTERN.match(video_id) or not (UPLOAD_DIR / video_id).exists():
            raise HTTPException(status_code=404, detail="Unknown video_id; re-upload the video.")
        input_path = UPLOAD_DIR / video_id
    elif video is not None:
        input_path = workdir / "input.mp4"
        try:
            storage.copy_limited(video.file, input_path, config.MAX_UPLOAD_MB * 1024 * 1024, "This video")
        except storage.StorageError as exc:
            shutil.rmtree(workdir, ignore_errors=True)
            raise HTTPException(status_code=exc.status, detail=str(exc))
    else:
        raise HTTPException(status_code=400, detail="Provide either `video` or `video_id`.")

    music_path = asset_path(music_asset, AUDIO_TYPES + BROLL_VIDEO_TYPES, "music")
    intro_path = asset_path(intro_asset, BROLL_VIDEO_TYPES, "intro")
    outro_path = asset_path(outro_asset, BROLL_VIDEO_TYPES, "outro")
    banner_path = store_image(banner, workdir, "banner")
    logo_path = store_image(logo, workdir, "logo")
    broll_items = store_broll(broll or [], broll_json, workdir)
    banner_behind = bool(banner_path) and banner_position == "background"
    W, H = CANVAS_SIZES[aspect_ratio]
    src_w, src_h, src_fps = probe_video_stream(input_path)
    fps = fps_value(src_fps)
    has_audio = probe_has_audio(input_path)

    # --- Time edits, worked out from the word timings
    start_s, end_s = edits.parse_seconds(start_time), edits.parse_seconds(end_time)
    if start_s is None or end_s is None:
        raise HTTPException(status_code=400, detail="start_time/end_time must look like 00:01:02.500.")
    new_start = max(0.0, start_s + trim_start)
    new_end = end_s + trim_end
    source_length = probe_duration_seconds(input_path)
    if source_length:
        new_end = min(new_end, source_length)
    length = new_end - new_start
    if length < 1:
        raise HTTPException(status_code=400, detail="The trimmed clip is shorter than a second.")
    start_time, end_time = seconds_to_timestamp(new_start), seconds_to_timestamp(new_end)

    vocabulary = transcript_pipeline.parse_vocabulary(highlight_terms)
    try:
        raw_lines = [TranscriptLineModel(**item).model_dump() for item in json.loads(transcript_json or "[]")]
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"transcript_json isn't valid: {exc}")
    words = edits.shift_words(edits.flatten_words(raw_lines), start_s - new_start, length)
    words = extend_from_transcript(input_path, vocabulary, words, start_s, end_s, new_start, new_end)
    terms = keyword_terms(vocabulary)
    bleeps = edits.find_words(words, bleep_words.split(",")) if bleep_words.strip() else []
    if bleeps:
        hits = set(bleeps)
        words = [{**w, "word": edits.mask_word(w["word"])} if (w["start_time"], w["end_time"]) in hits else w
                 for w in words]
    # Zooms only where something is said that deserves one (numbers, names, highlighted terms),
    # never on a timer: a zoom with no reason reads as a glitch
    punches = (edits.punch_moments(words, lambda word: _is_keyword(word, terms))
               if punch_zoom or dynamic_zoom else [])
    keep = edits.speech_intervals(words, length, max(0.3, silence_gap)) if cut_silences else [(0.0, length)]
    if segments_json.strip():
        try:
            parts = [(float(s), float(e)) for s, e in json.loads(segments_json)]
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail="segments_json must be [[start, end], ...].")
        # Same timeline as the words: shifted by any trim of the clip's start
        shift = start_s - new_start
        parts = [(max(0.0, s + shift), min(length, e + shift)) for s, e in parts]
        keep = edits.intersect(keep, [p for p in parts if p[1] - p[0] > 0.05]) or [(0.0, length)]
    tmap = edits.TimeMap(keep, speed)
    duration = tmap.duration
    caption_lines = edits.group_lines(edits.remap_words(words, tmap),
                                      style.words_per_line or edits.DEFAULT_WORDS_PER_LINE)

    # Banner: full canvas width, at most 30% of the height; the video gets what's left
    BH = 0
    if banner_path and not banner_behind:
        b_w, b_h, _ = probe_video_stream(banner_path)
        BH = min(even(W * b_h / b_w), even(H * 0.3))
    AW, AH = W, H - BH

    inputs = ["-ss", start_time, "-to", end_time, "-i", str(input_path)]
    filters = []

    plan = None
    if framing != "fit" and not banner_behind:  # a background banner needs the whole frame visible
        plan = reframe.plan(
            input_path, start_time, end_time, src_w, src_h,
            out_aspect=AW / AH, force=(framing == "speaker"),
        )
    if plan:
        filters.append(f"[0:v]{reframe.crop_filter(plan, src_h, AW, AH)}[content]")
        layout = "speaker"
    else:
        fg_w, fg_h = fit_inside(src_w, src_h, AW, AH)
        fg = f"scale={fg_w}:{fg_h}"
        next_input = 1
        if banner_behind:
            # The campaign's banner behind the video: a darkened, blurred copy fills the frame
            # and the whole banner sits sharp in the space above the video. (Stretching a wide
            # Twitch banner to fill a tall frame would only show a zoomed-in slice of it.)
            top_space = max(2, (AH - fg_h) // 2)
            bnr_w, bnr_h = fit_inside(*probe_video_stream(banner_path)[:2], AW, max(2, round(top_space * 0.62)))
            inputs += ["-loop", "1", "-i", str(banner_path)]
            filters += [
                f"[{next_input}:v]split[bannerbg][bannersharp]",
                f"[bannerbg]scale={AW}:{AH}:force_original_aspect_ratio=increase,crop={AW}:{AH},"
                f"boxblur=20:2,eq=brightness=-0.18,setsar=1[bg]",
                f"[bannersharp]scale={bnr_w}:{bnr_h},setsar=1[bannertop]",
                # just above the video, leaving the top of the frame free for the hook line
                f"[bg][bannertop]overlay=(W-w)/2:{max(0, top_space - bnr_h - 24)}[bgb]",
                f"[0:v]{fg},setsar=1[fg]",
                "[bgb][fg]overlay=(W-w)/2:(H-h)/2:shortest=1[content]",
            ]
            next_input += 1
        else:
            # Blur at quarter size and scale up: looks the same, a fraction of the work
            bw, bh = even(AW / 4), even(AH / 4)
            filters += [
                "[0:v]split[a][b]",
                f"[a]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},"
                f"boxblur=8:2,scale={AW}:{AH},setsar=1[bg]",
                f"[b]{fg},setsar=1[fg]",
                "[bg][fg]overlay=(W-w)/2:(H-h)/2[content]",
            ]
        layout = "fit"
    if plan:
        next_input = 1

    canvas = "content"
    # Colour filter and punch-in zooms touch only the video, not banner, logo or B-roll
    looks = []
    if COLOR_FILTERS[color_filter]:
        looks.append(COLOR_FILTERS[color_filter])
    if punches:
        zoom_on = edits.select_expr(punches).replace("(t,", "(it,")  # zoompan's clock is `it`
        looks.append(f"zoompan=z='if({zoom_on},1.15,1)':d=1:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                     f":s={AW}x{AH}:fps={src_fps}")
    if looks:
        filters.append(f"[content]{','.join(looks)}[looked]")
        canvas = "looked"

    # B-roll cut-ins over the video area, each only during its own moment
    for i, item in enumerate(broll_items):
        start, dur = item["start"], item["duration"]
        if item["is_image"]:
            inputs += ["-loop", "1", "-t", f"{dur + 0.5:.2f}", "-i", str(item["path"])]
        else:
            inputs += ["-t", f"{dur:.2f}", "-i", str(item["path"])]
        if item["mode"] == "pip":
            pw = even(AW * 0.86)
            ph = even(pw * 9 / 16)
            fit = f"scale={pw}:{ph}:force_original_aspect_ratio=increase,crop={pw}:{ph}"
            pos = f"(W-w)/2:{round(AH * 0.1)}"
        else:
            fit = f"scale={AW}:{AH}:force_original_aspect_ratio=increase,crop={AW}:{AH}"
            pos = "0:0"
        filters.append(
            f"[{next_input}:v]{fit},setsar=1,format=yuv420p,setpts=PTS-STARTPTS+{start:.3f}/TB[broll{i}]"
        )
        filters.append(
            f"[{canvas}][broll{i}]overlay={pos}:enable='between(t,{start:.3f},{start + dur:.3f})'"
            f":eof_action=pass[withbroll{i}]"
        )
        canvas = f"withbroll{i}"
        next_input += 1
    if banner_path and not banner_behind:
        inputs += ["-loop", "1", "-i", str(banner_path)]
        filters.append(
            f"[{next_input}:v]scale={W}:{BH}:force_original_aspect_ratio=decrease,"
            f"pad={W}:{BH}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1[banner]"
        )
        order = f"[banner][{canvas}]" if banner_position == "top" else f"[{canvas}][banner]"
        filters.append(f"{order}vstack=inputs=2:shortest=1[withbanner]")
        canvas = "withbanner"
        next_input += 1

    if logo_path:
        inputs += ["-loop", "1", "-i", str(logo_path)]
        lw = even(W * min(max(logo_size, 0.04), 0.5))
        opacity = min(max(logo_opacity, 0.05), 1.0)
        margin = round(W * 0.04)
        # Keep the logo inside the video area, clear of a header/footer banner
        top_bh = BH if banner_path and banner_position == "top" else 0
        bottom_bh = BH if banner_path and banner_position == "bottom" else 0
        top = margin + top_bh
        bottom = f"H-h-{margin + bottom_bh}"
        if logo_position.endswith("center"):
            x = "(W-w)/2"
            # Centred spots stay clear of the hook/title at the top and the captions lower down
            y = {
                "top-center": str(top_bh + round(AH * 0.17)),
                "center": f"{top_bh}+({AH}-h)/2",
                "bottom-center": f"H-h-{bottom_bh + round(AH * 0.17)}",
            }[logo_position]
        else:
            x = str(margin) if logo_position.endswith("left") else f"W-w-{margin}"
            y = str(top) if logo_position.startswith("top") else bottom
        filters.append(f"[{next_input}:v]scale={lw}:-1,format=rgba,colorchannelmixer=aa={opacity}[logo]")
        filters.append(f"[{canvas}][logo]overlay={x}:{y}:shortest=1[withlogo]")
        canvas = "withlogo"
        next_input += 1

    # Cut silences and change speed after compositing, so B-roll and zoom times stay in clip time
    keep_expr = edits.select_expr(keep)
    timing = []
    if tmap.cuts_anything:
        timing.append(f"select='{keep_expr}',setpts=N/{fps:.5f}/TB")
    if speed != 1:
        timing.append(f"setpts=PTS/{speed:.4f}")
    if timing:
        filters.append(f"[{canvas}]{','.join(timing)}[timed]")
        canvas = "timed"

    if progress_bar != "none":
        bar_h = even(H * 0.008)
        inputs += ["-f", "lavfi", "-i", f"color=c=0x{progress_color.lstrip('#')[:6] or 'F2B705'}:s={W}x{bar_h}:r={fps:.3f}"]
        bar_y = 0 if progress_bar == "top" else H - bar_h
        filters.append(f"[{canvas}][{next_input}:v]overlay=x='-w+w*t/{duration:.3f}':y={bar_y}:shortest=1[withbar]")
        canvas = "withbar"
        next_input += 1

    lines_to_burn = caption_lines if burn_captions else []
    if lines_to_burn or any(s.strip() for s in (hook_text, title_text, watermark_text, end_text)):
        # Captions 30% up the video area by default: clear of the Reels/Shorts buttons and
        # caption at the bottom, below faces; and above a footer banner when there is one
        lift = style.y if style.y is not None else CAPTION_POSITIONS.get(style.position, 30)
        margin_v = round(AH * lift / 100) + (BH if banner_path and banner_position == "bottom" else 0)
        top_bh = BH if banner_path and banner_position == "top" else 0
        bottom_bh = BH if banner_path and banner_position == "bottom" else 0
        hook_top = round(AH * 0.07) + top_bh
        generate_ass_subtitles(
            lines_to_burn, ass_path, preset=caption_preset, width=W, height=H, margin_v=margin_v,
            highlight_terms=vocabulary, hook_text=hook_text, hook_seconds=hook_seconds,
            hook_margin_top=hook_top, style=style, title_text=title_text,
            watermark_text=watermark_text, watermark_position=watermark_position,
            watermark_margin=(round(H * 0.04) + top_bh, round(AH * 0.2) + bottom_bh),
            end_text=end_text, end_seconds=min(max(end_seconds, 1.0), 10.0), duration=duration,
        )
        if FONTS_DIR.is_dir():
            shutil.copytree(FONTS_DIR, workdir / "fonts")
        # Relative names (FFmpeg runs in workdir) avoid filter-escaping drive letters like C:
        filters.append(f"[{canvas}]subtitles={ass_path.name}:fontsdir=fonts[out]")
        canvas = "out"

    # --- Audio: bleeps, then the same cuts and speed as the video, then music under it
    audio_filters, audio = [], None
    if has_audio:
        audio = "0:a"
        if bleeps:
            hit = edits.select_expr(bleeps)
            if bleep_mode == "beep":
                inputs += ["-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000"]
                audio_filters += [
                    f"[0:a]volume=0:enable='{hit}'[muted]",
                    f"[{next_input}:a]volume=0.25,volume=0:enable='not({hit})'[beep]",
                    "[muted][beep]amix=inputs=2:duration=first:normalize=0[bleeped]",
                ]
                next_input += 1
            else:
                audio_filters.append(f"[0:a]volume=0:enable='{hit}'[bleeped]")
            audio = "bleeped"
        timing = []
        if tmap.cuts_anything:
            timing.append(f"aselect='{keep_expr}',asetpts=N/SR/TB")
        if speed != 1:
            timing.append(f"atempo={speed:.4f}")
        if timing:
            audio_filters.append(f"[{audio}]{','.join(timing)}[atimed]")
            audio = "atimed"
    if music_path:
        inputs += ["-stream_loop", "-1", "-i", str(music_path)]
        volume = min(max(music_volume, 0.0), 1.0)
        audio_filters.append(
            f"[{next_input}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,volume={volume:.3f}[music]"
        )
        next_input += 1
        if audio:
            audio_filters.append(f"[{audio}]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[voice]")
            if music_duck:
                audio_filters += [
                    "[voice]asplit=2[voicemix][voicekey]",
                    "[music][voicekey]sidechaincompress=threshold=0.03:ratio=10:attack=15:release=350[ducked]",
                    "[voicemix][ducked]amix=inputs=2:duration=first:normalize=0[mixed]",
                ]
            else:
                audio_filters.append("[voice][music]amix=inputs=2:duration=first:normalize=0[mixed]")
        else:
            audio_filters.append(f"[music]atrim=0:{duration:.3f}[mixed]")
        audio = "mixed"

    if audio:
        # Finish: -14 LUFS / -1.5 dBTP like the platforms play shorts, and short fades so the
        # first and last samples don't click. loudnorm works at 192 kHz, so resample back.
        fade_out = max(0.0, duration - 0.15)
        audio_filters.append(
            f"[{audio}]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000,"
            f"afade=t=in:d=0.03,afade=t=out:st={fade_out:.3f}:d=0.15[finished]"
        )
        audio = "finished"

    # Constant frame rate from the first filter on: phone footage is often variable frame
    # rate, and frame-counting steps (silence cuts) would drift out of sync with the audio
    filters = [f"[0:v]fps={src_fps}[src]"] + [f.replace("[0:v]", "[src]") for f in filters]
    audio_map = ["-map", f"[{audio}]"] if audio else []
    render_cmd = [
        "ffmpeg", "-y", *inputs,
        "-filter_complex", ";".join(filters + audio_filters),
        "-map", f"[{canvas}]", *audio_map,
        "-fps_mode", "cfr", "-r", src_fps,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-t", f"{duration:.3f}", "-shortest", "-movflags", "+faststart",
        str(final_path),
    ]
    run_ffmpeg(render_cmd, cwd=workdir)
    if intro_path or outro_path:
        final_path = add_intro_outro(final_path, intro_path, outro_path, workdir, W, H, fps)
    qa = render_qa.check(final_path, (W, H), None if intro_path or outro_path else duration,
                         expect_audio=bool(audio))

    output_dir = os.environ.get("CLIPPERX_OUTPUT_DIR")
    if save and output_dir:
        saved = save_to_output(final_path, Path(output_dir), filename or f"clipperx_short_{W}x{H}.mp4")
        shutil.rmtree(workdir, ignore_errors=True)
        return {"saved_to": str(saved), "layout": layout, "qa": qa}

    return FileResponse(
        path=str(final_path),
        media_type="video/mp4",
        filename=f"clipperx_short_{W}x{H}.mp4",
        headers={"X-ClipperX-Layout": layout, "X-ClipperX-QA": json.dumps(qa, separators=(",", ":"))},
        background=BackgroundTask(shutil.rmtree, workdir, ignore_errors=True),
    )
