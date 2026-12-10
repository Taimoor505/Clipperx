"""Logo/watermark positions, including the centred spots for campaigns that ban the corners."""

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import ffmpeg, needs_ffmpeg

W, H = 1080, 1920
LOGO = 108  # logo_size 0.1 of a 1080 px wide canvas
GAP = round(H * 0.17)  # centred spots sit 17% in from the top or bottom


@pytest.fixture()
def client():
    from app.main import app

    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="session")
def black_clip(media_dir: Path) -> Path:
    out = media_dir / "black_640x360.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=c=black:s=640x360:r=30:d=2",
           "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
           "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac",
           "-shortest", str(out))
    return out


@pytest.fixture(scope="session")
def red_logo(media_dir: Path) -> Path:
    out = media_dir / "red_logo.png"
    ffmpeg("-f", "lavfi", "-i", "color=c=red:s=200x200", "-frames:v", "1", str(out))
    return out


def _render_with_logo(client, video: Path, logo: Path, position: str):
    with open(video, "rb") as fh:
        up = client.post("/api/uploads", files={"video": (video.name, fh, "video/mp4")})
    assert up.status_code == 200, up.text
    with open(logo, "rb") as fh:
        return client.post(
            "/api/render",
            data={"video_id": up.json()["video_id"], "start_time": "00:00:00.000",
                  "end_time": "00:00:01.500", "burn_captions": "false", "dynamic_zoom": "false",
                  "framing": "fit", "logo_position": position, "logo_size": "0.1",
                  "logo_opacity": "1"},
            files={"logo": ("logo.png", fh, "image/png")},
        )


def _is_red(video: Path, x: int, y: int) -> bool:
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", "0.5", "-i", str(video), "-frames:v", "1",
         "-vf", f"crop=2:2:{x - x % 2}:{y - y % 2}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=True,
    ).stdout
    r, g, b = raw[:3]
    return r > 180 and g < 80 and b < 80


# (position, a point inside the logo, a point the logo must not cover)
CASES = [
    ("top-center", (W // 2, GAP + LOGO // 2), (W // 2, H // 2)),
    ("center", (W // 2, H // 2), (W // 2, GAP + LOGO // 2)),
    ("bottom-center", (W // 2, H - GAP - LOGO // 2), (W // 2, H // 2)),
    ("top-right", (W - round(W * 0.04) - LOGO // 2, round(W * 0.04) + LOGO // 2), (W // 2, H // 2)),
]


@needs_ffmpeg
@pytest.mark.parametrize("position,inside,outside", CASES)
def test_logo_lands_where_asked(client, black_clip, red_logo, media_dir, position, inside, outside):
    r = _render_with_logo(client, black_clip, red_logo, position)
    assert r.status_code == 200, r.text[:2000]
    out = media_dir / f"logo_{position}.mp4"
    out.write_bytes(r.content)
    assert _is_red(out, *inside), f"{position}: no logo at {inside}"
    assert not _is_red(out, *outside), f"{position}: logo found at {outside}"


@needs_ffmpeg
def test_unknown_logo_position_is_rejected(client, black_clip, red_logo):
    r = _render_with_logo(client, black_clip, red_logo, "somewhere")
    assert r.status_code == 400
