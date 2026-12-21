"""A synthetic moving card keeps this regression independent of licensed footage."""

import subprocess
from pathlib import Path

import pytest
from PIL import Image, ImageChops, ImageDraw, ImageFont

from outtake import Outtake


def test_long_replacement_stays_inside_tracked_ink():
    np = pytest.importorskip("numpy")
    pytest.importorskip("cv2")
    from outtake.models import SurfaceSample
    from outtake.surface import paint

    sample = SurfaceSample(time=0, x=0.5, y=0.5, width=0.20, height=0.12, angle=0)
    frame = np.full((200, 400, 3), 245, dtype=np.uint8)
    result = paint(frame, sample, "NEURALESE")
    y, x = np.where(result[:, :, 0] < 100)
    assert x.size > 30
    assert 160 <= x.min() < x.max() <= 240
    assert 88 <= y.min() < y.max() <= 112


def test_moving_word_survives_export_reopen_and_trim(tmp_path):
    pytest.importorskip("rapidocr_onnxruntime")
    source = tmp_path / "source"
    source.mkdir()
    font = ImageFont.load_default(size=32)
    for i in range(16):
        image = Image.new("RGB", (400, 240), "#26475d")
        draw = ImageDraw.Draw(image)
        x = 30 + i * 6
        draw.rectangle((x, 75, x + 170, 145), fill="ivory")
        draw.text((x + 85, 110), "Door", font=font, anchor="mm", fill="black")
        image.save(source / f"{i:02}.png")
    video = source / "card.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-framerate",
            "8",
            "-i",
            str(source / "%02d.png"),
            "-c:v",
            "ffv1",
            str(video),
        ],
        check=True,
    )
    settings = dict(
        source_roots=[str(source)],
        state_root=str(tmp_path / "state"),
        output_root=str(tmp_path / "gifs"),
    )
    tool = Outtake(settings)
    base = tool.plan(
        str(video),
        0,
        2,
        format="gif",
        fps=8,
        cues=[dict(id="cue_intro", start=0, end=0.5, text="Secret word!", y=0.85)],
    )
    first = tool.replace_surface_text(base, "neuralese", "Door")
    track = first.surface_text.samples
    assert len(track) == 16
    assert abs((track[-1].x - track[0].x) * 400 - 90) < 5
    assert max(s.y for s in track) - min(s.y for s in track) < 0.02
    receipt = tool.render(first)
    reopened = Outtake(settings)
    second = reopened.replace_surface_text(reopened.get_plan(receipt["plan"]["id"]), "rutabaga")
    assert second.surface_text.samples == track
    assert second.cues == first.cues
    assert first.surface_text.text == "neuralese"
    trimmed = reopened.revise(second, {"start": 0.5, "end": 1.5})
    with (
        Image.open(Path(receipt["artifact"])) as before,
        Image.open(reopened.render(trimmed)["artifact"]) as after,
    ):
        assert (before.n_frames, after.n_frames) == (16, 8)
        for i in range(8):
            before.seek(i + 4)
            after.seek(i)
            diff = ImageChops.difference(before.convert("RGB"), after.convert("RGB"))
            left, top, right, bottom = diff.getbbox()
            assert 25 + 6 * i <= left < right <= 235 + 6 * i
            assert 75 <= top < bottom <= 146
