"""
Automatic checks on a finished render, so a broken clip is caught before the creator posts it.

One ffprobe call for the streams and one decode pass for black frames and loudness. The
result travels with the render (the X-ClipperX-QA header, or "qa" in the desktop's JSON).
"""

import json
import logging
import re
import subprocess
from pathlib import Path
from typing import Optional, Tuple

log = logging.getLogger("clipperx.qa")

TARGET_LUFS = -14.0
LOUDNESS_TOLERANCE = 3.0  # LU either side of the target before it counts as a problem
BLACK_SHARE = 0.5  # more than half the clip black is a problem
DURATION_TOLERANCE = 0.3  # seconds


def _probe(path: Path) -> dict:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        capture_output=True, text=True,
    )
    return json.loads(proc.stdout or "{}")


def _measure(path: Path, with_audio: bool) -> Tuple[float, Optional[float], Optional[float]]:
    """(seconds of black, integrated loudness LUFS, true peak dBFS) from one decode pass."""
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
           "-vf", "blackdetect=d=0.1:pix_th=0.10"]
    if with_audio:
        cmd += ["-af", "ebur128=peak=true"]
    cmd += ["-f", "null", "-"]
    err = subprocess.run(cmd, capture_output=True, text=True).stderr
    black = sum(float(d) for d in re.findall(r"black_duration:\s*([\d.]+)", err))
    lufs = peak = None
    if with_audio and "Summary:" in err:
        summary = err[err.rfind("Summary:"):]
        m = re.search(r"I:\s+(-?[\d.]+|-inf) LUFS", summary)
        lufs = float(m.group(1)) if m and m.group(1) != "-inf" else float("-inf")
        m = re.search(r"Peak:\s+(-?[\d.]+|-inf) dBFS", summary)
        peak = float(m.group(1)) if m and m.group(1) != "-inf" else None
    return black, lufs, peak


def check(path: Path, expected_size: Tuple[int, int], expected_duration: Optional[float],
          expect_audio: bool) -> dict:
    """
    Facts about the file and a list of plain-language problems; ok is True when there are none.
    `expected_duration` None skips the length check (e.g. an intro/outro was joined on).
    """
    info = _probe(path)
    streams = info.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    problems = []
    if video is None:
        return {"ok": False, "problems": ["The render has no video."]}

    width, height = int(video.get("width") or 0), int(video.get("height") or 0)
    duration = float((info.get("format") or {}).get("duration") or video.get("duration") or 0)
    rotated = any("rotation" in sd and float(sd.get("rotation") or 0) != 0
                  for sd in video.get("side_data_list") or [])
    black, lufs, peak = _measure(path, audio is not None)

    if (width, height) != tuple(expected_size):
        problems.append(f"Size is {width}x{height}, expected {expected_size[0]}x{expected_size[1]}.")
    if rotated:
        problems.append("The video carries a rotation flag and may play sideways.")
    if expected_duration is not None:
        if duration < expected_duration - DURATION_TOLERANCE:
            problems.append(f"Too short: {duration:.1f} s instead of {expected_duration:.1f} s.")
        elif duration > expected_duration + DURATION_TOLERANCE:
            problems.append(f"Too long: {duration:.1f} s instead of {expected_duration:.1f} s.")
    if duration and black / duration > BLACK_SHARE:
        problems.append(f"Mostly black frames ({black:.1f} of {duration:.1f} s).")
    if expect_audio and audio is None:
        problems.append("No audio track.")
    elif audio is not None and lufs is not None:
        if lufs < -50:
            problems.append("The audio is silent.")
        elif abs(lufs - TARGET_LUFS) > LOUDNESS_TOLERANCE:
            problems.append(f"Loudness is {lufs:.1f} LUFS, target is {TARGET_LUFS:.0f}.")
    if peak is not None and peak > -0.5:
        problems.append(f"Audio peaks at {peak:.1f} dBFS and may clip on phones.")

    result = {
        "ok": not problems,
        "width": width,
        "height": height,
        "duration": round(duration, 2),
        "has_audio": audio is not None,
        "loudness_lufs": None if lufs is None or lufs == float("-inf") else round(lufs, 1),
        "true_peak_db": peak,
        "black_seconds": round(black, 2),
        "problems": problems,
    }
    if problems:
        log.warning("render QA problems for %s: %s", path.name, "; ".join(problems))
    return result
