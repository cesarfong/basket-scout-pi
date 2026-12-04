"""Distance covered comes from the real span of the periods played, never from a constant."""

from __future__ import annotations

from pathlib import Path

import numpy as np

from app import pipeline
from app.models import AnalyzeGameRequest, PeriodRange, PlayerProfile


def _video(path: Path, seconds: int, fps: int = 5) -> Path:
    import cv2

    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (64, 36))
    for _ in range(seconds * fps):
        writer.write(np.zeros((36, 64, 3), np.uint8))
    writer.release()
    return path


def _request(periods: list[PeriodRange]) -> AnalyzeGameRequest:
    return AnalyzeGameRequest(source="game.mp4", periods=periods,
                              players=[PlayerProfile(name="A", number="31")])


def test_minutes_are_the_real_span_of_each_period(tmp_path: Path) -> None:
    p2 = _video(tmp_path / "p2.mp4", 48)   # requested 6 s longer than the video holds
    p4 = _video(tmp_path / "p4.mp4", 60)   # video holds 12 s more than requested
    request = _request([PeriodRange(label="P2", start_sec=600, end_sec=654),
                        PeriodRange(label="P4", start_sec=1800, end_sec=1848)])
    videos = [{"label": "P2", "path": p2, "yt_offset": 600.0},
              {"label": "P4", "path": p4, "yt_offset": 1800.0}]
    assert pipeline.played_minutes(request, videos) == round((48 + 48) / 60, 1)


def test_unknown_minutes_give_no_distance(tmp_path: Path) -> None:
    video = _video(tmp_path / "full.mp4", 30)
    # A whole video also holds breaks and bench time: no minutes, no distance.
    assert pipeline.played_minutes(_request([]), [{"label": "FULL", "path": video, "yt_offset": 0}]) is None
    stat, = pipeline.compute_player_stats(_request([]).players, [], None)
    assert (stat.minutes_played, stat.estimated_distance_m, stat.estimated_distance_low_m,
            stat.estimated_distance_high_m) == (None, 0, 0, 0)


def test_unreadable_period_falls_back_to_the_requested_range(tmp_path: Path) -> None:
    request = _request([PeriodRange(label="P1", start_sec=0, end_sec=600)])
    missing = [{"label": "P1", "path": tmp_path / "missing.mp4", "yt_offset": 0.0}]
    assert pipeline.played_minutes(request, missing) == 10.0


def test_distance_scales_with_minutes_played() -> None:
    players = [PlayerProfile(name="A", number="31"), PlayerProfile(name="B", number="10")]
    stats = pipeline.compute_player_stats(players, [], 20.0)
    assert [(s.minutes_played, s.estimated_distance_low_m, s.estimated_distance_m,
             s.estimated_distance_high_m) for s in stats] == [(20.0, 2240, 2300, 2360)] * 2
    short, = pipeline.compute_player_stats(players[:1], [], 6.5)
    assert short.estimated_distance_m == 748  # not a fixed 1150 m per period
