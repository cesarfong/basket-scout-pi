"""Arrows must land on the player: zoom-tile keyframes -> clip time and full-frame pixels."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from app import pipeline
from app.config import Settings
from app.models import AnalyzeGameRequest, PlayEvent, PlayerKeyframe, PlayerProfile

TRACKED = {"10", "7"}


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        gemini_api_key="test-key",
        gemini_scan_model="scan-model",
        gemini_audit_model="audit-model",
        host="127.0.0.1",
        port=8080,
        public_base_url="http://localhost:8080",
        data_dir=tmp_path,
        ffmpeg_bin="ffmpeg",
    )


def _players() -> list[PlayerProfile]:
    return [
        PlayerProfile(name="Jugador Diez", number="10", arrow_color="#FF0000"),
        PlayerProfile(name="Jugador Siete", number="7", arrow_color="#38BDF8"),
    ]


def _marker(t: float) -> tuple[float, float]:
    """Full-resolution position of the synthetic player at video time t."""
    return 700 + 30 * t, 760


def _find_red(bgr: np.ndarray) -> tuple[float, float] | None:
    mask = (bgr[:, :, 2] > 170) & (bgr[:, :, 1] < 90) & (bgr[:, :, 0] < 90)
    ys, xs = np.nonzero(mask)
    return (float(xs.mean()), float(ys.mean())) if len(xs) else None


def test_tile_answer_lands_on_the_player_in_the_rendered_frame(tmp_path: Path) -> None:
    """Reproduce what the audit model sees and check the arrow maps back onto the player."""
    import cv2

    width, height, fps, duration = 1920, 1080, 10, 16
    video = tmp_path / "game.mp4"
    writer = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"mp4v"), fps, (width, height))
    for f in range(duration * fps):
        frame = np.full((height, width, 3), 40, np.uint8)
        x, y = _marker(f / fps)
        cv2.circle(frame, (round(x), round(y)), 16, (0, 0, 255), -1)
        writer.write(frame)
    writer.release()

    yt_offset, yt_sec = 100.0, 114
    grid_path = pipeline.build_zoom_grid(video, yt_offset, yt_sec, "RIGHT", tmp_path / "grid.jpg")
    grid = cv2.imread(str(grid_path))
    geom = pipeline.zoom_geometry(width, height, yt_sec, yt_offset, "RIGHT")
    assert (geom.rel_start, geom.span) == (2.0, 12.0)

    raw = []
    for idx in (1, 6, 11):
        row, col = divmod(idx, pipeline.ZOOM_COLS)
        tile = grid[row * 270:(row + 1) * 270, col * 480:(col + 1) * 480]
        found = _find_red(tile)
        assert found is not None
        # A perfect audit answer, in the coordinates the prompt asks for.
        raw.append({"tile_idx": idx, "player_number": "10", "x": found[0],
                    "head_y": found[1] - 20, "feet_y": found[1] + 20})

    keyframes = pipeline.tile_keyframes_to_clip(raw, geom, TRACKED)
    assert len(keyframes) == 3
    for kf in keyframes:
        true_x, true_y = _marker(geom.rel_start + kf.t_sec)  # t_sec is relative to clip start
        assert abs(kf.x_px - true_x * 1280 / width) <= 4
        assert abs((kf.head_y + kf.feet_y) / 2 - true_y * 720 / height) <= 4
    assert [kf.t_sec for kf in keyframes] == pytest.approx([12 / 11, 6 * 12 / 11, 12.0])


def test_unusable_keyframes_are_dropped_instead_of_defaulted() -> None:
    geom = pipeline.zoom_geometry(1280, 720, 50, 0.0, "LEFT")
    ok = {"tile_idx": 3, "player_number": "#7", "x": 240, "head_y": 60, "feet_y": 200}
    raw = [
        ok,
        {"t_sec": 2.0, "player_number": "10", "x_px": 640, "head_y": 280, "feet_y": 420},  # old schema
        {**ok, "tile_idx": 12},
        {**ok, "tile_idx": 2.5},
        {**ok, "tile_idx": True},
        {**ok, "x": 481},
        {**ok, "feet_y": 50},  # feet above head
        {**ok, "player_number": "4"},  # not tracked
        {**ok, "player_number": None},
        "garbage",
    ]
    keyframes = pipeline.tile_keyframes_to_clip(raw, geom, TRACKED)
    assert len(keyframes) == 1
    kf = keyframes[0]
    # LEFT crop starts at x=0 with 832 px of a 1280 px frame squeezed into 480 px.
    assert (kf.player_number, kf.x_px, kf.head_y, kf.feet_y) == ("7", 416, 160, 533)
    assert kf.t_sec == pytest.approx(3 * 12 / 11)
    assert pipeline.tile_keyframes_to_clip(None, geom, TRACKED) == []


def test_audit_converts_keyframes_and_keeps_every_reviewed_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_vision(settings, stage, prompt, images):
        if stage == "scan":
            return {"attack_direction": "RIGHT",
                    "scoreboard_increments_yt_sec": [130, 150],
                    "notable_hustle_yt_sec": [170, 130]}
        if "YT 02:10" in prompt:  # a teammate's basket: reviewed, not clipped
            return {"include_clip": False, "basket_points": 2, "scorer_number": "4",
                    "player_numbers": ["4"]}
        if "YT 02:30" in prompt:
            assert "tile_idx" in prompt and "INSIDE that tile" in prompt
            return {"include_clip": True, "category": "TRIPLE", "basket_points": 3,
                    "scorer_number": "10", "assist_number": "7", "player_numbers": ["10", "7"],
                    "keyframes": [{"tile_idx": 0, "player_number": "10", "x": 0,
                                   "head_y": 0, "feet_y": 270}]}
        return {"include_clip": False, "basket_points": 0}

    monkeypatch.setattr(pipeline, "_vision_generate_json", fake_vision)
    monkeypatch.setattr(pipeline, "build_zoom_grid", lambda *args: None)
    plays, stats, _, candidates = pipeline._audit_with_gemini(
        _settings(tmp_path), AnalyzeGameRequest(source="game.mp4", players=_players()),
        [{"label": "P1", "path": tmp_path / "missing.mp4", "yt_offset": 100.0}],
        {"P1": [tmp_path / "sheet.jpg"]}, tmp_path, lambda *args: None,
    )

    assert [(c.yt_sec, c.origin, c.basket_points, c.scorer_number, c.included, c.play_id)
            for c in candidates] == [
        (130, "MARCADOR", 2, "4", False, None),
        (150, "MARCADOR", 3, "10", True, "P1_02"),
        (170, "JUGADA", 0, None, False, None),
    ]
    [play] = plays
    # Unreadable video -> 1280x720 defaults; RIGHT crop starts at 1280 - 832 = 448.
    [kf] = play.keyframes
    assert (kf.t_sec, kf.x_px, kf.head_y, kf.feet_y) == (0.0, 448, 0, 720)
    assert next(s for s in stats if s.number == "10").points == 3


def test_reference_keyframes_scale_to_local_full_hd_and_preview_shows_arrow(tmp_path: Path) -> None:
    import cv2
    from PIL import Image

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
        [{"label": "P1", "path": video}], _players(), [play], tmp_path, ffmpeg_bin,
        lambda *args: None, youtube_source=False,
    )
    ann_dir = tmp_path / "clips_annotated"
    cap = cv2.VideoCapture(str(ann_dir / play.clip_filename))
    try:
        ok, frame = cap.read()
    finally:
        cap.release()
    assert ok and frame.shape[:2] == (1080, 1920)
    # Reference (950, 400) -> (1425, 600) in 1080p; the ring's right edge is 32 px further.
    assert frame[600, 1457].max() > 160
    assert frame[400, 982].max() < 120  # nothing drawn at the unscaled position

    assert pipeline.build_alignment_preview([play], ann_dir) == pipeline.PREVIEW_FILENAME
    with Image.open(ann_dir / pipeline.PREVIEW_FILENAME) as sheet:
        assert sheet.size == (960, 540)  # one clip -> one panel
        panel = np.asarray(sheet.convert("RGB"))
    red = (panel[:, :, 0] > 170) & (panel[:, :, 1] < 90) & (panel[:, :, 2] < 90)
    ys, xs = np.nonzero(red)
    assert len(xs) and abs(xs.mean() - 1425 / 2) < 25  # arrow + ring in the first panel


def test_preview_is_skipped_without_keyframes(tmp_path: Path) -> None:
    play = PlayEvent(play_id="P1_01", period="P1", yt_sec=1, yt_timestamp="00:01",
                     category="DOBLE", player_numbers=[], title="t", coach_tip="c",
                     clip_filename="P1_01_anotado.mp4")
    assert pipeline.build_alignment_preview([play], tmp_path) is None
    assert not (tmp_path / pipeline.PREVIEW_FILENAME).exists()
