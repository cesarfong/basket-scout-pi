"""Arrows must land on the player: zoom-tile keyframes -> source time and full-frame pixels."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from app import pipeline
from app.models import PlayEvent, PlayerKeyframe, PlayerProfile
from app.scoring_evidence import FramePeriod


def _marker(t: float) -> tuple[float, float]:
    """Full-resolution position of the synthetic player at period time t (seconds)."""
    return 700 + 30 * t, 760


def _find_red(bgr: np.ndarray) -> tuple[float, float] | None:
    mask = (bgr[:, :, 2] > 170) & (bgr[:, :, 1] < 90) & (bgr[:, :, 0] < 90)
    ys, xs = np.nonzero(mask)
    return (float(xs.mean()), float(ys.mean())) if len(xs) else None


@pytest.mark.parametrize("direction", ["RIGHT", "LEFT"])
def test_tile_answer_lands_on_the_player(tmp_path: Path, direction: str) -> None:
    """Read the marker from the real zoom grid, as a perfect locator would, and map it back."""
    import cv2

    width, height, fps, duration, offset = 1920, 1080, 10, 16, 100.0
    path = tmp_path / "game.mp4"
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (width, height))
    for f in range(duration * fps):
        frame = np.full((height, width, 3), 40, np.uint8)
        x, y = _marker(f / fps)
        if direction == "LEFT":
            x = width - x  # keep the player inside the attacked half
        cv2.circle(frame, (round(x), round(y)), 16, (0, 0, 255), -1)
        writer.write(frame)
    writer.release()

    video = FramePeriod.open(path, offset, None)
    grid = pipeline.build_zoom_grid(video, (offset + 2, offset + 14), direction, tmp_path / "g.jpg")
    assert (grid.width, grid.height, grid.crop_w) == (1920, 1080, 1248)
    sheet = cv2.imread(str(grid.path))

    raw = []
    for idx in (1, 6, 11):
        row, col = divmod(idx, pipeline.ZOOM_COLS)
        found = _find_red(sheet[row * pipeline.ZOOM_TILE_H:(row + 1) * pipeline.ZOOM_TILE_H,
                                col * pipeline.ZOOM_TILE_W:(col + 1) * pipeline.ZOOM_TILE_W])
        assert found is not None
        raw.append({"tile_idx": idx, "player_number": "#10", "x": found[0],
                    "head_y": found[1] - 30, "feet_y": found[1] + 30})

    keyframes = pipeline.tile_keyframes(raw, grid)
    assert [k[1] for k in keyframes] == ["10"] * 3
    for idx, (t, _, x, head, feet) in zip((1, 6, 11), keyframes):
        assert t == grid.times[idx]  # the exact source frame shown in that tile
        true_x, true_y = _marker(t - offset)
        if direction == "LEFT":
            true_x = width - true_x
        assert abs(x - true_x * 1280 / width) <= 4
        assert abs((head + feet) / 2 - true_y * 720 / height) <= 4


def test_unusable_keyframes_are_dropped_instead_of_failing() -> None:
    grid = pipeline.ZoomGrid(Path("g.jpg"), tuple(float(i) for i in range(12)), 1280, 720, 0, 832)
    ok = {"tile_idx": 3, "player_number": "7", "x": 240, "head_y": 60, "feet_y": 200}
    raw = [
        ok,
        {"t_sec": 2.0, "player_number": "7", "x_px": 640, "head_y": 280, "feet_y": 420},  # old schema
        {**ok, "tile_idx": 12}, {**ok, "tile_idx": 2.5}, {**ok, "tile_idx": True},
        {**ok, "x": 481}, {**ok, "x": float("nan")}, {**ok, "feet_y": 50},
        {**ok, "player_number": None}, {k: v for k, v in ok.items() if k != "feet_y"}, "garbage",
    ]
    # LEFT crop starts at x=0 and maps 832x720 into 480x416 tiles cleanly.
    assert pipeline.tile_keyframes(raw, grid) == [(3.0, "7", 416, 104, 346)]
    assert pipeline.tile_keyframes(raw, None) == []
    assert pipeline.tile_keyframes({"tile_idx": 1}, grid) == []


def test_reference_keyframes_scale_to_a_local_full_hd_clip(tmp_path: Path) -> None:
    import cv2

    from app.config import resolve_ffmpeg_bin

    ffmpeg_bin = resolve_ffmpeg_bin()
    video = tmp_path / "local-1080p.mp4"
    pipeline._ffmpeg([ffmpeg_bin, "-y", "-f", "lavfi", "-i", "color=s=1920x1080:r=4:d=2",
                      "-c:v", "libx264", str(video)])
    play = PlayEvent(
        play_id="P1_01", period="P1", yt_sec=100, yt_timestamp="01:40", category="DOBLE",
        player_numbers=["10"], title="t", coach_tip="c", clip_duration_sec=2,
        keyframes=[PlayerKeyframe(t_sec=0, player_number="10", x_px=950, head_y=240, feet_y=400)],
    )
    pipeline.render_annotated_clips(
        [{"label": "P1", "path": video}], [PlayerProfile(name="D", number="10", arrow_color="#FF0000")],
        [play], tmp_path, ffmpeg_bin, lambda *args: None, youtube_source=False,
    )
    cap = cv2.VideoCapture(str(tmp_path / "clips_annotated" / play.clip_filename))
    try:
        ok, frame = cap.read()
    finally:
        cap.release()
    assert ok and frame.shape[:2] == (1080, 1920)
    # Reference (950, 400) -> (1425, 600) in 1080p; the ring's right edge is 32 px further.
    assert frame[600, 1457].max() > 160
    assert frame[400, 982].max() < 120  # nothing at the unscaled position


def test_tile_keyframes_maps_vertical_and_horizontal_rim_roi_crop(tmp_path: Path) -> None:
    import cv2

    width, height, fps, offset = 1920, 1080, 10, 100.0
    path = tmp_path / "roi.mp4"
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (width, height))
    true_x, true_y = 1080, 380  # near center-right rim & under-basket players
    for _ in range(130):
        frame = np.full((height, width, 3), 40, np.uint8)
        cv2.circle(frame, (true_x, true_y), 14, (0, 0, 255), -1)
        writer.write(frame)
    writer.release()

    video = FramePeriod.open(path, offset, None)
    grid = pipeline.build_zoom_grid(video, (offset, offset + 12), "RIGHT", tmp_path / "roi.jpg", (573, 185))
    assert (grid.x0, grid.y0, grid.crop_w, grid.crop_h) == (382, 52, 998, 670)
    sheet = cv2.imread(str(grid.path))
    found = _find_red(sheet[0:pipeline.ZOOM_TILE_H, 0:pipeline.ZOOM_TILE_W])
    assert found is not None
    keyframes = pipeline.tile_keyframes(
        [{"tile_idx": 0, "player_number": "31", "x": found[0], "head_y": found[1] - 20, "feet_y": found[1] + 20}],
        grid,
    )
    assert len(keyframes) == 1
    _, number, x, head, feet = keyframes[0]
    assert number == "31"
    assert abs(x - true_x * 1280 / width) <= 4
    assert abs((head + feet) / 2 - true_y * 720 / height) <= 4
