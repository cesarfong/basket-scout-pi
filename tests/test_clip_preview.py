from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from PIL import Image

from app import pipeline
from app.config import resolve_ffmpeg_bin
from app.media import PREVIEW_FILENAME, build_clip_preview
from app.models import AnalyzeGameRequest, PlayEvent, PlayerKeyframe


def _play(i, **kwargs):
    return PlayEvent(play_id=f"P1_{i}", period="P1", yt_sec=i, yt_timestamp=f"0:0{i}",
                     category="REBOTE", title="Rebote", coach_tip="Sigue el balón",
                     player_numbers=["10"], **kwargs)


def _clip(path, colors, size=(160, 90)):
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 2, size)
    assert writer.isOpened()
    try:
        for rgb in colors:
            writer.write(np.full((size[1], size[0], 3), rgb[::-1], dtype=np.uint8))
    finally:
        writer.release()


def _sample(sheet, panel):
    w, h = sheet.size
    return sheet.getpixel((w // 4 + (panel % 2) * w // 2, h // 4 + (panel // 2) * h // 2))


def test_preview_only_samples_distinct_final_clips_across_summary(tmp_path):
    plays = []
    keyframe = PlayerKeyframe(t_sec=1.5, player_number="10", x_px=80, head_y=30, feet_y=80)
    for i in range(7):
        name = f"clip_{i}_anotado.mp4"
        _clip(tmp_path / name, [(0, 0, 0)] * 3 + [(30 * i, 50, 180)])
        plays.append(_play(i, clip_filename=name, keyframes=[keyframe]))
    plays.insert(1, plays[0])
    assert build_clip_preview(tmp_path, plays) == PREVIEW_FILENAME
    with Image.open(tmp_path / PREVIEW_FILENAME) as sheet:
        assert sheet.format == "JPEG"
        for panel, source_index in enumerate([0, 2, 4, 6]):
            assert _sample(sheet, panel) == pytest.approx((source_index * 30, 50, 180), abs=9)


def test_preview_falls_back_to_middle_and_leaves_unused_panels_empty(tmp_path):
    name = "clip_anotado.mp4"
    _clip(tmp_path / name, [(0, 0, 0)] * 2 + [(90, 160, 50), (255, 0, 0)])
    build_clip_preview(tmp_path, [_play(0, clip_filename=name)])
    with Image.open(tmp_path / PREVIEW_FILENAME) as sheet:
        assert _sample(sheet, 0) == pytest.approx((90, 160, 50), abs=9)
        assert [_sample(sheet, i) for i in (1, 2, 3)] == [(0, 0, 0)] * 3


def test_no_rendered_clips_or_unreadable_final_clip(tmp_path):
    assert build_clip_preview(tmp_path, []) is None
    assert build_clip_preview(tmp_path, [_play(0)]) is None
    assert not (tmp_path / PREVIEW_FILENAME).exists()
    bad = tmp_path / "bad_anotado.mp4"
    bad.write_bytes(b"not an MP4")
    with pytest.raises(RuntimeError, match=bad.name):
        build_clip_preview(tmp_path, [_play(0, clip_filename=bad.name)])
    assert not (tmp_path / PREVIEW_FILENAME).exists()


def test_pipeline_preview_contains_burned_in_graphics(tmp_path: Path, monkeypatch):
    source = tmp_path / "source.mp4"
    _clip(source, [(0, 0, 0)] * 4, size=(640, 360))
    request = AnalyzeGameRequest(source=str(source))
    settings = SimpleNamespace(data_dir=tmp_path, ffmpeg_bin=resolve_ffmpeg_bin())
    play = _play(0, clip_duration_sec=2, keyframes=[
        # 1280x720 reference coordinates; the 640x360 clip draws them at (320, 200-290).
        PlayerKeyframe(t_sec=0.5, player_number="10", x_px=640, head_y=400, feet_y=580),
    ])
    monkeypatch.setattr(pipeline, "prepare_period_videos", lambda *a: [{"label": "P1", "path": source}])
    monkeypatch.setattr(pipeline, "build_storyboards", lambda *a: {})
    monkeypatch.setattr(pipeline, "_audit_with_gemini", lambda *a: ([play], [], [], []))
    monkeypatch.setattr(pipeline, "summarize_players", lambda *a: [])
    summary = pipeline.run_full_pipeline("demo", request, settings, lambda *a: None)
    assert summary.master_video_filename and play.clip_filename
    assert summary.preview_filename == PREVIEW_FILENAME
    with Image.open(tmp_path / "jobs" / "demo" / "clips_annotated" / PREVIEW_FILENAME) as sheet:
        assert sheet.getpixel((24, 21))[2] > 170    # blue banner
        assert sheet.getpixel((352, 290))[0] > 170  # player's yellow ring
