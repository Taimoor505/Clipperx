"""Uploads, storage cleanup, CORS/auth/rate limits, background jobs, and render output checks."""

import io
import json
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import needs_ffmpeg


@pytest.fixture()
def client():
    from app.main import app

    with TestClient(app) as c:
        yield c


def _ffprobe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=codec_type,width,height:stream_side_data=rotation:format=duration",
         "-of", "json", str(path)], capture_output=True, text=True,
    ).stdout
    return json.loads(out)


# --- Uploads --------------------------------------------------------------------------------

def test_upload_rejects_wrong_extension(client):
    r = client.post("/api/uploads", files={"video": ("evil.exe", b"MZ" * 100, "application/octet-stream")})
    assert r.status_code == 400
    assert "video file" in r.json()["detail"]


@needs_ffmpeg
def test_upload_rejects_fake_video(client):
    r = client.post("/api/uploads", files={"video": ("notes.mp4", b"just some text" * 100, "video/mp4")})
    assert r.status_code == 400
    assert "no video" in r.json()["detail"]


def test_upload_enforces_size_limit(client, monkeypatch):
    from app import config

    monkeypatch.setattr(config, "MAX_UPLOAD_MB", 1)
    before = set(config.UPLOAD_DIR.iterdir())
    r = client.post("/api/uploads", files={"video": ("big.mp4", b"\0" * (2 * 1024 * 1024 + 10), "video/mp4")})
    assert r.status_code == 413
    assert set(config.UPLOAD_DIR.iterdir()) == before  # the partial file was removed


@needs_ffmpeg
def test_upload_real_video_and_unknown_id(client, landscape_clip):
    r = client.post("/api/uploads", files={"video": ("clip.mp4", landscape_clip.read_bytes(), "video/mp4")})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["video_id"].endswith(".mp4")
    assert 3.5 < body["duration_seconds"] < 4.5
    r = client.post("/api/jobs/analyze", data={"video_id": "0" * 32 + ".mp4"})
    assert r.status_code == 404


# --- Janitor --------------------------------------------------------------------------------

def test_janitor_removes_expired_and_enforces_disk_cap(monkeypatch, tmp_path):
    from app import config, storage

    uploads, assets = tmp_path / "u", tmp_path / "a"
    uploads.mkdir()
    assets.mkdir()
    monkeypatch.setattr(config, "UPLOAD_DIR", uploads)
    monkeypatch.setattr(config, "ASSET_DIR", assets)
    monkeypatch.setattr(config, "FILE_TTL_HOURS", 1)
    monkeypatch.setattr(config, "ASSET_TTL_HOURS", 0)  # keep assets forever
    now = time.time()

    def make(path: Path, size: int, age_h: float):
        path.write_bytes(b"x" * size)
        os.utime(path, (now - age_h * 3600, now - age_h * 3600))

    make(uploads / "old.mp4", 10, 2)
    make(uploads / "new.mp4", 10, 0.1)
    make(assets / "ancient.mp3", 10, 1000)
    result = storage.sweep(now)
    assert result["removed"] == 1
    assert not (uploads / "old.mp4").exists()
    assert (uploads / "new.mp4").exists() and (assets / "ancient.mp3").exists()

    # Disk cap: 25 bytes total allowed; uploads go first, oldest first
    monkeypatch.setattr(config, "MAX_DISK_GB", 25 / 1024 ** 3)
    make(uploads / "a.mp4", 10, 0.5)
    make(uploads / "b.mp4", 10, 0.2)
    storage.sweep(now)
    left = sorted(p.name for p in list(uploads.iterdir()) + list(assets.iterdir()))
    assert left == ["ancient.mp3", "new.mp4"]


# --- Presets per client -----------------------------------------------------------------------

def test_presets_are_per_client(client):
    a = {"X-ClipperX-Client": "client-aaaaaaaa"}
    b = {"X-ClipperX-Client": "client-bbbbbbbb"}
    assert client.put("/api/presets", json={"presets": [{"name": "A"}]}, headers=a).status_code == 200
    assert client.get("/api/presets", headers=a).json()["presets"] == [{"name": "A"}]
    assert client.get("/api/presets", headers=b).json() == {"presets": []}


# --- CORS / auth / rate limits ----------------------------------------------------------------

def test_cors_only_allows_configured_origins(client):
    ok = client.get("/api/health", headers={"Origin": "http://localhost:3000"})
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:3000"
    assert "access-control-allow-credentials" not in ok.headers
    bad = client.get("/api/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in bad.headers


def test_api_key_required_when_configured(client, monkeypatch):
    from app import config

    monkeypatch.setattr(config, "API_KEY", "s3cret-key")
    assert client.get("/api/health").status_code == 200  # health stays open
    assert client.get("/api/presets").status_code == 401
    assert client.get("/api/presets", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/api/presets", headers={"Authorization": "Bearer s3cret-key"}).status_code == 200
    assert client.get("/api/presets", headers={"X-API-Key": "s3cret-key"}).status_code == 200


def test_rate_limit_on_expensive_endpoints(client, monkeypatch):
    from app import security

    monkeypatch.setattr(security, "limiter", security.RateLimiter(per_hour=2, per_day=0))
    codes = [client.post("/api/uploads", files={"video": ("x.exe", b"1", "x")}).status_code for _ in range(3)]
    assert codes[:2] == [400, 400] and codes[2] == 429
    # Cheap reads are not counted
    assert client.get("/api/presets").status_code == 200


def test_daily_quota():
    from app.security import RateLimiter

    limiter = RateLimiter(per_hour=0, per_day=2)
    assert limiter.check("ip:1", now=1000) is None
    assert limiter.check("ip:1", now=1001) is None
    assert "Daily limit" in limiter.check("ip:1", now=1002)
    assert limiter.check("ip:1", now=1000 + 86400) is None  # next day


# --- Jobs -----------------------------------------------------------------------------------

def _wait(job, timeout=5.0):
    deadline = time.time() + timeout
    while job.status not in ("done", "failed", "cancelled") and time.time() < deadline:
        time.sleep(0.02)
    return job


def test_job_dedupes_reports_and_finishes():
    from app import jobs

    manager = jobs.JobManager(1)
    gate = threading.Event()
    seen = []

    def work():
        jobs.report("transcribe", 0.5, "halfway")
        seen.append(jobs.current().stage)
        gate.wait(2)
        return {"clips": [1]}

    first = manager.submit("analyze", "me", "same", work, lambda e: (500, str(e)))
    again = manager.submit("analyze", "me", "same", work, lambda e: (500, str(e)))
    assert again is first  # double click: one job
    gate.set()
    _wait(first)
    assert first.status == "done" and first.public()["result"] == {"clips": [1]}
    assert seen == ["transcribe"]
    assert manager.get(first.id, "someone-else") is None


def test_job_cancel_and_failure_mapping():
    from app import jobs

    manager = jobs.JobManager(1)
    started = threading.Event()

    def slow():
        started.set()
        for _ in range(200):
            jobs.report("transcribe", None)
            time.sleep(0.01)
        return "finished"

    job = manager.submit("analyze", "me", "k1", slow, lambda e: (500, str(e)))
    started.wait(2)
    manager.cancel(job.id, "me")
    assert _wait(job).status == "cancelled"

    def boom():
        raise ValueError("model said nonsense")

    failed = _wait(manager.submit("analyze", "me", "k2", boom, lambda e: (502, f"mapped: {e}")))
    assert failed.status == "failed" and failed.public()["error"] == "mapped: model said nonsense"
    assert failed.public()["error_status"] == 502


def test_job_endpoints_are_owner_scoped(client):
    from app import jobs

    job = jobs.manager.submit("analyze", "client:owner-aaaaaaaa", "k", lambda: {"ok": True}, lambda e: (500, ""))
    _wait(job)
    mine = client.get(f"/api/jobs/{job.id}", headers={"X-ClipperX-Client": "owner-aaaaaaaa"})
    assert mine.status_code == 200 and mine.json()["result"] == {"ok": True}
    other = client.get(f"/api/jobs/{job.id}", headers={"X-ClipperX-Client": "owner-bbbbbbbb"})
    assert other.status_code == 404


# --- Rendering ------------------------------------------------------------------------------

def _render(client, video_path: Path, **form) -> Path:
    up = client.post("/api/uploads", files={"video": (video_path.name, video_path.read_bytes(), "video/mp4")})
    assert up.status_code == 200, up.text
    data = {"video_id": up.json()["video_id"], "start_time": "00:00:00.500", "end_time": "00:00:02.500",
            "burn_captions": "false", "dynamic_zoom": "false", **form}
    r = client.post("/api/render", data=data)
    assert r.status_code == 200, r.text[:2000]
    out = video_path.parent / f"out_{video_path.stem}_{form.get('framing', 'auto')}.mp4"
    out.write_bytes(r.content)
    return out


@needs_ffmpeg
@pytest.mark.parametrize("fixture_name", ["rotated_phone_clip", "portrait_clip", "landscape_clip"])
def test_render_is_upright_1080x1920_with_audio(client, request, fixture_name):
    src = request.getfixturevalue(fixture_name)
    out = _render(client, src, framing="fit")
    info = _ffprobe(out)
    video = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert (video["width"], video["height"]) == (1080, 1920)
    assert not any("rotation" in sd for sd in video.get("side_data_list") or [])
    assert any(s["codec_type"] == "audio" for s in info["streams"])
    assert abs(float(info["format"]["duration"]) - 2.0) < 0.15


def test_ffmpeg_failure_has_clear_message():
    from fastapi import HTTPException

    from app.main import run_ffmpeg

    with pytest.raises(HTTPException) as err:
        run_ffmpeg(["ffmpeg", "-v", "error", "-i", "definitely-missing.mp4", "out.mp4"])
    assert err.value.status_code == 500
    assert "definitely-missing.mp4" in err.value.detail
