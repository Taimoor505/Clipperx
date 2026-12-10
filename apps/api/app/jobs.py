"""
Long-running analysis as background jobs with real progress and cancellation.

An HTTP request that runs for 20 minutes dies on most hosts (proxies, serverless limits,
a dropped Wi-Fi connection). Instead the client starts a job, gets an id at once, and polls
GET /api/jobs/{id}. Progress comes only from real work:

  stage      fraction
  transcribe Whisper's position in the audio / audio length
  rank       unknown (None): a model is choosing clips; shown as a stage, never a fake %
  build      unknown (None): snapping clips to sentences
  upload     unknown (None): sending the video to Gemini

Jobs run in a small thread pool inside this process (CLIPPERX_MAX_JOBS, default 1: Whisper
already uses every core). They survive client disconnects but not a server restart.
Cancellation is cooperative: the work checks `check_cancelled()` between steps and inside
transcription, so a cancel takes effect within a few seconds.
"""

import contextvars
import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional

from app import config

log = logging.getLogger("clipperx.jobs")
FINISHED = ("done", "failed", "cancelled")
KEEP_FINISHED_SECONDS = 3600


class JobCancelled(Exception):
    pass


@dataclass
class Job:
    id: str
    kind: str
    owner: str
    dedupe_key: str
    status: str = "queued"  # queued | running | done | failed | cancelled
    stage: str = "queued"
    progress: Optional[float] = None  # 0..1 for the current stage, None when unknown
    message: str = ""
    result: Any = None
    error: str = ""
    error_status: int = 0
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)
    cancel_event: threading.Event = field(default_factory=threading.Event)

    def public(self) -> dict:
        return {
            "job_id": self.id, "kind": self.kind, "status": self.status, "stage": self.stage,
            "progress": None if self.progress is None else round(self.progress, 3),
            "message": self.message, "error": self.error or None,
            "error_status": self.error_status or None,
            "result": self.result if self.status == "done" else None,
            "elapsed_seconds": round(time.time() - self.created, 1),
        }


_current: contextvars.ContextVar = contextvars.ContextVar("clipperx_job", default=None)


def current() -> Optional[Job]:
    return _current.get()


def report(stage: str, progress: Optional[float] = None, message: str = "") -> None:
    """Called from inside work; a no-op outside a job (plain synchronous requests)."""
    job = current()
    if job is None:
        return
    if job.cancel_event.is_set():
        raise JobCancelled()
    job.stage = stage
    job.progress = None if progress is None else max(0.0, min(1.0, progress))
    if message:
        job.message = message
    job.updated = time.time()


def check_cancelled() -> None:
    job = current()
    if job is not None and job.cancel_event.is_set():
        raise JobCancelled()


class JobManager:
    def __init__(self, workers: int):
        self._jobs: Dict[str, Job] = {}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="clipperx-job")

    def submit(self, kind: str, owner: str, dedupe_key: str, work: Callable[[], Any],
               error_mapper: Callable[[Exception], tuple]) -> Job:
        """
        Starts `work` in the background. The same owner starting identical work while it is
        still queued/running gets the existing job back (a double click never runs twice).
        `error_mapper(exc)` turns an exception into (http_status, user message).
        """
        with self._lock:
            self._prune()
            for job in self._jobs.values():
                if job.owner == owner and job.dedupe_key == dedupe_key and job.status not in FINISHED:
                    return job
            job = Job(id=uuid.uuid4().hex, kind=kind, owner=owner, dedupe_key=dedupe_key)
            self._jobs[job.id] = job

        def run() -> None:
            token = _current.set(job)
            try:
                if job.cancel_event.is_set():
                    raise JobCancelled()
                job.status, job.stage = "running", "starting"
                started = time.time()
                job.result = work()
                job.status, job.stage, job.progress = "done", "done", 1.0
                log.info("job done id=%s kind=%s seconds=%.1f", job.id, kind, time.time() - started)
            except JobCancelled:
                job.status, job.stage = "cancelled", "cancelled"
                log.info("job cancelled id=%s kind=%s", job.id, kind)
            except Exception as exc:  # noqa: BLE001 - every failure is reported to the client
                status, message = error_mapper(exc)
                job.status, job.error, job.error_status = "failed", message, status
                level = logging.ERROR if status >= 500 and status != 502 else logging.WARNING
                log.log(level, "job failed id=%s kind=%s status=%s error=%s", job.id, kind, status, message[:300])
            finally:
                job.updated = time.time()
                _current.reset(token)

        self._pool.submit(run)
        return job

    def get(self, job_id: str, owner: str) -> Optional[Job]:
        job = self._jobs.get(job_id)
        return job if job and job.owner == owner else None

    def cancel(self, job_id: str, owner: str) -> Optional[Job]:
        job = self.get(job_id, owner)
        if job and job.status not in FINISHED:
            job.cancel_event.set()
            if job.status == "queued":
                job.status, job.stage = "cancelled", "cancelled"
        return job

    def _prune(self) -> None:
        cutoff = time.time() - KEEP_FINISHED_SECONDS
        for job_id in [j.id for j in self._jobs.values() if j.status in FINISHED and j.updated < cutoff]:
            self._jobs.pop(job_id, None)


manager = JobManager(config.MAX_PARALLEL_JOBS)
