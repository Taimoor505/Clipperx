"""
Transcript-first clip detection: local Whisper transcription + any OpenRouter text model.

Whisper gives real word-level timings from the audio, so captions come from measured
timestamps rather than model guesses, and the LLM only reads a compact transcript
(~15k tokens per hour of video) instead of the video itself.
"""

import hashlib
import json
import logging
import math
import os
import re
import subprocess
import time
import wave
from pathlib import Path
from typing import Dict, List, Optional

import httpx
import numpy as np

WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "small")
WHISPER_BATCH = int(os.environ.get("WHISPER_BATCH", "8"))
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
# "auto:free" walks FREE_MODEL_CHAIN (see pick_clips). Order from a test on an 85-minute
# podcast transcript: Nemotron 3 Ultra picked the same moments as paid DeepSeek, as full
# stories across the whole episode (69 s); Nemotron 3.5 Super picked them in 6 s but tighter;
# openrouter/free routes to whichever free model is up; dots-3 clustered its picks early.
AUTO_FREE = "auto:free"
FREE_MODEL_CHAIN = [
    m.strip()
    for m in os.environ.get(
        "FREE_MODEL_CHAIN",
        "nvidia/nemotron-3-ultra-550b-a55b:free,nvidia/nemotron-3.5-super-vl:free,"
        "dots-studio/dots-3-note-preview:free",
    ).split(",")
    if m.strip()
]
# The default model is a fixed, configurable choice; the free chain is only a fallback
DEFAULT_OPENROUTER_MODEL = os.environ.get("OPENROUTER_MODEL") or FREE_MODEL_CHAIN[0]
# Clip length range used by every engine unless the user sets their own
MIN_CLIP_SECONDS = float(os.environ.get("CLIPPERX_MIN_SECONDS", 18))
MAX_CLIP_SECONDS = float(os.environ.get("CLIPPERX_MAX_SECONDS", 45))

_whisper = None
log = logging.getLogger("clipperx.transcript")

from app.candidates import MalformedResponse, parse_model_clips  # noqa: E402
from app.editorial import split_sentences  # noqa: E402  (re-exported for callers)


class PipelineError(RuntimeError):
    pass


def _get_whisper():
    # Loaded lazily: the first call downloads the model into HF_HOME (cached on a volume).
    # Batched inference transcribes several voice chunks at once and every core is used;
    # together that's several times faster than one chunk on four threads (the default).
    global _whisper
    if _whisper is None:
        from faster_whisper import BatchedInferencePipeline, WhisperModel

        model = WhisperModel(
            WHISPER_MODEL, device="cpu", compute_type="int8", cpu_threads=os.cpu_count() or 4
        )
        _whisper = BatchedInferencePipeline(model=model)
    return _whisper


def transcribe(video_path: Path, workdir: Path, vocabulary: Optional[List[str]] = None,
               start: float = 0.0, end: Optional[float] = None, batched: bool = True) -> List[dict]:
    """
    Returns segments [{start, end, text, words: [{word, start, end}]}] in absolute seconds.
    `start`/`end` transcribe only that part of the video (times stay absolute).
    `batched=False` for short pieces: batched decoding with the names prompt drops whole
    sentences from audio under a minute or so; one pass at a time keeps them.
    """
    audio_path = workdir / "audio.wav"
    window = ["-ss", f"{start:.3f}"] if start else []
    if end is not None:
        window += ["-to", f"{end:.3f}"]
    proc = subprocess.run(
        [
            "ffmpeg", "-y", *window, "-i", str(video_path),
            "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
            str(audio_path),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise PipelineError(f"Could not extract audio: {proc.stderr.strip()[-500:]}")

    # Pass raw samples instead of a path: faster-whisper's own decoder (PyAV) breaks
    # across library versions, and FFmpeg has already produced 16 kHz mono PCM
    with wave.open(str(audio_path), "rb") as wav:
        pcm = wav.readframes(wav.getnframes())
    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    audio_seconds = max(1e-6, len(samples) / 16000)
    from app import jobs

    jobs.report("transcribe", 0.0, "Transcribing speech")

    # Names and terms the user listed (guests, brands) steer Whisper's spelling
    terms = ", ".join(vocabulary or [])
    pipeline = _get_whisper()
    segments, _info = (pipeline if batched else pipeline.model).transcribe(
        samples, word_timestamps=True, vad_filter=True,
        **({"batch_size": WHISPER_BATCH} if batched else {}),
        initial_prompt=f"Names and terms: {terms}." if terms else None,
        hotwords=terms or None,
    )
    result = []
    for seg in segments:  # a generator: each segment is decoded as we iterate
        jobs.report("transcribe", float(seg.end) / audio_seconds, "Transcribing speech")
        words = []
        for w in seg.words or []:
            if not w.word.strip():
                continue
            # Tokens without a leading space continue the previous word ("$10" + ",000")
            if words and not w.word.startswith(" "):
                words[-1]["word"] += w.word.strip()
                words[-1]["end"] = float(w.end) + start
            else:
                words.append({"word": w.word.strip(), "start": float(w.start) + start, "end": float(w.end) + start})
        if words:
            result.append({
                "start": float(seg.start) + start, "end": float(seg.end) + start,
                "text": seg.text.strip(), "words": words,
            })
    return result


# --- Clips from the user's own timestamps -------------------------------------------------

TIME_TOKEN = re.compile(r"(?<![\d:.])(\d{1,2}(?::\d{2}){1,2}(?:\.\d+)?)(?![\d:])")
QUOTED = re.compile(r"[\u201c\"]([^\u201d\"]{4,240})[\u201d\"]")


def _clock_seconds(token: str) -> float:
    total = 0.0
    for part in token.split(":"):
        total = total * 60 + float(part)
    return total


def parse_timestamps(text: str) -> List[dict]:
    """
    One clip per line: "Nate Soares on Tucker · 54:38 to 56:22 · "The AIs then started...""
    Times pair up as ranges, so "0:00 to 0:10, then 0:25 to 0:53" is one clip of two parts.
    A quoted line becomes the clip's hook; text before the first time names the clip.
    """
    moments = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        tokens = list(TIME_TOKEN.finditer(line))
        if len(tokens) < 2:
            continue
        times = [_clock_seconds(m.group(1)) for m in tokens]
        ranges = sorted((a, b) for a, b in zip(times[0::2], times[1::2]) if b - a >= 0.5)
        if not ranges:
            continue
        seps = " ·|-\u2013\u2014:,~()[]\u2192"
        label = re.sub(r"^[\s\d.)#*•-]+", "", line[: tokens[0].start()]).strip(seps)
        if not label:  # "08:30 – 10:45 | Expiration Dates": the name comes after the times
            label = QUOTED.sub("", line[tokens[-1].end():]).strip(seps)
        quotes = QUOTED.findall(line)
        moments.append({"ranges": ranges, "label": label, "hook": quotes[0].strip() if quotes else ""})
    return moments


def transcribe_ranges(video_path: Path, workdir: Path, ranges: List[tuple],
                      vocabulary: Optional[List[str]] = None, pad: float = 1.0) -> List[dict]:
    """Transcribes only these parts of the video (merged, with a little padding)."""
    merged: List[List[float]] = []
    for s, e in sorted(ranges):
        s, e = max(0.0, s - pad), e + pad
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    segments = []
    for s, e in merged:
        segments += transcribe(video_path, workdir, vocabulary, start=s, end=e, batched=False)
    return segments


def build_timestamp_clips(moments: List[dict], segments: List[dict], duration: float) -> List[dict]:
    """Clips exactly where the user said, with Whisper captions; multi-part clips keep `segments`."""
    all_words = [w for s in segments for w in s["words"]]
    clips = []
    for moment in moments:
        ranges = [(s, min(e, duration) if duration else e) for s, e in moment["ranges"]
                  if not duration or s < duration]
        if not ranges:
            continue
        clip_start, clip_end = ranges[0][0], ranges[-1][1]
        words = [w for w in all_words
                 if any(s - 0.15 <= w["start"] and w["end"] <= e + 0.15 for s, e in ranges)]
        lines = _caption_lines(words, clip_start) if words else []
        hook = moment["hook"] or (lines[0]["text"] if lines else "")
        clips.append({
            "clip_id": len(clips) + 1,
            "title": (moment["hook"] or moment["label"] or f"Clip {len(clips) + 1}")[:120],
            "start_time": _timestamp(clip_start),
            "end_time": _timestamp(clip_end),
            "duration_seconds": round(sum(e - s for s, e in ranges), 2),
            "virality_score": 0,
            "hook_transcript": hook,
            "reasoning": moment["label"] or "From your timestamps",
            "transcript_lines": lines,
            "broll_ideas": [],
            "from_timestamps": True,
            # Parts of the clip to keep, from its start; only when it jumps over something
            "segments": [[round(s - clip_start, 3), round(e - clip_start, 3)] for s, e in ranges]
            if len(ranges) > 1 else None,
        })
    return clips


def _transcript_dir() -> Path:
    from app import config

    path = config.TRANSCRIPT_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def _fingerprint(video_path: Path) -> str:
    """Identifies a video by size plus its first and last 8 MB: fast even for multi-GB files."""
    chunk = 8 * 1024 * 1024
    size = video_path.stat().st_size
    digest = hashlib.sha256(str(size).encode())
    with video_path.open("rb") as f:
        digest.update(f.read(chunk))
        if size > chunk:
            f.seek(max(chunk, size - chunk))
            digest.update(f.read(chunk))
    return digest.hexdigest()[:32]


def parse_vocabulary(text: str) -> List[str]:
    """'Greg LaVecchia, Bloom Nutrition' -> ['Greg LaVecchia', 'Bloom Nutrition']."""
    return [t.strip() for t in re.split(r"[,\n]", text or "") if t.strip()][:60]


def _transcript_path(video_path: Path, vocabulary: Optional[List[str]] = None) -> Path:
    # A different names list can change the spelling, so it gets its own saved transcript
    suffix = ""
    if vocabulary:
        suffix = "." + hashlib.sha256("|".join(vocabulary).lower().encode()).hexdigest()[:8]
    return _transcript_dir() / f"{_fingerprint(video_path)}.{WHISPER_MODEL}{suffix}.json"


def cached_transcript(video_path: Path, vocabulary: Optional[List[str]] = None) -> Optional[List[dict]]:
    """The saved transcript of this exact video, so picking clips again skips Whisper."""
    try:
        return json.loads(_transcript_path(video_path, vocabulary).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save_transcript(video_path: Path, segments: List[dict], vocabulary: Optional[List[str]] = None) -> None:
    try:
        _transcript_path(video_path, vocabulary).write_text(json.dumps(segments), encoding="utf-8")
    except OSError:
        pass  # caching is an optimisation; a failed write must not fail the request


SELECT_DEADLINE = float(os.environ.get("CLIP_PICK_TIMEOUT", "180"))


def _complete(api_key: str, model_name: str, prompt: str) -> str:
    """
    Streams one chat completion and returns its text. A plain request can't enforce a total
    time limit: OpenRouter sends keep-alive comments while a model thinks, so a read timeout
    never fires. Streaming lets us stop at SELECT_DEADLINE no matter what.
    """
    deadline = time.monotonic() + SELECT_DEADLINE
    payload = {
        "model": model_name,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        # Picking moments needs judgement, not long chains of reasoning. On an 85-minute podcast
        # DeepSeek thought for ~19k tokens (229 s) even at effort "low"; with thinking off it
        # answered in 31 s at a fifth of the cost. Models without reasoning ignore this.
        "reasoning": {"enabled": False},
        "stream": True,
    }
    parts: List[str] = []
    try:
        with httpx.stream(
            "POST", OPENROUTER_URL, json=payload, timeout=httpx.Timeout(30.0, read=60.0),
            headers={"Authorization": f"Bearer {api_key}", "X-Title": "ClipperX"},
        ) as response:
            if response.status_code != 200:
                body = response.read().decode("utf-8", "replace")
                try:
                    body = json.loads(body).get("error", {}).get("message") or body
                except ValueError:
                    pass
                raise PipelineError(f"OpenRouter error ({model_name}): {str(body)[:300]}")
            for line in response.iter_lines():
                if time.monotonic() > deadline:
                    raise PipelineError(
                        f"{model_name} took over {int(SELECT_DEADLINE)} s to pick clips. "
                        "Try again, or choose a faster clip-picking model."
                    )
                if not line.startswith("data: "):
                    continue  # ": OPENROUTER PROCESSING" keep-alives and blank lines
                data = line[6:]
                if data == "[DONE]":
                    break
                chunk = json.loads(data)
                if "error" in chunk:
                    raise PipelineError(f"OpenRouter error ({model_name}): {chunk['error'].get('message')}")
                delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
                parts.append(delta.get("content") or "")
    except httpx.HTTPError as exc:
        raise PipelineError(f"Could not reach OpenRouter: {exc}")
    text = "".join(parts)
    if not text.strip():
        raise PipelineError(f"{model_name} sent back an empty answer. Try again, or pick another model.")
    return text


def model_order(model: Optional[str], allow_fallback: Optional[bool] = None) -> List[str]:
    """The models to try, in order. `allow_fallback` None = CLIPPERX_MODEL_FALLBACK decides."""
    if allow_fallback is None:
        allow_fallback = os.environ.get("CLIPPERX_MODEL_FALLBACK", "1") != "0"
    model = model or DEFAULT_OPENROUTER_MODEL
    if model == AUTO_FREE:
        return list(FREE_MODEL_CHAIN)
    return [model] + ([m for m in FREE_MODEL_CHAIN if m != model] if allow_fallback else [])


def pick_clips(segments: List[dict], max_clips: int, model: Optional[str],
               min_seconds: float = MIN_CLIP_SECONDS, max_seconds: float = MAX_CLIP_SECONDS,
               content_type: str = "podcast", allow_fallback: Optional[bool] = None,
               notes: Optional[List[str]] = None) -> tuple:
    """
    Picks clip candidates sentence by sentence (see editorial.py) and returns
    (candidates in priority order, the model that answered most windows).

    Model choice: `model` (empty = OPENROUTER_MODEL); `auto:free` = the free chain. When a model
    fails and fallback is allowed (CLIPPERX_MODEL_FALLBACK, on by default) the free chain
    answers instead, and every candidate records which model picked it.
    Windows that fail on every model are skipped while at least half succeed; `notes` gets a
    line for each, so the user is told which part of the video was not analyzed.
    """
    from app import editorial, jobs

    api_key = os.environ.get("OPENROUTER_API_KEY")
    if not api_key:
        raise PipelineError("OPENROUTER_API_KEY environment variable is not configured.")
    order = model_order(model, allow_fallback)

    sentences = editorial.sentence_index(segments)
    if not sentences:
        raise PipelineError("The transcript has no sentences to choose from.")
    parts = editorial.windows(sentences)
    per_window = max(2, math.ceil(max_clips / len(parts) * 1.5)) if len(parts) > 1 else max_clips
    candidates: List[dict] = []
    answered: Dict[str, int] = {}
    failures: List[str] = []
    for index, window in enumerate(parts):
        jobs.report("rank", index / len(parts),
                    f"Choosing moments, part {index + 1} of {len(parts)}" if len(parts) > 1 else "Choosing moments")
        by_id = {s["id"]: s for s in window}
        prompt = editorial.build_prompt(window, per_window, min_seconds, max_seconds, content_type)
        errors = []
        for model_name in order:
            try:
                items = parse_model_clips(_complete(api_key, model_name, prompt))
            except PipelineError as exc:
                errors.append(str(exc)[:160])
                log.warning("model failed model=%s window=%d error=%s", model_name, index, str(exc)[:200])
                continue
            except MalformedResponse:
                errors.append(f"{model_name}: no usable JSON")
                continue
            got = [c for c in (editorial.to_candidate(item, by_id) for item in items) if c]
            if not got and items:
                errors.append(f"{model_name}: no valid clips")
                continue
            for cand in got:
                cand["window"] = index
                cand["model"] = model_name
            candidates += got
            answered[model_name] = answered.get(model_name, 0) + 1
            if model_name != order[0]:
                log.info("fallback model answered model=%s instead_of=%s window=%d", model_name, order[0], index)
            break
        else:
            failures.append(f"{_timestamp(window[0]['start'])[:8]}-{_timestamp(window[-1]['end'])[:8]}: "
                            + " | ".join(errors))
    if not answered or len(failures) > len(parts) / 2:
        raise PipelineError("No model could pick clips. Try again in a few minutes, or choose another model. "
                            + " | ".join(failures)[:900])
    for failure in failures:
        if notes is not None:
            notes.append(f"This part of the video was not analyzed: {failure[:200]}")
    best = max(answered, key=answered.get)
    if notes is not None and best != order[0]:
        notes.append(f"{order[0]} did not answer; {best} picked the clips instead.")
    return editorial.spread(candidates, max_clips, len(parts), extra=max_clips), best


def _timestamp(total: float) -> str:
    safe = max(0.0, total)
    return f"{int(safe // 3600):02d}:{int((safe % 3600) // 60):02d}:{safe % 60:06.3f}"


def _caption_lines(words: List[dict], clip_start: float) -> List[dict]:
    """Groups words into short caption lines, breaking on pauses, punctuation, or 6 words."""
    lines, current = [], []
    for i, w in enumerate(words):
        current.append(w)
        next_gap = words[i + 1]["start"] - w["end"] if i + 1 < len(words) else 99
        if len(current) >= 6 or next_gap > 0.6 or w["word"][-1:] in ".?!":
            lines.append(
                {
                    "start_offset": round(current[0]["start"] - clip_start, 3),
                    "end_offset": round(current[-1]["end"] - clip_start, 3),
                    "text": " ".join(x["word"] for x in current),
                    "words": [
                        {
                            "word": x["word"],
                            "start_time": round(x["start"] - clip_start, 3),
                            "end_time": round(x["end"] - clip_start, 3),
                        }
                        for x in current
                    ],
                }
            )
            current = []
    return lines




def _broll_ideas(cand: dict, clip_start: float, clip_end: float) -> List[dict]:
    """The model's B-roll suggestions, as offsets inside the final clip (outside ones dropped)."""
    ideas = []
    for idea in cand.get("broll") or []:
        try:
            at = float(idea["at_seconds"]) - clip_start
            show = str(idea["show"]).strip()
        except (KeyError, TypeError, ValueError):
            continue
        if show and 0 <= at <= clip_end - clip_start - 1:
            ideas.append({"at": round(at, 1), "show": show[:160]})
    return ideas[:3]


SNAP_TOLERANCE = 1.5  # seconds a boundary may move outward to reach a sentence edge
LEAD_PAD, TAIL_PAD = 0.1, 0.3  # breathing room around the first and last word
def parse_ts(value) -> float:
    """'00:01:02.500' -> 62.5 (0.0 when it can't be read)."""
    total = 0.0
    try:
        for part in str(value).strip().split(":"):
            total = total * 60 + float(part)
    except ValueError:
        return 0.0
    return total


def _snap_to_sentences(words: List[dict], sentences: List[tuple], lo: float, hi: float,
                       floor: float, ceiling: float, max_seconds: float) -> Optional[tuple]:
    """
    The longest run of whole sentences inside [lo, hi] (each edge may move outward by up to
    SNAP_TOLERANCE, never past floor/ceiling), shortened from the end to fit max_seconds.
    Returns (first_word_index, last_word_index) or None when no whole sentence fits.
    """
    lo_limit = max(floor, lo - SNAP_TOLERANCE)
    hi_limit = min(ceiling, hi + SNAP_TOLERANCE)
    inside = [(a, b) for a, b in sentences
              if words[a]["start"] >= lo_limit - 1e-6 and words[b]["end"] <= hi_limit + 1e-6]
    if not inside:
        return None
    # Prefer starting at the sentence nearest the requested start (not a whole sentence early)
    first = min(range(len(inside)), key=lambda k: (abs(words[inside[k][0]]["start"] - lo), k))
    last = max(range(first, len(inside)),
               key=lambda k: (-abs(words[inside[k][1]]["end"] - hi), k))
    run = inside[first:last + 1]
    # Sentences must be contiguous: a gap means another clip's sentence sits in between
    while len(run) > 1 and any(run[k + 1][0] != run[k][1] + 1 for k in range(len(run) - 1)):
        run = run[:-1]
    while run and words[run[-1][1]]["end"] - words[run[0][0]]["start"] > max_seconds:
        run = run[:-1]
    if not run:
        return None
    return run[0][0], run[-1][1]


def build_clips(candidates: List[dict], segments: List[dict], duration: float,
                min_seconds: float = MIN_CLIP_SECONDS, max_seconds: float = MAX_CLIP_SECONDS,
                max_count: Optional[int] = None) -> List[dict]:
    """
    Turns model picks into clips. Higher-scored picks keep their range; lower-scored picks
    are trimmed to the free space. Every clip is then snapped to whole sentences (starts on
    a sentence start, ends on a sentence end), kept within min/max seconds by dropping
    trailing sentences, and given Whisper captions. A pick that can't be snapped is dropped.
    Bad items (missing or non-numeric times, non-dict entries) are skipped, never fatal.
    """
    from app.candidates import coerce_number, coerce_score

    all_words = [w for s in segments for w in s.get("words") or []]
    sentences = split_sentences(all_words) if all_words else []
    picks = []
    for cand in candidates or []:
        if not isinstance(cand, dict):
            continue
        start = coerce_number(cand.get("start_seconds"))
        end = coerce_number(cand.get("end_seconds"))
        if start is None or end is None or end - start < 1:
            continue
        score = cand.get("final_score", cand.get("virality_score"))
        picks.append((max(0.0, start), end, cand, coerce_score(score)))
    # editorial.spread() sets `priority` (score order with a per-window cap); otherwise by score
    picks.sort(key=lambda p: (p[2].get("priority", float("inf")), -p[3]))

    kept_ranges: List[tuple] = []
    built = []
    for start, end, cand, score in picks:
        if max_count is not None and len(built) >= max_count:
            break
        lo, hi = start, end
        # Trim against every already-kept clip; the model often pads neighbours into each other
        for k_start, k_end in kept_ranges:
            if k_start <= lo < k_end:
                lo = k_end
            if lo < k_start < hi:
                hi = k_start
        if hi - lo < 1:
            continue
        floor = max([k_end for _, k_end in kept_ranges if k_end <= lo + 1e-6], default=0.0)
        ceiling = min([k_start for k_start, _ in kept_ranges if k_start >= hi - 1e-6],
                      default=duration or float("inf"))
        span = _snap_to_sentences(all_words, sentences, lo, hi, floor, ceiling, max_seconds)
        if span is None:
            continue
        words = all_words[span[0]:span[1] + 1]
        clip_start = max(floor, words[0]["start"] - LEAD_PAD, 0.0)
        clip_end = min(ceiling, words[-1]["end"] + TAIL_PAD)
        if clip_end - clip_start < min_seconds:
            continue
        kept_ranges.append((clip_start, clip_end))
        lines = _caption_lines(words, clip_start)
        hook = str(cand.get("hook_transcript") or "")
        if abs(clip_start - start) > 1.0 or not hook:
            hook = lines[0]["text"]  # the model's hook line is no longer the opening
        clip = {
            "title": str(cand.get("title") or "Untitled clip")[:200],
            "start_time": _timestamp(clip_start),
            "end_time": _timestamp(clip_end),
            "duration_seconds": round(clip_end - clip_start, 2),
            "virality_score": int(round(score)),
            "hook_transcript": hook,
            "reasoning": str(cand.get("reasoning") or ""),
            "transcript_lines": lines,
            "broll_ideas": _broll_ideas(cand, clip_start, clip_end),
        }
        for key in ("rubric", "final_score", "confidence", "needs_review", "review_reasons",
                    "hook_line", "description", "hashtags", "explanation", "model", "lead_in_cut"):
            if key in cand:
                clip[key] = list(cand[key]) if isinstance(cand[key], list) else cand[key]
        if abs(clip_start - start) > 2.0 or abs(clip_end - end) > 2.0:
            clip["review_reasons"] = clip.get("review_reasons", []) + [
                "Boundaries moved to whole sentences or away from another clip; check the start and end"
            ]
            clip["needs_review"] = True
        built.append(clip)

    built.sort(key=lambda c: c.get("final_score", c["virality_score"]), reverse=True)
    for i, clip in enumerate(built, start=1):
        clip["clip_id"] = i
    return built
