"""Shared fixtures. Every test runs against a throwaway data directory."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import List

import pytest

API_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(API_ROOT))

# Set before app.main is imported: storage paths and auth are read at import time
_DATA = Path(tempfile.mkdtemp(prefix="clipperx_test_data_"))
os.environ["CLIPPERX_DATA_DIR"] = str(_DATA)
os.environ.pop("CLIPPERX_API_KEY", None)
os.environ.setdefault("CLIPPERX_RATE_LIMIT_PER_HOUR", "0")  # off unless a test turns it on

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg is not installed")


def make_words(sentences: List[str], start: float = 0.0, word_len: float = 0.3,
               word_gap: float = 0.1, sentence_gap: float = 0.8) -> List[dict]:
    """Whisper-style words {word, start, end} for these sentences, in absolute seconds."""
    words, t = [], start
    for sentence in sentences:
        for token in sentence.split():
            words.append({"word": token, "start": round(t, 3), "end": round(t + word_len, 3)})
            t += word_len + word_gap
        t += sentence_gap - word_gap
    return words


def segments_from_words(words: List[dict], per_segment: int = 12) -> List[dict]:
    segs = []
    for i in range(0, len(words), per_segment):
        chunk = words[i:i + per_segment]
        segs.append({
            "start": chunk[0]["start"], "end": chunk[-1]["end"],
            "text": " ".join(w["word"] for w in chunk), "words": chunk,
        })
    return segs


def ffmpeg(*args: str) -> None:
    proc = subprocess.run(["ffmpeg", "-y", "-v", "error", *args], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


@pytest.fixture(scope="session")
def media_dir() -> Path:
    path = Path(tempfile.mkdtemp(prefix="clipperx_test_media_"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture(scope="session")
def landscape_clip(media_dir: Path) -> Path:
    """4 s of 640x360 test pattern with a 440 Hz tone."""
    out = media_dir / "landscape.mp4"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=4",
           "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=4",
           "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-shortest", str(out))
    return out


@pytest.fixture(scope="session")
def rotated_phone_clip(landscape_clip: Path, media_dir: Path) -> Path:
    """Phone-style file: stored 640x360 but tagged to display rotated 90 degrees (360x640)."""
    out = media_dir / "rotated.mp4"
    ffmpeg("-display_rotation:v:0", "90", "-i", str(landscape_clip), "-c", "copy", str(out))
    return out


@pytest.fixture(scope="session")
def portrait_clip(media_dir: Path) -> Path:
    """A native 9:16 phone recording (no rotation tag)."""
    out = media_dir / "portrait.mp4"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=360x640:rate=30:duration=3",
           "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=48000:duration=3",
           "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-shortest", str(out))
    return out
