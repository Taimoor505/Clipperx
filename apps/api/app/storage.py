"""
Where source videos and campaign files live, how they get there safely, and when they go.

- Uploads are streamed to disk with a running size check (MAX_UPLOAD_MB) and must contain
  a real video stream (checked with ffprobe), not just a video-looking file name.
- A background janitor deletes uploads older than FILE_TTL_HOURS, assets older than
  ASSET_TTL_HOURS, and the oldest files first whenever the total passes MAX_DISK_GB.
  Using a file "touches" it, so anything in active use is never the oldest.
"""

import json
import logging
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import BinaryIO, Iterable, List, Optional, Tuple

from app import config

log = logging.getLogger("clipperx.storage")

VIDEO_SUFFIXES = ("mp4", "mov", "webm", "mkv", "m4v")
CHUNK = 1024 * 1024


class StorageError(ValueError):
    """A user-facing problem with an uploaded file (status 400/413)."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def ensure_dirs() -> None:
    for path in (config.UPLOAD_DIR, config.ASSET_DIR, config.PRESETS_DIR, config.TRANSCRIPT_DIR):
        path.mkdir(parents=True, exist_ok=True)


def copy_limited(src: BinaryIO, dest: Path, max_bytes: int, label: str = "File") -> int:
    """Copies src to dest in chunks; deletes dest and raises StorageError past max_bytes."""
    size = 0
    try:
        with dest.open("wb") as f:
            while chunk := src.read(CHUNK):
                size += len(chunk)
                if size > max_bytes:
                    raise StorageError(
                        f"{label} is over the {max_bytes // (1024 * 1024)} MB limit.", status=413
                    )
                f.write(chunk)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    return size


def has_video_stream(path: Path) -> bool:
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_type",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        return bool(json.loads(proc.stdout or "{}").get("streams"))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


def store_video(src: BinaryIO, filename: str) -> Tuple[str, Path]:
    """Saves an uploaded video under UPLOAD_DIR; returns (video_id, path)."""
    suffix = Path(filename or "").suffix.lower().lstrip(".")
    if suffix and suffix not in VIDEO_SUFFIXES:
        raise StorageError(f"Upload a video file ({', '.join(VIDEO_SUFFIXES)}), not .{suffix}.")
    suffix = "mp4" if suffix in ("", "m4v") else suffix
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    video_id = f"{uuid.uuid4().hex}.{suffix}"
    path = config.UPLOAD_DIR / video_id
    copy_limited(src, path, config.MAX_UPLOAD_MB * 1024 * 1024, "This video")
    if not has_video_stream(path):
        path.unlink(missing_ok=True)
        raise StorageError("That file has no video in it, or it's damaged.")
    return video_id, path


def touch(path: Path) -> None:
    try:
        path.touch(exist_ok=True)
    except OSError:
        pass


# --- Janitor ------------------------------------------------------------------------------

def _files(roots: Iterable[Path]) -> List[Path]:
    out = []
    for root in roots:
        if root.is_dir():
            out += [p for p in root.rglob("*") if p.is_file()]
    return out


def sweep(now: Optional[float] = None) -> dict:
    """One cleanup pass. Returns counts, for logs and tests."""
    now = now or time.time()
    removed, freed = 0, 0

    def drop(path: Path) -> None:
        nonlocal removed, freed
        try:
            size = path.stat().st_size
            path.unlink()
            removed += 1
            freed += size
        except OSError:
            pass  # in use (Windows) or already gone

    for root, hours in ((config.UPLOAD_DIR, config.FILE_TTL_HOURS), (config.ASSET_DIR, config.ASSET_TTL_HOURS)):
        if hours <= 0:
            continue
        for path in _files([root]):
            try:
                if now - path.stat().st_mtime > hours * 3600:
                    drop(path)
            except OSError:
                continue

    # Over the disk cap: oldest first, uploads before campaign assets
    cap = config.MAX_DISK_GB * 1024 ** 3
    if cap > 0:
        entries = []
        for rank, root in enumerate((config.UPLOAD_DIR, config.ASSET_DIR)):
            for path in _files([root]):
                try:
                    st = path.stat()
                except OSError:
                    continue
                entries.append((rank, st.st_mtime, st.st_size, path))
        total = sum(e[2] for e in entries)
        for _, _, size, path in sorted(entries, key=lambda e: (e[0], e[1])):
            if total <= cap:
                break
            drop(path)
            total -= size

    # Empty folders left by link downloads
    downloads = config.UPLOAD_DIR / "downloads"
    if downloads.is_dir():
        for sub in sorted(downloads.rglob("*"), reverse=True):
            if sub.is_dir():
                try:
                    sub.rmdir()
                except OSError:
                    pass
    if removed:
        log.info("janitor removed=%d freed_mb=%.1f", removed, freed / 1024 ** 2)
    return {"removed": removed, "freed_bytes": freed}


_janitor_started = False


def start_janitor() -> None:
    global _janitor_started
    if _janitor_started:
        return
    _janitor_started = True

    def loop() -> None:
        while True:
            try:
                sweep()
            except Exception:  # noqa: BLE001 - a failed sweep must never take the server down
                log.exception("janitor sweep failed")
            time.sleep(config.JANITOR_INTERVAL_SECONDS)

    threading.Thread(target=loop, name="clipperx-janitor", daemon=True).start()


def disk_usage() -> dict:
    files = _files([config.UPLOAD_DIR, config.ASSET_DIR])
    total = 0
    for p in files:
        try:
            total += p.stat().st_size
        except OSError:
            pass
    free = shutil.disk_usage(config.DATA_DIR if config.DATA_DIR.exists() else Path.home()).free
    return {"used_bytes": total, "cap_bytes": int(config.MAX_DISK_GB * 1024 ** 3), "free_bytes": free}
