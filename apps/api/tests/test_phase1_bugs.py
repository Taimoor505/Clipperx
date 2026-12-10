"""Regression tests for the bugs confirmed in the Phase 1 audit. Each was written to fail first."""

import re
from pathlib import Path

import pytest

from conftest import make_words, needs_ffmpeg, segments_from_words


# --- 1. Karaoke drift ---------------------------------------------------------------------

def _karaoke_word_starts(dialogue_text: str) -> list:
    """Cumulative \\k time (cs) at which each visible word starts highlighting."""
    starts, total, syllable_start = [], 0, 0
    for part in re.split(r"(\{[^}]*\})", dialogue_text):
        if part.startswith("{"):
            for k in re.findall(r"\\k(\d+)", part):
                syllable_start = total
                total += int(k)
        elif part.strip():
            starts.append(syllable_start)
    return starts


def test_karaoke_highlight_matches_spoken_offset_with_gaps(tmp_path: Path):
    from app.main import generate_ass_subtitles

    # 6 words, 0.3 s each, 0.25 s gaps: the old code ended the last word 1.25 s early
    words, t = [], 0.0
    for token in ["one", "two", "three", "four", "five", "six"]:
        words.append({"word": token, "start_time": round(t, 3), "end_time": round(t + 0.3, 3)})
        t += 0.55
    line = {"start_offset": 0.0, "end_offset": words[-1]["end_time"], "text": "x", "words": words}
    ass = tmp_path / "k.ass"
    generate_ass_subtitles([line], ass)
    dialogue = next(l for l in ass.read_text(encoding="utf-8").splitlines() if l.startswith("Dialogue: 0"))
    starts = _karaoke_word_starts(dialogue.split(",", 9)[9])
    assert len(starts) == 6
    for w, cs in zip(words, starts):
        assert abs(cs - round(w["start_time"] * 100)) <= 1, (w, cs)


def test_karaoke_handles_leading_gap(tmp_path: Path):
    from app.main import generate_ass_subtitles

    words = [{"word": "late", "start_time": 0.6, "end_time": 0.9},
             {"word": "start", "start_time": 1.2, "end_time": 1.5}]
    line = {"start_offset": 0.0, "end_offset": 1.5, "text": "late start", "words": words}
    ass = tmp_path / "k.ass"
    generate_ass_subtitles([line], ass)
    dialogue = next(l for l in ass.read_text(encoding="utf-8").splitlines() if l.startswith("Dialogue: 0"))
    starts = _karaoke_word_starts(dialogue.split(",", 9)[9])
    assert starts == [60, 120]


# --- 2. Mid-sentence starts after overlap trimming ----------------------------------------

SENTENCES = [
    "The first thing nobody tells you about money is simple.",
    "Most people spend it before they ever see it clearly.",
    "I learned that the hard way in my twenties.",
    "We had a business that made a lot and kept nothing.",
    "Every month the bank account went to zero again.",
    "So I started writing every single expense down.",
    "Within a year we had six months of savings.",
    "That habit changed everything about how we run things.",
    "Now we never make a decision without the numbers.",
    "And honestly it made the work much less stressful.",
]


def _sentence_bounds(words):
    starts, ends = {words[0]["start"]}, set()
    for i, w in enumerate(words):
        nxt = words[i + 1] if i + 1 < len(words) else None
        if w["word"][-1] in ".?!" or nxt is None or nxt["start"] - w["end"] > 0.7:
            ends.add(w["end"])
            if nxt:
                starts.add(nxt["start"])
    return starts, ends


def test_overlapping_clips_never_start_mid_sentence():
    from app import transcript_pipeline as tp

    words = make_words(SENTENCES)
    segments = segments_from_words(words)
    starts, ends = _sentence_bounds(words)
    candidates = [
        {"start_seconds": 0.0, "end_seconds": 20.0, "title": "A", "virality_score": 95},
        # Overlaps A; trimming moved its start to A's end, which is mid-sentence
        {"start_seconds": 12.0, "end_seconds": 40.0, "title": "B", "virality_score": 80},
    ]
    clips = tp.build_clips(candidates, segments, duration=60, min_seconds=5, max_seconds=60)
    assert len(clips) == 2
    for clip in clips:
        first = clip["transcript_lines"][0]["words"][0]
        last = clip["transcript_lines"][-1]["words"][-1]
        clip_start = tp.parse_ts(clip["start_time"])
        assert round(first["start_time"] + clip_start, 2) in {round(s, 2) for s in starts}, clip["title"]
        assert round(last["end_time"] + clip_start, 2) in {round(e, 2) for e in ends}, clip["title"]
    a, b = sorted(clips, key=lambda c: c["start_time"])
    assert tp.parse_ts(a["end_time"]) <= tp.parse_ts(b["start_time"])


def test_clip_that_cannot_be_snapped_is_dropped():
    from app import transcript_pipeline as tp

    # One run-on "sentence" with no punctuation or pauses, longer than the max length
    words = make_words([" ".join(["word"] * 200)])
    segments = segments_from_words(words)
    candidates = [{"start_seconds": 5.0, "end_seconds": 30.0, "title": "X", "virality_score": 50}]
    assert tp.build_clips(candidates, segments, duration=100, min_seconds=10, max_seconds=40) == []


# --- 3. LLM parsing -----------------------------------------------------------------------

@pytest.mark.parametrize("score", ["92.5", "92/100", None, "high", 7.9, "", [], {"x": 1}])
def test_string_scores_do_not_kill_analysis(score):
    from app import transcript_pipeline as tp

    words = make_words(SENTENCES)
    candidates = [
        {"start_seconds": 0.0, "end_seconds": 20.0, "title": "Bad score", "virality_score": score},
        {"start_seconds": 25.0, "end_seconds": 45.0, "title": "Good", "virality_score": 70},
    ]
    clips = tp.build_clips(candidates, segments_from_words(words), 60, 5, 60)
    assert {c["title"] for c in clips} == {"Bad score", "Good"}


def test_malformed_candidates_are_skipped_not_fatal():
    from app import transcript_pipeline as tp

    words = make_words(SENTENCES)
    candidates = [
        "not a dict",
        {"start_seconds": "abc", "end_seconds": 20},
        {"start_seconds": 30, "end_seconds": 10, "title": "backwards"},
        {"title": "missing times"},
        None,
        {"start_seconds": 0.0, "end_seconds": 20.0, "title": "Fine"},
    ]
    clips = tp.build_clips(candidates, segments_from_words(words), 60, 5, 60)
    assert [c["title"] for c in clips] == ["Fine"]


@pytest.mark.parametrize("payload", [
    "",
    "not json at all",
    '{"clips": "nope"}',
    '```json\n{"clips": [{"start_seconds": 1, "end_seconds": 9}]}\n```',
    '[{"start_seconds": 1, "end_seconds": 9}]',
    '{"clips": [{"start_seconds": 1, "end_seconds": 9}, 42, null]}',
    '{"clips": [{"start_seconds": 1, "end_seconds": 9}',  # truncated
])
def test_parse_model_json_never_raises_unexpected(payload):
    from app import candidates

    try:
        items = candidates.parse_model_clips(payload)
    except candidates.MalformedResponse:
        return
    assert isinstance(items, list)
    assert all(isinstance(i, dict) for i in items)


def test_gemini_clips_with_bad_items_keep_the_good_ones():
    from app import candidates

    raw = (
        '[{"clip_id": 1, "title": "ok", "start_time": "00:00:01.000", "end_time": "00:00:30.000",'
        ' "duration_seconds": 29, "virality_score": "92/100", "hook_transcript": "", "reasoning": ""},'
        ' {"clip_id": "x", "title": 5},'
        ' {"title": "no times", "virality_score": 80}]'
    )
    clips = candidates.parse_gemini_clips(raw)
    assert [c["title"] for c in clips] == ["ok"]
    assert clips[0]["virality_score"] == 92


# --- 4. Rotation --------------------------------------------------------------------------

@needs_ffmpeg
def test_probe_reads_rotation_and_reports_displayed_size(rotated_phone_clip: Path):
    from app.main import probe_video_stream

    w, h, _ = probe_video_stream(rotated_phone_clip)
    assert (w, h) == (360, 640)


@needs_ffmpeg
def test_probe_native_portrait(portrait_clip: Path):
    from app.main import probe_video_stream

    w, h, _ = probe_video_stream(portrait_clip)
    assert (w, h) == (360, 640)
