"""Phase 2: sentence-level selection, long-video windows, rubric scoring, review flags."""

import json
import re

import pytest

from conftest import make_words, segments_from_words

TOPICS = [
    "Nobody tells you that saving money starts with writing every expense down.",
    "I tracked every coffee for a year and it changed how I think about spending.",
    "The surprising part was that small costs added up to a vacation every year.",
    "So now I review the numbers every Sunday morning before anything else.",
    "Here is the thing about hiring that most founders get completely wrong.",
    "They hire for skills when the real problem is usually trust and communication.",
    "We once hired a brilliant engineer who never told anyone when he was stuck.",
    "It cost us three months and almost the whole company before we noticed.",
    "Now every interview has one question about a time they asked for help.",
    "That single question has saved us more money than any tool we bought.",
]


def long_transcript(minutes: float = 60.0) -> list:
    """Whisper-like segments of repeating sentences that last about `minutes`."""
    sentences, t, i = [], 0.0, 0
    while t < minutes * 60:
        sentences.append(TOPICS[i % len(TOPICS)])
        t += len(TOPICS[i % len(TOPICS)].split()) * 0.4 + 0.7
        i += 1
    return segments_from_words(make_words(sentences))


# --- Sentence index ---------------------------------------------------------------------------

def test_sentence_index_breaks_on_punctuation_and_pauses():
    from app import editorial

    words = make_words(["Hello there.", "no punctuation here"]) + [
        {"word": "after", "start": 20.0, "end": 20.3},  # 1.5 s pause before this word
        {"word": "pause", "start": 20.4, "end": 20.7},
    ]
    # "here" ends near 2.3 s; the next word starts at 20 s: the pause ends the sentence
    sentences = editorial.sentence_index(segments_from_words(words, 50))
    assert [s["text"] for s in sentences] == ["Hello there.", "no punctuation here", "after pause"]
    assert [s["id"] for s in sentences] == [0, 1, 2]
    assert sentences[1]["start"] == words[2]["start"] and sentences[1]["end"] == words[4]["end"]


# --- Windows ------------------------------------------------------------------------------------

def test_long_transcripts_are_split_into_overlapping_windows():
    from app import editorial

    sentences = editorial.sentence_index(long_transcript(60))
    windows = editorial.windows(sentences)
    assert len(windows) >= 5
    for w in windows:
        assert w[-1]["end"] - w[0]["start"] <= editorial.WINDOW_SECONDS + 30
    covered = {s["id"] for w in windows for s in w}
    assert covered == {s["id"] for s in sentences}
    for a, b in zip(windows, windows[1:]):
        assert a[-1]["id"] >= b[0]["id"], "consecutive windows must overlap"


def test_short_transcript_is_one_window():
    from app import editorial

    sentences = editorial.sentence_index(long_transcript(8))
    assert len(editorial.windows(sentences)) == 1


# --- Rubric scoring ------------------------------------------------------------------------------

def test_final_score_is_computed_in_code_from_weights():
    from app import editorial

    perfect = {k: 10 for k in editorial.RUBRIC}
    assert editorial.final_score(perfect) == 100
    assert editorial.final_score({k: 0 for k in editorial.RUBRIC}) == 0
    only_hook = {k: 0 for k in editorial.RUBRIC} | {"hook": 10}
    weights = editorial.load_weights()
    assert editorial.final_score(only_hook) == pytest.approx(100 * weights["hook"] / sum(weights.values()), abs=0.01)


def test_weights_are_configurable(monkeypatch):
    from app import editorial

    monkeypatch.setenv("CLIPPERX_SCORE_WEIGHTS", "hook=1,payoff=1")
    weights = editorial.load_weights()
    assert weights["hook"] == 1 and weights["payoff"] == 1 and weights["emotion"] == 0
    assert editorial.final_score({"hook": 10, "payoff": 0}, weights) == 50


def test_rubric_coerces_messy_values():
    from app import editorial

    rubric = editorial.clean_rubric({"hook": "8/10", "emotion": "7.5", "payoff": 42, "standalone": None})
    assert rubric["hook"] == 8 and rubric["emotion"] == 7.5
    assert rubric["payoff"] == 10  # clamped
    assert rubric["standalone"] == 0 and "standalone" in rubric["_missing"]


# --- Candidates from sentence ids ------------------------------------------------------------------

def _sentences():
    from app import editorial

    return editorial.sentence_index(segments_from_words(make_words(TOPICS)))


def test_id_candidates_get_exact_sentence_boundaries_and_hook_start():
    from app import editorial

    sentences = _sentences()
    raw = {"start_id": 4, "end_id": 8, "hook_sentence_id": 5, "title": "Hiring for trust",
           "hook_line": "Skills are not the problem", "description": "Why trust beats skill.",
           "hashtags": ["hiring", "#startups", "#hiring", "founders"],
           "scores": {k: 7 for k in editorial.RUBRIC}, "confidence": 0.8, "explanation": "Clear story."}
    cand = editorial.to_candidate(raw, {s["id"]: s for s in sentences})
    assert cand["start_seconds"] == sentences[5]["start"]  # lead-in sentence 4 cut
    assert cand["end_seconds"] == sentences[8]["end"]
    assert cand["hashtags"] == ["#hiring", "#startups", "#founders"]
    assert cand["final_score"] == 70
    assert cand["needs_review"] is False


@pytest.mark.parametrize("raw", [
    {"start_id": 99, "end_id": 100},
    {"start_id": 5, "end_id": 3},
    {"start_id": "x", "end_id": 4},
    {},
])
def test_invalid_id_candidates_are_skipped(raw):
    from app import editorial

    sentences = _sentences()
    assert editorial.to_candidate(raw, {s["id"]: s for s in sentences}) is None


def test_hook_outside_clip_is_ignored():
    from app import editorial

    sentences = _sentences()
    cand = editorial.to_candidate({"start_id": 2, "end_id": 5, "hook_sentence_id": 9},
                                  {s["id"]: s for s in sentences})
    assert cand["start_seconds"] == sentences[2]["start"]


def test_review_flags():
    from app import editorial

    sentences = {s["id"]: s for s in _sentences()}
    weak = editorial.to_candidate(
        {"start_id": 0, "end_id": 3, "scores": {"standalone": 3, "ending": 4, "hook": 8},
         "confidence": 0.3, "hook_line": "Nobody tells you that saving money starts with writing every expense down."},
        sentences)
    assert weak["needs_review"] is True
    reasons = " ".join(weak["review_reasons"])
    assert "context" in reasons and "ending" in reasons and "confidence" in reasons
    # A hook line copied from the transcript (or over 8 words) is not used as on-screen text
    assert weak["hook_line"] == ""


# --- Global selection ------------------------------------------------------------------------------

def test_selection_spreads_across_windows():
    from app import editorial

    cands = [{"start_seconds": i * 50, "end_seconds": i * 50 + 30, "final_score": 90 - i, "window": 0}
             for i in range(8)]
    cands += [{"start_seconds": 2000 + i * 50, "end_seconds": 2030 + i * 50, "final_score": 60, "window": 1}
              for i in range(4)]
    chosen = editorial.spread(cands, max_clips=6, n_windows=2)
    assert len(chosen) == 6
    assert sum(1 for c in chosen if c["window"] == 1) >= 2


# --- End to end with a fake model ----------------------------------------------------------------------

def fake_model(prompt: str) -> str:
    """Answers like a model: picks runs of 5 sentences from the ids it was shown."""
    ids = [int(m) for m in re.findall(r"^\[(\d+) \|", prompt, re.M)]
    clips = []
    for start in range(ids[0] + 2, ids[-1] - 6, 25):
        clips.append({"start_id": start, "end_id": start + 4, "hook_sentence_id": start,
                      "title": f"Clip {start}", "hook_line": "Small costs add up fast",
                      "description": "d", "hashtags": ["#money"],
                      "scores": {"hook": 6 + start % 4, "emotion": 6, "curiosity": 6, "standalone": 7,
                                 "payoff": 7, "shareability": 6, "visual": 4, "ending": 7},
                      "confidence": 0.7, "explanation": "A complete point."})
    return json.dumps({"clips": clips})


def test_sixty_minute_podcast_end_to_end(monkeypatch):
    from app import editorial, transcript_pipeline as tp

    prompts = []

    def complete(api_key, model_name, prompt):
        prompts.append(prompt)
        return fake_model(prompt)

    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    monkeypatch.setattr(tp, "_complete", complete)
    segments = long_transcript(60)
    candidates, model = tp.pick_clips(segments, 12, "some/model", 18, 45, content_type="podcast")
    clips = tp.build_clips(candidates, segments, 3600, 18, 45, max_count=12)

    assert model == "some/model"
    assert len(prompts) >= 5
    assert max(len(p) for p in prompts) < 60_000  # each window stays far below any context limit
    assert "podcast" in prompts[0].lower()
    assert 6 <= len(clips) <= 12
    starts = sorted(tp.parse_ts(c["start_time"]) for c in clips)
    assert starts[-1] - starts[0] > 40 * 60, "clips must spread across the hour, not cluster at the start"
    for c in clips:
        assert 18 <= c["duration_seconds"] <= 45
        assert c["rubric"] and 0 <= c["final_score"] <= 100
        assert c["virality_score"] == round(c["final_score"])
    # No two clips overlap
    spans = sorted((tp.parse_ts(c["start_time"]), tp.parse_ts(c["end_time"])) for c in clips)
    assert all(a[1] <= b[0] for a, b in zip(spans, spans[1:]))


def test_model_fallback_is_reported(monkeypatch):
    from app import transcript_pipeline as tp

    calls = []

    def complete(api_key, model_name, prompt):
        calls.append(model_name)
        if model_name == "primary/model":
            raise tp.PipelineError("rate limited")
        return fake_model(prompt)

    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    monkeypatch.setattr(tp, "_complete", complete)
    monkeypatch.setattr(tp, "FREE_MODEL_CHAIN", ["backup/model"])
    segments = long_transcript(5)
    candidates, model = tp.pick_clips(segments, 3, "primary/model", 18, 45, allow_fallback=True)
    assert model == "backup/model" and calls[0] == "primary/model"
    assert candidates and all(c["model"] == "backup/model" for c in candidates)


def test_no_fallback_when_disabled(monkeypatch):
    from app import transcript_pipeline as tp

    def complete(api_key, model_name, prompt):
        raise tp.PipelineError("rate limited")

    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    monkeypatch.setattr(tp, "_complete", complete)
    with pytest.raises(tp.PipelineError):
        tp.pick_clips(long_transcript(5), 3, "primary/model", 18, 45, allow_fallback=False)


def test_content_types_change_the_prompt():
    from app import editorial

    sentences = editorial.sentence_index(long_transcript(3))
    a = editorial.build_prompt(sentences, 5, 18, 45, "tutorial")
    b = editorial.build_prompt(sentences, 5, 18, 45, "podcast")
    assert a != b and "tutorial" in a.lower()
    assert "between 18 and 45 seconds" in a


# --- Gemini engine consistency ------------------------------------------------------------------

def test_gemini_clips_get_rubric_and_code_score():
    from app import candidates, editorial

    raw = json.dumps([{
        "clip_id": 1, "title": "t", "start_time": "00:00:01.000", "end_time": "00:00:30.000",
        "scores": {k: "6/10" for k in editorial.RUBRIC}, "confidence": 80,
        "hook_line": "A short on-screen line", "hashtags": ["a", "#b"],
    }])
    clip = candidates.parse_gemini_clips(raw)[0]
    assert clip["rubric"]["hook"] == 6 and clip["final_score"] == 60 and clip["virality_score"] == 60
    assert clip["confidence"] == 0.8 and clip["hashtags"] == ["#a", "#b"]
    assert clip["needs_review"]  # Gemini timestamps are not sentence-snapped


def test_user_model_choice_wins_over_env_default(monkeypatch):
    from app.main import resolve_model

    monkeypatch.setenv("GEMINI_MODEL", "env-model")
    assert resolve_model("gemini-pro-latest") == "gemini-pro-latest"
    assert resolve_model("") == "env-model"


@pytest.mark.parametrize("content_type", ["podcast", "tutorial", "gameplay"])
def test_length_range_reaches_every_engine_prompt(content_type):
    from app.main import build_clip_prompt

    prompt = build_clip_prompt(5, True, "title", 600.0, content_type=content_type, min_seconds=22, max_seconds=41)
    assert "between 22 and 41 seconds" in prompt
