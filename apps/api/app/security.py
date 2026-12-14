"""
Who may call the API and how often.

- Optional shared API key (CLIPPERX_API_KEY): every /api/* call except /api/health must send
  `Authorization: Bearer <key>` or `X-API-Key: <key>`. The key is never logged.
- Per-client rate limit and daily quota on the expensive endpoints (analysis, rendering,
  link downloads), so strangers can't burn the Gemini/OpenRouter keys or the CPU.
  Limits are in memory: they reset on restart and apply per server process.
"""

import hashlib
import hmac
import threading
import time
from collections import defaultdict, deque
from typing import Deque, Dict, Optional, Tuple

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from app import config

OPEN_PATHS = ("/api/health",)
EXPENSIVE_PREFIXES = (
    "/api/analyze", "/api/clips-from-timestamps", "/api/render", "/api/jobs", "/api/uploads",
    "/api/post-text",
)
EXPENSIVE_EXACT = ("/api/downloads",)  # POST starts a download; polling is cheap


def presented_key(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get("x-api-key", "").strip()


def client_ip(request: Request) -> str:
    if config.TRUST_PROXY:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def client_identity(request: Request) -> str:
    """Rate-limit bucket: the API key's fingerprint when one is used, else the IP."""
    key = presented_key(request)
    if key:
        return "key:" + hashlib.sha256(key.encode()).hexdigest()[:16]
    return "ip:" + client_ip(request)


def is_expensive(method: str, path: str) -> bool:
    if method != "POST":
        return False
    return path.startswith(EXPENSIVE_PREFIXES) or path in EXPENSIVE_EXACT


class RateLimiter:
    """Sliding one-hour window plus a fixed daily count, per identity."""

    def __init__(self, per_hour: int, per_day: int):
        self.per_hour = per_hour
        self.per_day = per_day
        self._hour: Dict[str, Deque[float]] = defaultdict(deque)
        self._day: Dict[str, Tuple[int, int]] = {}
        self._lock = threading.Lock()

    def check(self, identity: str, now: Optional[float] = None) -> Optional[str]:
        """None when allowed (and counted); otherwise a user-facing reason."""
        now = now or time.time()
        with self._lock:
            if self.per_hour > 0:
                window = self._hour[identity]
                while window and now - window[0] > 3600:
                    window.popleft()
                if len(window) >= self.per_hour:
                    wait = int(3600 - (now - window[0])) // 60 + 1
                    return f"Too many requests: the limit is {self.per_hour} an hour. Try again in {wait} min."
            if self.per_day > 0:
                day = int(now // 86400)
                seen_day, count = self._day.get(identity, (day, 0))
                if seen_day != day:
                    count = 0
                if count >= self.per_day:
                    return f"Daily limit of {self.per_day} reached. It resets at midnight UTC."
                self._day[identity] = (day, count + 1)
            if self.per_hour > 0:
                self._hour[identity].append(now)
        return None


limiter = RateLimiter(config.RATE_LIMIT_PER_HOUR, config.DAILY_QUOTA)


class SecurityMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if request.method == "OPTIONS" or not path.startswith("/api/") or path in OPEN_PATHS:
            return await call_next(request)
        if config.API_KEY:
            if not hmac.compare_digest(presented_key(request).encode(), config.API_KEY.encode()):
                return JSONResponse(
                    {"detail": "This ClipperX server needs an access key. Add it in Settings."},
                    status_code=401,
                )
        if is_expensive(request.method, path):
            reason = limiter.check(client_identity(request))
            if reason:
                return JSONResponse({"detail": reason}, status_code=429)
            length = request.headers.get("content-length")
            # Reject oversized uploads before the body is read at all
            if length and length.isdigit() and int(length) > (config.MAX_UPLOAD_MB + 50) * 1024 * 1024:
                return JSONResponse(
                    {"detail": f"This upload is over the {config.MAX_UPLOAD_MB} MB limit."}, status_code=413
                )
        return await call_next(request)
