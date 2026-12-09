"""
Runtime settings, all from environment variables (a .env file in apps/api is loaded too).
Every value has a default that works for local development.
"""

import logging
import os
import sys
from pathlib import Path
from typing import List


def _load_dotenv() -> None:
    """Minimal .env reader (KEY=VALUE lines); real environment variables win."""
    path = Path(__file__).resolve().parent.parent / ".env"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and value and key not in os.environ:
            os.environ[key] = value


_load_dotenv()


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def _list(name: str, default: str) -> List[str]:
    return [part.strip().rstrip("/") for part in os.environ.get(name, default).split(",") if part.strip()]


# --- Storage ------------------------------------------------------------------------------
# Not the system temp dir: that can be wiped between requests or deployments. Docker sets
# /data (mount a volume there); the desktop app sets %LOCALAPPDATA%\ClipperX.
DATA_DIR = Path(os.environ.get("CLIPPERX_DATA_DIR") or Path.home() / ".clipperx")
UPLOAD_DIR = Path(os.environ.get("CLIPPERX_UPLOAD_DIR") or DATA_DIR / "uploads")
ASSET_DIR = Path(os.environ.get("CLIPPERX_ASSETS_DIR") or DATA_DIR / "assets")
PRESETS_DIR = Path(os.environ.get("CLIPPERX_PRESETS_DIR") or DATA_DIR / "presets")
# Desktop app (one user): a single presets file, as before
PRESETS_FILE = os.environ.get("CLIPPERX_PRESETS_FILE") or ""
TRANSCRIPT_DIR = Path(os.environ.get("TRANSCRIPT_CACHE_DIR") or DATA_DIR / "transcripts")

MAX_UPLOAD_MB = _int("MAX_UPLOAD_MB", 4096)
MAX_DOWNLOAD_MB = _int("MAX_DOWNLOAD_MB", 4096)
FILE_TTL_HOURS = _float("CLIPPERX_FILE_TTL_HOURS", 24)  # uploads and link imports
ASSET_TTL_HOURS = _float("CLIPPERX_ASSET_TTL_HOURS", 24 * 30)  # music/intro files; 0 keeps forever
MAX_DISK_GB = _float("CLIPPERX_MAX_DISK_GB", 50)  # all uploads + assets together
JANITOR_INTERVAL_SECONDS = _int("CLIPPERX_JANITOR_INTERVAL", 600)

# --- Security -----------------------------------------------------------------------------
CORS_ORIGINS = _list(
    "CLIPPERX_CORS_ORIGINS",
    "http://localhost:3000,http://127.0.0.1:3000,http://127.0.0.1:47800",
)
API_KEY = os.environ.get("CLIPPERX_API_KEY", "")
RATE_LIMIT_PER_HOUR = _int("CLIPPERX_RATE_LIMIT_PER_HOUR", 60)  # expensive calls per client; 0 = off
DAILY_QUOTA = _int("CLIPPERX_DAILY_QUOTA", 0)  # expensive calls per client per day; 0 = off
TRUST_PROXY = os.environ.get("CLIPPERX_TRUST_PROXY", "") == "1"  # read X-Forwarded-For

# --- Work ---------------------------------------------------------------------------------
MAX_PARALLEL_JOBS = max(1, _int("CLIPPERX_MAX_JOBS", 1))
DESKTOP = os.environ.get("CLIPPERX_DESKTOP") == "1"


def setup_logging() -> None:
    """One structured-ish line per event: time level logger message key=value..."""
    if logging.getLogger("clipperx").handlers:
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger("clipperx")
    root.addHandler(handler)
    root.setLevel(os.environ.get("CLIPPERX_LOG_LEVEL", "INFO").upper())
    root.propagate = False
