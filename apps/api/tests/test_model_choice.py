"""The user can insist on one clip-picking model: no quiet switch to a free fallback."""

import time

import pytest
from fastapi.testclient import TestClient

from conftest import make_words, segments_from_words


@pytest.fixture()
def client():
    from app.main import app

    with TestClient(app) as c:
        yield c


@pytest.fixture()
def picked(monkeypatch):
    """Records what the endpoint asks pick_clips for, then fails the pick (no model needed)."""
    from app import transcript_pipeline as tp

    seen = {}
    segments = segments_from_words(make_words(["One short sentence here."] * 5))

    def fake_pick(segments, max_clips, model, min_s, max_s, **kwargs):
        seen.update(model=model, **kwargs)
        raise tp.PipelineError("model said no")

    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    monkeypatch.setattr(tp, "cached_transcript", lambda *a, **k: segments)
    monkeypatch.setattr(tp, "pick_clips", fake_pick)
    return seen


def _upload(client, clip):
    with open(clip, "rb") as fh:
        r = client.post("/api/uploads", files={"video": (clip.name, fh, "video/mp4")})
    assert r.status_code == 200, r.text
    return r.json()["video_id"]


def _run_job(client, form):
    r = client.post("/api/jobs/analyze", data=form)
    assert r.status_code == 200, r.text
    job_id = r.json()["job_id"]
    for _ in range(100):
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in ("done", "failed", "cancelled"):
            return job
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def test_always_use_model_turns_fallback_off(client, picked, landscape_clip):
    job = _run_job(client, {"video_id": _upload(client, landscape_clip), "engine": "transcript",
                            "llm_model": "nvidia/nemotron-3-ultra-550b-a55b:free",
                            "model_fallback": "false"})
    assert job["status"] == "failed" and "model said no" in job["error"]
    assert picked["model"] == "nvidia/nemotron-3-ultra-550b-a55b:free"
    assert picked["allow_fallback"] is False


def test_fallback_follows_server_setting_by_default(client, picked, landscape_clip):
    _run_job(client, {"video_id": _upload(client, landscape_clip), "engine": "transcript",
                      "llm_model": "some/model"})
    # None = CLIPPERX_MODEL_FALLBACK decides (on unless the server turned it off)
    assert picked["allow_fallback"] is None
