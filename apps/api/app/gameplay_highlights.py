"""
Gameplay highlights without speech and without a video-watching AI.

1. Signals (local, free): loudness and on-screen motion every half second. Each is compared
   with its own level over the surrounding minute, so steady engine noise or music doesn't
   count but gunfire, crashes, explosions and sudden action do.
2. Events: the strongest sustained bursts become clips that start a few seconds before the
   action and end after it settles, within the campaign's length rules.
3. Ranking (optional, free): a free vision model on OpenRouter sees a few frames per candidate,
   drops boring ones and writes titles. If no free model answers, signal strength decides.
"""

import base64
import json
import os
import subprocess
import threading
from pathlib import Path
from typing import Callable, List, Optional

import httpx
import numpy as np

STEP = 0.5  # seconds per signal sample
AUDIO_RATE = 8000
FRAME_W, FRAME_H = 96, 54
PRE_ROLL = 3.0  # seconds before the action starts
POST_ROLL = 2.5  # seconds after it settles
EVENT_THRESHOLD = 0.8  # smoothed score (in robust std units) that counts as "something happens"
DARK_LEVEL = 18  # mean brightness (0-255) of loading / black screens

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
VISION_MODELS = [
    m.strip()
    for m in os.environ.get(
        "GAMEPLAY_VISION_MODELS",
        "nvidia/nemotron-3.5-super-vl:free,google/gemma-4-31b-it:free,google/gemma-4-26b-a4b-it:free",
    ).split(",")
    if m.strip()
]
FRAMES_PER_CLIP = 4
CLIPS_PER_REQUEST = 4


class GameplayError(RuntimeError):
    pass


def _run_pipe(cmd: List[str], out: dict, key: str) -> None:
    proc = subprocess.run(cmd, capture_output=True)
    if proc.returncode != 0:
        out[key] = GameplayError(proc.stderr.decode("utf-8", "replace")[-400:])
    else:
        out[key] = proc.stdout


DECODE_PARTS = max(1, min(6, (os.cpu_count() or 4) // 2))


def _signals(video: Path, duration: float) -> tuple:
    """(loudness_db, motion, brightness) arrays, one value per STEP seconds."""
    audio_cmd = [
        "ffmpeg", "-v", "error", "-i", str(video), "-vn", "-ac", "1",
        "-ar", str(AUDIO_RATE), "-f", "s16le", "-",
    ]
    # Decoding the picture is the slow part, so the video is read as several parts at once.
    # Keyframes only: PS/YouTube recordings carry one every ~0.5 s.
    parts = DECODE_PARTS if duration > 120 else 1
    bounds = [duration * i / parts for i in range(parts + 1)] if duration else [0.0, 0.0]
    video_cmds = []
    for i in range(len(bounds) - 1):
        cmd = ["ffmpeg", "-v", "error", "-skip_frame", "nokey"]
        if duration:
            cmd += ["-ss", f"{bounds[i]:.3f}", "-t", f"{bounds[i + 1] - bounds[i]:.3f}"]
        cmd += [
            "-i", str(video), "-an",
            "-vf", f"fps={1 / STEP:g},scale={FRAME_W}:{FRAME_H},format=gray",
            "-f", "rawvideo", "-",
        ]
        video_cmds.append(cmd)
    out: dict = {}
    threads = [threading.Thread(target=_run_pipe, args=(audio_cmd, out, "audio"))]
    threads += [
        threading.Thread(target=_run_pipe, args=(cmd, out, f"video{i}"))
        for i, cmd in enumerate(video_cmds)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    frame_bytes = FRAME_W * FRAME_H
    chunks = []
    for i in range(len(video_cmds)):
        data = out.get(f"video{i}")
        if isinstance(data, Exception):
            out["video"] = data
            break
        frames_i = np.frombuffer(data or b"", dtype=np.uint8)
        frames_i = frames_i[: len(frames_i) // frame_bytes * frame_bytes].reshape(-1, FRAME_H, FRAME_W)
        if duration and len(video_cmds) > 1:  # keep each part exactly its share of samples
            want = int(round(bounds[i + 1] / STEP)) - int(round(bounds[i] / STEP))
            if len(frames_i) > want:
                frames_i = frames_i[:want]
            elif 0 < len(frames_i) < want:
                frames_i = np.concatenate([frames_i, np.repeat(frames_i[-1:], want - len(frames_i), axis=0)])
        chunks.append(frames_i)
    else:
        out["video"] = np.concatenate(chunks).tobytes() if chunks else b""

    loud = np.zeros(0)
    if isinstance(out.get("audio"), bytes) and out["audio"]:
        pcm = np.frombuffer(out["audio"], dtype=np.int16).astype(np.float32) / 32768.0
        per = int(AUDIO_RATE * STEP)
        n = len(pcm) // per
        if n:
            rms = np.sqrt(np.mean(pcm[: n * per].reshape(n, per) ** 2, axis=1))
            loud = 20 * np.log10(rms + 1e-5)

    if isinstance(out.get("video"), Exception):
        raise GameplayError(f"Could not read the video frames: {out['video']}")
    raw = np.frombuffer(out.get("video") or b"", dtype=np.uint8)
    frames = raw[: len(raw) // (FRAME_W * FRAME_H) * FRAME_W * FRAME_H].reshape(-1, FRAME_H, FRAME_W)
    if len(frames) < 4:
        raise GameplayError("The video is too short or could not be decoded.")
    f = frames.astype(np.float32)
    motion = np.concatenate([[0.0], np.mean(np.abs(np.diff(f, axis=0)), axis=(1, 2))])
    brightness = f.mean(axis=(1, 2))

    n = len(frames)
    if len(loud) < n:
        loud = np.concatenate([loud, np.full(n - len(loud), loud.min() if len(loud) else -100.0)])
    return loud[:n], motion, brightness


def _rolling_median(x: np.ndarray, window: int) -> np.ndarray:
    # Median over a coarse grid, then interpolated: fast enough for hours of samples
    stride = max(1, window // 8)
    centers = np.arange(0, len(x), stride)
    half = window // 2
    meds = np.array([np.median(x[max(0, c - half): c + half + 1]) for c in centers])
    return np.interp(np.arange(len(x)), centers, meds)


def _robust_z(x: np.ndarray, baseline_window: int) -> np.ndarray:
    rel = x - _rolling_median(x, baseline_window)
    mad = np.median(np.abs(rel - np.median(rel))) * 1.4826 + 1e-6
    return np.clip(rel / mad, -3, 8)


def _smooth(x: np.ndarray, seconds: float) -> np.ndarray:
    k = max(1, int(seconds / STEP))
    return np.convolve(x, np.ones(k) / k, mode="same")


def _score(loud: np.ndarray, motion: np.ndarray, brightness: np.ndarray) -> np.ndarray:
    minute = int(60 / STEP)
    # A single hard cut (menu, map) is one huge motion sample; a median over 3 samples drops it
    m = np.copy(motion)
    if len(m) >= 3:
        m[1:-1] = np.median(np.stack([motion[:-2], motion[1:-1], motion[2:]]), axis=0)
    score = 0.6 * _robust_z(loud, minute) + 0.4 * _robust_z(m, minute)
    score = _smooth(score, 2.0)
    score[brightness < DARK_LEVEL] = -3  # loading and black screens
    return score


def _ts(seconds: float) -> str:
    s = max(0.0, seconds)
    return f"{int(s // 3600):02d}:{int(s % 3600 // 60):02d}:{s % 60:06.3f}"


def find_candidates(score: np.ndarray, duration: float, count: int,
                    min_seconds: float, max_seconds: float) -> List[dict]:
    """Strongest non-overlapping events, each fitted to the length rules."""
    taken = np.zeros(len(score), dtype=bool)
    order = np.argsort(score)[::-1]
    out: List[dict] = []
    for peak in order:
        if len(out) >= count or score[peak] < EVENT_THRESHOLD:
            break
        if taken[peak]:
            continue
        # The event is the stretch around the peak that stays above the threshold
        lo = peak
        while lo > 0 and score[lo - 1] >= EVENT_THRESHOLD * 0.6:
            lo -= 1
        hi = peak
        while hi < len(score) - 1 and score[hi + 1] >= EVENT_THRESHOLD * 0.6:
            hi += 1
        start = lo * STEP - PRE_ROLL
        end = (hi + 1) * STEP + POST_ROLL
        length = end - start
        if length < min_seconds:  # extend, mostly after the action so the payoff stays early
            extra = min_seconds - length
            start -= extra * 0.3
            end += extra * 0.7
        elif length > max_seconds:  # keep the window with the peak about a third of the way in
            start = max(start, peak * STEP - max_seconds * 0.35)
            end = start + max_seconds
        if start < 0:
            end, start = end - start, 0.0
        if end > duration:
            start, end = max(0.0, start - (end - duration)), duration
        a, b = int(start / STEP), int(np.ceil(end / STEP))
        if taken[max(0, a - 4): b + 4].any():  # overlaps (or touches) a better clip
            taken[lo: hi + 1] = True
            continue
        taken[a:b] = True
        out.append({
            "start": round(start, 2),
            "end": round(end, 2),
            "peak": round(peak * STEP, 2),
            "strength": float(np.max(score[a:b])) + float(np.mean(np.clip(score[a:b], 0, None))),
        })
    return out


def _frames_b64(video: Path, cand: dict) -> List[str]:
    images = []
    span = cand["end"] - cand["start"]
    for i in range(FRAMES_PER_CLIP):
        t = cand["start"] + span * (i + 0.5) / FRAMES_PER_CLIP
        proc = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", str(video), "-frames:v", "1",
             "-vf", "scale=448:-2", "-q:v", "5", "-f", "image2", "-c:v", "mjpeg", "-"],
            capture_output=True,
        )
        if proc.returncode == 0 and proc.stdout:
            images.append(base64.b64encode(proc.stdout).decode("ascii"))
    return images


RANK_PROMPT = """These are candidate clips from a raw video game recording (no commentary). For each candidate you get {frames} frames in time order. Judge which would make a great short-form clip: chases, crashes, shootouts, explosions, stunts, close calls, funny or surprising moments score high. Menus, maps, loading screens, and calm driving or walking score low.

Return ONLY JSON: {{"clips": [{{"candidate": 1, "score": 0-100, "title": "punchy title, max 8 words", "what_happens": "one sentence"}}]}} with one entry per candidate."""


def _rank_batch(api_key: str, model: str, video: Path, batch: List[dict]) -> List[dict]:
    content: list = [{"type": "text", "text": RANK_PROMPT.format(frames=FRAMES_PER_CLIP)}]
    for i, cand in enumerate(batch, start=1):
        content.append({"type": "text", "text": f"Candidate {i}:"})
        for img in cand["_frames"]:
            content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img}"}})
    resp = httpx.post(
        OPENROUTER_URL,
        json={
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
        },
        headers={"Authorization": f"Bearer {api_key}", "X-Title": "ClipperX"},
        timeout=httpx.Timeout(30.0, read=150.0),
    )
    if resp.status_code != 200:
        raise GameplayError(f"{model}: HTTP {resp.status_code} {resp.text[:200]}")
    text = resp.json()["choices"][0]["message"]["content"] or ""
    start, end = text.find("{"), text.rfind("}")
    data = json.loads(text[start: end + 1])
    return data.get("clips") or []


def rank_with_vision(video: Path, candidates: List[dict],
                     log: Callable[[str], None] = lambda _m: None) -> Optional[str]:
    """Adds ai_score/title/what_happens to candidates in place; returns the model used, or None."""
    api_key = os.environ.get("OPENROUTER_API_KEY")
    if not api_key or not candidates:
        return None
    for cand in candidates:
        cand["_frames"] = _frames_b64(video, cand)
    used = None
    models = list(VISION_MODELS)
    for i in range(0, len(candidates), CLIPS_PER_REQUEST):
        batch = candidates[i: i + CLIPS_PER_REQUEST]
        while models:
            try:
                results = _rank_batch(api_key, models[0], video, batch)
                for r in results:
                    idx = int(r.get("candidate", 0)) - 1
                    if 0 <= idx < len(batch):
                        batch[idx]["ai_score"] = max(0, min(100, int(r.get("score", 50))))
                        batch[idx]["title"] = str(r.get("title") or "").strip()[:80]
                        batch[idx]["what_happens"] = str(r.get("what_happens") or "").strip()[:300]
                used = models[0]
                break
            except Exception as exc:  # noqa: BLE001 - busy/limited free model: try the next one
                log(f"vision model {models[0]} failed: {exc}")
                models.pop(0)
    for cand in candidates:
        cand.pop("_frames", None)
    return used


def analyze(video: Path, duration: float, max_clips: int, min_seconds: float,
            max_seconds: float, use_ai: bool = True) -> dict:
    from app import jobs

    jobs.report("signals", None, "Measuring sound and motion")
    loud, motion, brightness = _signals(video, duration)
    score = _score(loud, motion, brightness)
    duration = duration or len(score) * STEP
    candidates = find_candidates(score, duration, max_clips * 2 if use_ai else max_clips,
                                 min_seconds, max_seconds)
    if not candidates:
        raise GameplayError("No stand-out moments found: the recording looks very even throughout.")

    top = max(c["strength"] for c in candidates)
    for c in candidates:
        c["signal_score"] = int(round(40 + 55 * c["strength"] / top))
    jobs.report("rank", None, "Ranking the candidate moments")
    model = rank_with_vision(video, candidates) if use_ai else None
    for c in candidates:
        ai = c.get("ai_score")
        c["final"] = c["signal_score"] if ai is None else round(0.4 * c["signal_score"] + 0.6 * ai)
    candidates.sort(key=lambda c: c["final"], reverse=True)
    if model:  # drop what the model called boring, unless that leaves too few
        good = [c for c in candidates if c.get("ai_score", 100) >= 35]
        candidates = good if len(good) >= min(3, len(candidates)) else candidates
    candidates = candidates[:max_clips]

    clips = []
    for i, c in enumerate(candidates, start=1):
        what = c.get("what_happens") or "Loud, fast moment (sound and motion spike)."
        clips.append({
            "clip_id": i,
            "title": c.get("title") or f"Highlight {i}",
            "start_time": _ts(c["start"]),
            "end_time": _ts(c["end"]),
            "duration_seconds": round(c["end"] - c["start"], 2),
            "virality_score": int(c["final"]),
            "hook_transcript": "",
            "reasoning": f"{what} Peak action at {_ts(c['peak'])[:8]}.",
            "transcript_lines": [],
        })
    label = "Gameplay signals" + (f" + {model}" if model else "")
    return {"clips": clips, "model": label}
