"""Tests for storyboard scan coverage and scorer/assist attribution."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from app import pipeline
from app.config import Settings
from app.models import AnalyzeGameRequest, PlayEvent, PlayerProfile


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
        PlayerProfile(name="Jugador Diez", number="10"),
        PlayerProfile(name="Jugador Siete", number="7", arrow_color="#38BDF8"),
    ]


def _play(**kw) -> PlayEvent:
    base = dict(
        play_id="P1_01",
        period="P1",
        yt_sec=100,
        yt_timestamp="01:40",
        category="DOBLE",
        player_numbers=[],
        title="t",
        coach_tip="c",
    )
    base.update(kw)
    return PlayEvent(**base)


# --------------------------------------------------------------------- attribution


def test_assisted_triple_credits_scorer_and_passer_separately() -> None:
    roles = pipeline.resolve_attribution(
        {
            "player_numbers": ["10", "7"],
            "basket_points": 3,
            "scorer_number": "7",
            "assist_number": "#10",
        },
        {"10", "7"},
    )
    assert roles["scorer_number"] == "7"
    assert roles["assist_number"] == "10"
    assert roles["is_direct_points"] == 3
    assert roles["is_assist"] is True

    play = _play(category="ASISTENCIA", **{k: roles[k] for k in roles})
    stats = {s.number: s for s in pipeline.compute_player_stats(_players(), [play], 2)}
    assert (stats["7"].points, stats["7"].assists) == (3, 0)
    assert (stats["10"].points, stats["10"].assists, stats["10"].points_created) == (0, 1, 3)


def test_untracked_scorer_gives_only_the_assist() -> None:
    roles = pipeline.resolve_attribution(
        {"player_numbers": ["10"], "basket_points": 2, "scorer_number": "23", "assist_number": "10"},
        {"10", "7"},
    )
    assert roles["is_direct_points"] == 0
    assert roles["is_assist"] is True
    play = _play(**{k: roles[k] for k in roles})
    stats = {s.number: s for s in pipeline.compute_player_stats(_players(), [play], 1)}
    assert (stats["10"].points, stats["10"].assists, stats["10"].points_created) == (0, 1, 2)


def test_unclear_scorer_counts_for_nobody() -> None:
    roles = pipeline.resolve_attribution(
        {"player_numbers": ["10", "7"], "basket_points": 2, "scorer_number": None, "assist_number": None},
        {"10", "7"},
    )
    assert roles["scorer_number"] is None
    play = _play(**{k: roles[k] for k in roles})
    stats = pipeline.compute_player_stats(_players(), [play], 1)
    assert all(s.points == 0 and s.assists == 0 for s in stats)


def test_legacy_response_is_attributed_only_when_unambiguous() -> None:
    tracked = {"10", "7"}
    single = pipeline.resolve_attribution(
        {"player_numbers": ["10"], "is_direct_points": 2, "is_assist": False}, tracked
    )
    assert (single["scorer_number"], single["is_direct_points"]) == ("10", 2)

    # The old bug: two tracked players in an assist play both got points and the assist.
    ambiguous = pipeline.resolve_attribution(
        {"player_numbers": ["10", "7"], "is_direct_points": 2, "is_assist": True}, tracked
    )
    assert ambiguous["scorer_number"] is None
    assert ambiguous["assist_number"] is None
    assert ambiguous["is_direct_points"] == 0
    assert ambiguous["is_assist"] is False


def test_rebounds_and_defense_still_count_for_every_tracked_player() -> None:
    plays = [
        _play(category="REBOTE", player_numbers=["10"]),
        _play(play_id="P1_02", category="DEFENSA", player_numbers=["10", "7"]),
    ]
    stats = {s.number: s for s in pipeline.compute_player_stats(_players(), plays, 1)}
    assert (stats["10"].rebounds, stats["10"].steals_blocks) == (1, 1)
    assert (stats["7"].rebounds, stats["7"].steals_blocks) == (0, 1)


# --------------------------------------------------------------------- gemini errors


def test_retired_model_404_tells_user_which_setting_to_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = httpx.Request("POST", "https://example.test")
    response = httpx.Response(404, text="models/old-model is no longer available", request=request)
    monkeypatch.setattr(pipeline.httpx, "post", lambda *a, **kw: response)

    with pytest.raises(RuntimeError) as err:
        pipeline._gemini_generate_json("key", "old-model", "prompt", [])

    message = str(err.value)
    assert "old-model" in message
    assert "GEMINI_SCAN_MODEL" in message and "GEMINI_AUDIT_MODEL" in message
    assert "no longer available" in message


# --------------------------------------------------------------------- hls download


def test_segment_download_follows_cdn_redirects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "first.googlevideo.com":
            return httpx.Response(302, headers={"Location": "https://second.googlevideo.com/seg.ts"})
        return httpx.Response(200, content=b"segment-bytes")

    real_client = httpx.Client
    monkeypatch.setattr(
        pipeline.httpx,
        "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )

    out_ts = tmp_path / "out.ts"
    offset = pipeline._download_segments([(5.0, "https://first.googlevideo.com/seg.ts")], 0, 5, out_ts)

    assert offset == 0.0
    assert out_ts.read_bytes() == b"segment-bytes"


# --------------------------------------------------------------------- scan coverage


def test_scan_covers_every_storyboard_sheet_and_keeps_direction_per_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 14 sheets = 14 minutes of a period: previously only the first 6 were scanned.
    sheets = [tmp_path / f"P1_sheet_{i:02d}.jpg" for i in range(1, 15)]
    scan_calls: list[list[Path]] = []
    audited: list[tuple[int, str]] = []

    def fake_gemini(api_key: str, model: str, prompt: str, images: list[Path]) -> dict:
        if model == "scan-model":
            scan_calls.append(images)
            batch = len(scan_calls)
            # Teams switch rims in the last batch (e.g. a full-game video).
            direction = "RIGHT" if batch < 3 else "LEFT"
            return {
                "attack_direction": direction,
                "scoreboard_increments_yt_sec": [batch * 300],
                "notable_hustle_yt_sec": [],
            }
        return {"include_clip": False}

    def fake_zoom(video, yt_offset, yt_sec, direction, out_path) -> None:
        audited.append((yt_sec, direction))

    monkeypatch.setattr(pipeline, "_gemini_generate_json", fake_gemini)
    monkeypatch.setattr(pipeline, "build_zoom_grid", fake_zoom)

    req = AnalyzeGameRequest(source="game.mp4", players=_players())
    plays, stats, notes = pipeline._audit_with_gemini(
        _settings(tmp_path),
        req,
        [{"label": "P1", "path": tmp_path / "P1.mp4", "yt_offset": 0.0}],
        {"P1": sheets},
        tmp_path,
        lambda *a: None,
    )

    assert [len(c) for c in scan_calls] == [6, 6, 2]
    assert [p for c in scan_calls for p in c] == sheets
    assert audited == [(300, "RIGHT"), (600, "RIGHT"), (900, "LEFT")]
    assert len(notes) == 3 and notes[-1].endswith("aro LEFT")
    assert plays == [] and len(stats) == 2
