"""Phase 3: finishing quality of a render (audio level, sync, framing motion, captions, QA)."""

import json
import re
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import ffmpeg, needs_ffmpeg


@pytest.fixture()
def client():
    from app.main import app

    with TestClient(app) as c:
        yield c


def _render(client, video_path: Path, name: str, **form):
    with open(video_path, "rb") as fh:
        up = client.post("/api/uploads", files={"video": (video_path.name, fh, "video/mp4")})
    assert up.status_code == 200, up.text
    data = {"video_id": up.json()["video_id"], "start_time": "00:00:00.000", "end_time": "00:00:03.000",
            "burn_captions": "false", "dynamic_zoom": "false", "framing": "fit", **form}
    r = client.post("/api/render", data=data)
    assert r.status_code == 200, r.text[:2000]
    out = video_path.parent / f"p3_{name}.mp4"
    out.write_bytes(r.content)
    return out, r


def _loudness(path: Path) -> tuple:
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af", "ebur128=peak=true", "-f", "null", "-"],
        capture_output=True, text=True,
    )
    summary = proc.stderr[proc.stderr.rfind("Summary:"):]
    lufs = float(re.search(r"I:\s+(-?[\d.]+) LUFS", summary).group(1))
    peak = float(re.search(r"Peak:\s+(-?[\d.]+) dBFS", summary).group(1))
    return lufs, peak


def _stream(path: Path, kind: str) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    return next(s for s in json.loads(out)["streams"] if s["codec_type"] == kind)


# --- Audio --------------------------------------------------------------------------------

@needs_ffmpeg
def test_render_audio_is_normalised_to_minus_14_lufs(client, landscape_clip):
    # The fixture's tone sits around -21 LUFS; platforms play shorts at about -14
    out, _ = _render(client, landscape_clip, "loud")
    lufs, peak = _loudness(out)
    assert abs(lufs - -14) <= 1.5, lufs
    assert peak <= -1.0, peak


@needs_ffmpeg
def test_render_audio_fades_in_instead_of_clicking(client, landscape_clip, media_dir):
    out, _ = _render(client, landscape_clip, "fade")
    first = media_dir / "first.wav"
    middle = media_dir / "middle.wav"
    ffmpeg("-i", str(out), "-t", "0.01", str(first))
    ffmpeg("-ss", "1.5", "-i", str(out), "-t", "0.01", str(middle))

    def peak_of(path):
        proc = subprocess.run(["ffmpeg", "-i", str(path), "-af", "astats", "-f", "null", "-"],
                              capture_output=True, text=True)
        return float(re.search(r"Peak level dB:\s+(-?[\d.]+|-inf)", proc.stderr).group(1).replace("-inf", "-200"))

    assert peak_of(first) < peak_of(middle) - 6


# --- Sync ---------------------------------------------------------------------------------

@pytest.fixture(scope="session")
def vfr_clip(media_dir: Path) -> Path:
    """Variable frame rate: frames 30-59 are dropped, leaving a one second hole in the timestamps."""
    out = media_dir / "vfr.mp4"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=4",
           "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=4",
           "-vf", "select='not(between(n\\,30\\,59))'", "-fps_mode", "vfr",
           "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(out))
    return out


@needs_ffmpeg
def test_vfr_source_renders_at_constant_frame_rate_in_sync(client, vfr_clip):
    out, _ = _render(client, vfr_clip, "vfr")
    video, audio = _stream(out, "video"), _stream(out, "audio")
    assert video["r_frame_rate"] == video["avg_frame_rate"], (video["r_frame_rate"], video["avg_frame_rate"])
    frames, duration = int(video["nb_frames"]), float(video["duration"])
    num, den = (int(x) for x in video["r_frame_rate"].split("/"))
    assert abs(frames - duration * num / den) <= 2
    assert abs(float(video["duration"]) - float(audio["duration"])) < 0.1


# --- Framing motion -----------------------------------------------------------------------

def _eval_ffmpeg_expr(expr: str, t: float) -> float:
    py = expr.replace("\\,", ",")
    py = re.sub(r"\bif\(", "iff(", py)
    env = {
        "iff": lambda c, a, b: a if c else b, "lt": lambda a, b: a < b, "gte": lambda a, b: a >= b,
        "clip": lambda x, lo, hi: max(lo, min(hi, x)), "min": min, "max": max, "t": t,
    }
    return float(eval(py, {"__builtins__": {}}, env))  # noqa: S307 - test-only, our own expression


def _crop_x(filter_str: str) -> str:
    m = re.match(r"crop=\d+:\d+:(.*):0,scale=", filter_str)
    assert m, filter_str
    return m.group(1)


def test_reframe_pans_smoothly_within_a_shot():
    from app import reframe

    framing = {"crop_w": 200, "segments": [(0.0, 3.0, 100), (3.0, 8.0, 400)], "cuts": [0.0]}
    expr = _crop_x(reframe.crop_filter(framing, 360, 1080, 1920))
    xs = [_eval_ffmpeg_expr(expr, t / 10) for t in range(0, 80)]
    assert xs[0] == 100 and xs[-1] == 400
    steps = [abs(b - a) for a, b in zip(xs, xs[1:])]
    assert max(steps) < 120, steps  # no 300 px jump in one tenth of a second
    assert all(b >= a for a, b in zip(xs, xs[1:]))  # moves one way only, no overshoot


def test_reframe_cuts_hard_on_a_camera_cut():
    from app import reframe

    framing = {"crop_w": 200, "segments": [(0.0, 3.0, 100), (3.0, 8.0, 400)], "cuts": [0.0, 3.0]}
    expr = _crop_x(reframe.crop_filter(framing, 360, 1080, 1920))
    assert _eval_ffmpeg_expr(expr, 2.99) == 100
    assert _eval_ffmpeg_expr(expr, 3.01) == 400


# --- Captions -----------------------------------------------------------------------------

def test_caption_lines_are_two_to_four_words_and_balanced():
    from app import edits

    words, t = [], 0.0
    for token in "This is the one habit that changed everything.".split():
        words.append({"word": token, "start_time": t, "end_time": t + 0.3})
        t += 0.35
    lines = edits.group_lines(words, edits.DEFAULT_WORDS_PER_LINE)
    sizes = [len(line["words"]) for line in lines]
    assert sum(sizes) == 8
    assert max(sizes) <= 4 and min(sizes) >= 2, sizes


def test_five_words_split_three_two_not_four_one():
    from app import edits

    words = [{"word": w, "start_time": i * 0.3, "end_time": i * 0.3 + 0.25}
             for i, w in enumerate("we never saw it coming".split())]
    assert [len(x["words"]) for x in edits.group_lines(words, 4)] == [3, 2]


# --- Render QA ----------------------------------------------------------------------------

@needs_ffmpeg
def test_render_reports_qa_header(client, landscape_clip):
    _, r = _render(client, landscape_clip, "qa")
    qa = json.loads(r.headers["X-ClipperX-QA"])
    assert qa["ok"] is True, qa
    assert qa["width"] == 1080 and qa["height"] == 1920
    assert abs(qa["duration"] - 3.0) < 0.15
    assert qa["has_audio"] is True
    assert abs(qa["loudness_lufs"] - -14) <= 1.5
    assert qa["problems"] == []


@needs_ffmpeg
def test_qa_flags_black_silent_and_short_output(media_dir):
    from app.render_qa import check

    bad = media_dir / "black.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=c=black:s=1080x1920:r=30:d=2",
           "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(bad))
    qa = check(bad, expected_size=(1080, 1920), expected_duration=3.0, expect_audio=True)
    assert qa["ok"] is False
    text = " ".join(qa["problems"]).lower()
    assert "black" in text and "audio" in text and "short" in text


@needs_ffmpeg
def test_full_edit_render_stays_in_sync(client, vfr_clip):
    """Captions, a keyword zoom and a cut pause together, on a variable frame rate source."""
    words = [
        {"word": "Revenue", "start_time": 0.1, "end_time": 0.5},
        {"word": "doubled", "start_time": 0.55, "end_time": 0.9},
        {"word": "in", "start_time": 0.95, "end_time": 1.05},
        {"word": "March.", "start_time": 1.1, "end_time": 1.4},
        # 1.4 s pause here gets cut
        {"word": "Nobody", "start_time": 2.8, "end_time": 3.1},
        {"word": "expected", "start_time": 3.15, "end_time": 3.5},
        {"word": "it.", "start_time": 3.55, "end_time": 3.8},
    ]
    lines = [{"start_offset": 0.1, "end_offset": 3.8, "text": " ".join(w["word"] for w in words), "words": words}]
    out, r = _render(client, vfr_clip, "full", end_time="00:00:04.000", burn_captions="true",
                     dynamic_zoom="true", highlight_terms="Revenue", cut_silences="true",
                     transcript_json=json.dumps(lines))
    qa = json.loads(r.headers["X-ClipperX-QA"])
    assert qa["problems"] == [], qa
    video, audio = _stream(out, "video"), _stream(out, "audio")
    assert float(video["duration"]) < 3.5  # the pause was cut
    assert abs(float(video["duration"]) - float(audio["duration"])) < 0.1
