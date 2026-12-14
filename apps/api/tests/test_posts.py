"""Post text per platform, written by a model from the clip's own transcript."""

import json

import pytest
from fastapi.testclient import TestClient

ANSWER = {
    "youtube_title": "Why he shut the office for GTA 6 " + "x" * 120,
    "youtube_description": "He closed the office for a day. #gta6",
    "instagram_short": "Would your boss do this?",
    "instagram_long": "First paragraph.\n\nSecond paragraph.",
    "instagram_offtopic": "Why the sky is blue.\n\nShort waves scatter more.",
    "tiktok": "He shut the office for GTA 6",
    "x": "He shut the whole office for a game.",
    "hashtags": ["#GTA6", "gta6", "office culture", "#podcast", "#a1", "#b2", "#c3"],
}
BODY = {"title": "Shut down office", "transcript": "So we shut the office for GTA 6.", "llm_model": "my/model"}


@pytest.fixture()
def client():
    from app.main import app

    with TestClient(app) as c:
        yield c


@pytest.fixture()
def model(monkeypatch):
    """Replaces the model call; `answers` maps a model name to its text or an exception."""
    from app import transcript_pipeline as tp

    state = {"calls": [], "prompts": [], "answers": {"my/model": json.dumps(ANSWER)}}

    def complete(api_key, model_name, prompt):
        state["calls"].append(model_name)
        state["prompts"].append(prompt)
        answer = state["answers"].get(model_name, tp.PipelineError("busy"))
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    monkeypatch.setattr(tp, "FREE_MODEL_CHAIN", ["backup/model"])
    monkeypatch.setattr(tp, "_complete", complete)
    return state


def test_posts_are_cleaned_and_limited(client, model):
    r = client.post("/api/post-text", json=BODY)
    assert r.status_code == 200, r.text
    got = r.json()
    assert len(got["youtube_title"]) <= 100
    assert "#" not in got["youtube_description"]  # tags are added once, from the list
    assert got["instagram_long"] == ANSWER["instagram_long"]  # paragraphs survive
    assert got["hashtags"] == ["#GTA6", "#officeculture", "#podcast", "#a1", "#b2"]
    assert got["model"] == "my/model"
    assert "So we shut the office for GTA 6." in model["prompts"][0]


def test_missing_text_is_an_error_not_an_empty_post(client, model):
    model["answers"]["my/model"] = json.dumps({"youtube_title": "only this"})
    r = client.post("/api/post-text", json={**BODY, "model_fallback": False})
    assert r.status_code == 502


def test_fallback_and_always_use(client, model):
    model["answers"] = {"backup/model": json.dumps(ANSWER)}
    assert client.post("/api/post-text", json=BODY).json()["model"] == "backup/model"
    model["calls"].clear()
    r = client.post("/api/post-text", json={**BODY, "model_fallback": False})
    assert r.status_code == 502 and "busy" in r.json()["detail"]
    assert model["calls"] == ["my/model"]


def test_clip_without_words_is_rejected(client, model):
    r = client.post("/api/post-text", json={**BODY, "title": " ", "transcript": ""})
    assert r.status_code == 400 and not model["calls"]


def test_post_text_counts_against_the_rate_limit():
    from app.security import is_expensive

    assert is_expensive("POST", "/api/post-text")
