"""Tests for storyboard scan coverage and scorer/assist attribution."""

from __future__ import annotations

from pathlib import Path
from threading import Event

import httpx
import pytest

from app import pipeline
from app.config import Settings
from app.models import AnalyzeGameRequest, PeriodRange, PlayEvent, PlayerProfile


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


def _roles(**evidence):
    raw = dict(make_frame=10, release_frame=7, scorer_identity_frame=6,
               pass_frame=2, passer_identity_frame=1, pass_leads_to_made_shot=True)
    return pipeline.resolve_attribution(
        {**raw, **evidence}, {"10", "7"}, [pipeline.FrameSheet(Path("burst.jpg"), 0, 12)]
    )


def test_assisted_triple_credits_scorer_and_passer_separately() -> None:
    roles = _roles(basket_points=3, scorer_number="7", assist_number="#10")
    assert roles["scorer_number"] == "7"
    assert roles["assist_number"] == "10"
    assert roles["is_direct_points"] == 3
    assert roles["is_assist"] is True

    play = _play(category="ASISTENCIA", **{k: roles[k] for k in roles})
    stats = {s.number: s for s in pipeline.compute_player_stats(_players(), [play], None)}
    assert (stats["7"].points, stats["7"].assists) == (3, 0)
    assert (stats["10"].points, stats["10"].assists, stats["10"].points_created) == (0, 1, 3)


def test_untracked_scorer_gives_only_the_assist() -> None:
    roles = _roles(basket_points=2, scorer_number="23", assist_number="10")
    assert roles["is_direct_points"] == 0
    assert roles["is_assist"] is True
    play = _play(**{k: roles[k] for k in roles})
    stats = {s.number: s for s in pipeline.compute_player_stats(_players(), [play], None)}
    assert (stats["10"].points, stats["10"].assists, stats["10"].points_created) == (0, 1, 2)


def test_attribution_accepts_exact_frame_labels_and_string_points() -> None:
    roles = _roles(
        basket_points="2",
        make_frame="F10",
        release_frame="F7",
        scorer_identity_frame="6",
        pass_frame="F2",
        passer_identity_frame="F1",
        scorer_number="7",
        assist_number="10",
    )
    assert roles == {
        "player_numbers": ["7", "10"],
        "basket_points": 2,
        "scorer_number": "7",
        "assist_number": "10",
        "is_direct_points": 2,
        "is_assist": True,
    }


def test_unclear_scorer_counts_for_nobody() -> None:
    roles = _roles(player_numbers=["10", "7"], basket_points=2)
    assert roles["scorer_number"] is None
    play = _play(**{k: roles[k] for k in roles})
    stats = pipeline.compute_player_stats(_players(), [play], None)
    assert all(s.points == 0 and s.assists == 0 for s in stats)


def test_missing_roles_never_fall_back_to_visible_players() -> None:
    single = _roles(player_numbers=["10"], is_direct_points=2, is_assist=False)
    assert (single["scorer_number"], single["is_direct_points"]) == (None, 0)

    # The old bug: two tracked players in an assist play both got points and the assist.
    ambiguous = _roles(player_numbers=["10", "7"], is_direct_points=2, is_assist=True)
    assert ambiguous["scorer_number"] is None
    assert ambiguous["assist_number"] is None
    assert ambiguous["is_direct_points"] == 0
    assert ambiguous["is_assist"] is False


@pytest.mark.parametrize("make", [None, 42, False])
def test_assist_requires_a_made_basket_in_the_submitted_frames(make):
    roles = _roles(basket_points=2, assist_number="10", make_frame=make)
    assert (roles["assist_number"], roles["is_assist"], roles["basket_points"]) == (None, False, 0)


def test_rebounds_and_defense_still_count_for_every_tracked_player() -> None:
    plays = [
        _play(category="REBOTE", player_numbers=["10"]),
        _play(play_id="P1_02", category="DEFENSA", player_numbers=["10", "7"]),
    ]
    stats = {s.number: s for s in pipeline.compute_player_stats(_players(), plays, None)}
    assert (stats["10"].rebounds, stats["10"].steals_blocks) == (1, 1)
    assert (stats["7"].rebounds, stats["7"].steals_blocks) == (0, 1)


# --------------------------------------------------------------------- gemini errors


def test_retired_model_404_tells_user_which_setting_to_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = httpx.Request("POST", "https://example.test")
    response = httpx.Response(
        404, json={"error": {"message": "models/old-model is no longer available"}}, request=request,
    )
    async def post(*args, **kwargs):
        return response

    monkeypatch.setattr(pipeline, "_post_vision", post)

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


@pytest.mark.parametrize(
    ("start", "end", "expected_offset", "expected_data"),
    [(5, 10, 5.0, b"B"), (7, 11, 5.0, b"BC")],
)
def test_period_download_uses_only_overlapping_segments(
    start: int, end: int, expected_offset: float, expected_data: bytes,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    segments = [(5.0, key) for key in ("A", "B", "C")]
    monkeypatch.setattr(pipeline, "_cdn_get", lambda key: httpx.Response(200, content=key.encode()))
    out = tmp_path / "period.ts"
    assert pipeline._download_segments(segments, start, end, out) == expected_offset
    assert out.read_bytes() == expected_data


def test_hls_video_prefers_full_hd_and_falls_back_to_real_720p() -> None:
    sd = {"url": "720.m3u8", "height": 720, "protocol": "m3u8_native"}
    hd = {**sd, "height": 1080, "url": "1080.m3u8"}
    unusable = [{**hd, "protocol": "https"}, {**hd, "has_drm": True},
                {**hd, "vcodec": "none"}, {**hd, "height": 2160}]
    assert pipeline._pick_hls_video([sd, *unusable, hd]) == hd
    assert pipeline._pick_hls_video([*unusable, sd]) == sd
    with pytest.raises(RuntimeError, match="1080p ni en 720p"):
        pipeline._pick_hls_video(unusable)


# --------------------------------------------------------------------- scan coverage


def test_storyboards_keep_full_size_tiles_across_sheet_boundary(tmp_path: Path) -> None:
    import cv2
    import numpy as np
    from PIL import Image

    video = tmp_path / "period.avi"
    writer = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"MJPG"), 1, (64, 36))
    try:
        for sec in range(61):
            color = (0, 0, 255) if sec == 60 else (0, 255, 0)
            writer.write(np.full((36, 64, 3), color, dtype=np.uint8))
    finally:
        writer.release()

    result = pipeline.build_storyboards(
        [{"label": "P2", "path": video, "yt_offset": 100}], tmp_path, lambda *args: None,
    )
    first, last = result["P2"]
    with Image.open(first) as sheet:
        assert sheet.size == (1920, 1350)
        assert sheet.getpixel((1915, 1345))[1] > 240
    with Image.open(last) as sheet:
        assert sheet.getpixel((475, 265))[0] > 240
        assert max(sheet.getpixel((500, 265))) < 40


def test_hd_youtube_input_keeps_annotated_output_at_720p(tmp_path: Path) -> None:
    import cv2
    from app.config import resolve_ffmpeg_bin
    from app.models import PlayerKeyframe

    ffmpeg_bin = resolve_ffmpeg_bin()
    video = tmp_path / "full-hd.mp4"
    pipeline._ffmpeg([ffmpeg_bin, "-y", "-f", "lavfi", "-i", "color=s=1920x1080:r=2:d=1",
                      "-c:v", "libx264", str(video)])
    play = _play(clip_duration_sec=1, keyframes=[
        PlayerKeyframe(t_sec=0, player_number="10", x_px=950, head_y=240, feet_y=400),
    ])
    master = pipeline.render_annotated_clips(
        [{"label": "P1", "path": video}], _players(), [play], tmp_path, ffmpeg_bin,
        lambda *args: None, youtube_source=True,
    )
    cap = cv2.VideoCapture(str(tmp_path / "clips_annotated" / master))
    try:
        ok, frame = cap.read()
        assert ok and frame.shape[:2] == (720, 1280)
        assert frame[400, 982].max() > 160  # right edge of the player's floor ring
    finally:
        cap.release()


def test_scan_covers_every_storyboard_sheet_and_keeps_direction_per_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 5 sheets with SCAN_SHEETS_PER_CALL=2 -> batches of [2, 2, 1]
    sheets = [tmp_path / f"P1_sheet_{i:02d}.jpg" for i in range(1, 6)]
    scan_calls: list[list[Path]] = []

    def fake_gemini(api_key: str, model: str, prompt: str, images: list[Path], on_attempt=None) -> dict:
        if model == "scan-model":
            scan_calls.append(images)
            batch = len(scan_calls)
            # Teams switch rims in the last batch (e.g. a full-game video).
            direction = "RIGHT" if batch < 3 else "LEFT"
            return {
                "attack_direction": direction,
                "scoreboard_increments_yt_sec": [batch * 300],
                "notable_hustle_yt_sec": [600, 610] if batch == 2 else [],
            }
        pytest.fail("Only the scan provider should be used here")

    monkeypatch.setattr(pipeline, "_gemini_generate_json", fake_gemini)
    req = AnalyzeGameRequest(source="game.mp4", players=_players())
    candidates, notes = pipeline._scan_period_batches(
        _settings(tmp_path), req, "P1", 0.0, sheets, 1, 1, lambda *a: None,
    )

    assert [len(c) for c in scan_calls] == [2, 2, 1]
    assert [p for c in scan_calls for p in c] == sheets
    assert {sec: (c.direction, c.score_increment, c.hustle) for sec, c in candidates.items()} == {
        300: ("RIGHT", True, False), 600: ("RIGHT", True, True),
        610: ("RIGHT", False, True), 900: ("LEFT", True, False),
    }
    assert len(notes) == 3 and notes[-1].endswith("aro LEFT")


@pytest.fixture
def audit_media_stub(monkeypatch):
    monkeypatch.setattr(pipeline.FramePeriod, "open", lambda path, offset, requested:
                        pipeline.FramePeriod(path, offset, 10, offset, offset + 1200, 12000))
    monkeypatch.setattr(pipeline, "build_bursts", lambda *args: [])
    monkeypatch.setattr(pipeline, "_verify_bursts", lambda *args: {"basket_points": 0})


def test_resume_audit_keeps_finished_batches_and_candidates(tmp_path, monkeypatch, audit_media_stub):
    sheets = [tmp_path / f"{i}.jpg" for i in range(3)]
    scans, moments = [], []

    def scan(settings, stage, prompt, batch, *, on_attempt=None):
        assert stage == "scan"
        scans.append(batch)
        if len(scans) == 2:
            raise RuntimeError("scan interrupted")
        return {"notable_hustle_yt_sec": [10 if batch[0] == sheets[0] else 130]}

    finished = Event()
    def candidate(settings, video, label, sec, *args):
        moments.append(sec)
        if sec == 10:
            finished.set()
        elif moments.count(130) == 1:
            assert finished.wait(5)
            raise RuntimeError("audit interrupted")
        return pipeline._Audited(dict(yt_sec=sec, yt_timestamp=str(sec), keyframes=[],
                                      basket_points=0, scorer_number=None, assist_number=None),
                                 False, None, None)

    monkeypatch.setattr(pipeline, "_vision_generate_json", scan)
    monkeypatch.setattr(pipeline, "_audit_candidate", candidate)
    args = (_settings(tmp_path), AnalyzeGameRequest(source="game.mp4"),
            [{"label": "P1", "path": tmp_path / "game.mp4", "yt_offset": 0}],
            {"P1": sheets}, tmp_path, lambda *args: None)
    with pytest.raises(RuntimeError, match="scan interrupted"):
        pipeline._audit_with_gemini(*args)
    with pytest.raises(RuntimeError, match="audit interrupted"):
        pipeline._audit_with_gemini(*args)
    _, _, _, reviewed = pipeline._audit_with_gemini(*args)
    assert scans == [sheets[:2], sheets[2:], sheets[2:]]
    assert sorted(moments) == [10, 130, 130]
    assert [r.yt_sec for r in reviewed] == [10, 130]


def test_resume_retries_invalid_included_event(tmp_path, monkeypatch, audit_media_stub):
    from pydantic import ValidationError

    replies = iter([None, "Buen rebote"])
    def vision(settings, stage, prompt, images, *, on_attempt=None):
        if stage == "scan":
            return {"notable_hustle_yt_sec": [10]}
        return {"include_clip": True, "category": "REBOTE", "title": next(replies)}

    monkeypatch.setattr(pipeline, "build_zoom_grid", lambda *args: None)
    monkeypatch.setattr(pipeline, "_vision_generate_json", vision)
    args = (_settings(tmp_path), AnalyzeGameRequest(source="game.mp4"),
            [{"label": "P1", "path": tmp_path / "game.mp4", "yt_offset": 0}],
            {"P1": [tmp_path / "sheet.jpg"]}, tmp_path, lambda *args: None)
    with pytest.raises(ValidationError, match="title"):
        pipeline._audit_with_gemini(*args)
    plays, *_ = pipeline._audit_with_gemini(*args)
    assert [p.title for p in plays] == ["Buen rebote"]


def test_scan_and_audit_progress_stays_monotonic_across_periods(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, audit_media_stub,
) -> None:
    periods = [{"label": p, "path": tmp_path / f"{p}.mp4", "yt_offset": 0} for p in ("P1", "P2")]
    sheets = {p["label"]: [tmp_path / f"sheet_{i}.jpg" for i in range(3)] for p in periods}
    monkeypatch.setattr(pipeline, "build_zoom_grid", lambda *args: None)
    def vision(settings, stage, prompt, images, *, on_attempt=None):
        if stage == "scan":
            on_attempt("Gemini API (scan-model)", 1)
            return {"scoreboard_increments_yt_sec": [5, 15]}
        return {"include_clip": False}

    monkeypatch.setattr(pipeline, "_vision_generate_json", vision)
    progress = []
    pipeline._audit_with_gemini(
        _settings(tmp_path), AnalyzeGameRequest(source="game.mp4", players=_players()),
        periods, sheets, tmp_path, lambda stage, pct, msg: progress.append(pct),
    )
    assert len(progress) == 10  # two scans, audit start and two audited candidates per period
    assert progress == sorted(progress)
    assert (progress[0], progress[-1]) == (45, 71)


@pytest.mark.parametrize("old_policy", ["quality", "interval"])
def test_youtube_cache_persists_and_restores_actual_offset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, old_policy: str
) -> None:
    import json
    import sys
    import types
    from app.models import PeriodRange

    cache_dir = tmp_path / "cache" / "youtube" / "dQw4w9WgXcQ"
    cache_dir.mkdir(parents=True)
    cached_p1 = cache_dir / "100_200.mp4"
    cached_p1.write_bytes(b"0" * 1_000_001)
    pipeline._write_cached_offset(cached_p1, 96.5, 720)

    # Full-cache hit should restore persisted offset without invoking yt_dlp.
    req_full = AnalyzeGameRequest(
        source="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        periods=[PeriodRange(label="P1", start_sec=100, end_sec=200)],
        players=_players(),
    )
    job1 = tmp_path / "jobs" / "job1"
    out_full = pipeline.prepare_period_videos(req_full, job1, _settings(tmp_path), lambda *a: None)
    pinned = job1 / "downloads" / "P1_100_200.mp4"
    assert out_full == [{"label": "P1", "path": pinned, "yt_offset": 96.5}]
    assert pinned.read_bytes() == cached_p1.read_bytes()

    # P2 either used a different video policy or included adjacent segments.
    cached_p2 = cache_dir / "300_400.mp4"
    cached_p2.write_bytes(b"0" * 1_000_001)
    meta = {"yt_offset": 300, "audio_policy": pipeline._AUDIO_POLICY}
    if old_policy == "quality":
        meta["interval_policy"] = pipeline._INTERVAL_POLICY
    else:
        meta["video_policy"] = pipeline._VIDEO_POLICY
    cached_p2.with_suffix(".json").write_text(json.dumps(meta), encoding="utf-8")

    class FakeYDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, source, download=False, ie_key=None, process=False):
            return {"formats": [
                {"format_id": "270", "height": 1080, "protocol": "m3u8_native",
                 "url": "https://r1.googlevideo.com/v.m3u8"},
            ]}

    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=FakeYDL))
    monkeypatch.setattr(pipeline, "parse_m3u8", lambda url: [(10.0, "https://r1.googlevideo.com/seg")])
    monkeypatch.setattr(pipeline, "_download_segments", lambda segs, s, e, out: 294.25)
    monkeypatch.setattr(
        pipeline,
        "_ffmpeg",
        lambda cmd: Path(cmd[-1]).write_bytes(b"1" * 1_000_005),
    )

    req_partial = AnalyzeGameRequest(
        source="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        periods=[
            PeriodRange(label="P1", start_sec=100, end_sec=200),
            PeriodRange(label="P2", start_sec=300, end_sec=400),
        ],
        players=_players(),
    )
    job2 = tmp_path / "jobs" / "job2"
    out_partial = pipeline.prepare_period_videos(req_partial, job2, _settings(tmp_path), lambda *a: None)
    assert out_partial == [
        {"label": "P1", "path": job2 / "downloads" / "P1_100_200.mp4", "yt_offset": 96.5},
        {"label": "P2", "path": job2 / "downloads" / "P2_300_400.mp4", "yt_offset": 294.25},
    ]
    assert pipeline._read_cached_offset(cached_p2) == 294.25
    assert json.loads(cached_p2.with_suffix(".json").read_text())["height"] == 1080



def test_exported_clips_cover_audit_window_and_three_seconds_after_play(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, audit_media_stub,
) -> None:
    def fake_vision(settings, stage, prompt, images, *, on_attempt=None):
        if stage == "scan":
            return {"scoreboard_increments_yt_sec": [105, 160]}
        return {"include_clip": True}

    monkeypatch.setattr(pipeline, "_vision_generate_json", fake_vision)
    monkeypatch.setattr(pipeline, "build_zoom_grid", lambda *args: None)
    plays, _, _, _ = pipeline._audit_with_gemini(
        _settings(tmp_path), AnalyzeGameRequest(source="game.mp4", players=_players()),
        [{"label": "P1", "path": tmp_path / "game.mp4", "yt_offset": 100.0}],
        {"P1": [tmp_path / "sheet.jpg"]}, tmp_path, lambda *args: None,
    )
    assert [(p.clip_start_sec, p.clip_duration_sec) for p in plays] == [(0, 8), (48, 15)]


def test_close_candidates_are_audited_while_later_grids_are_prepared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, audit_media_stub,
) -> None:
    first_reported = Event()

    def fake_zoom(video, window, direction, path):
        if not path.stem.startswith("P1_100"):
            assert first_reported.wait(5)

    def fake_vision(settings, stage, prompt, images, *, on_attempt=None):
        if stage == "scan":
            return {"scoreboard_increments_yt_sec": [112, 100], "notable_hustle_yt_sec": [106]}
        return {"include_clip": True}

    def progress(stage, pct, message):
        if message.startswith("Jugada revisada 1/3"):
            first_reported.set()

    monkeypatch.setattr(pipeline, "_vision_generate_json", fake_vision)
    monkeypatch.setattr(pipeline, "build_zoom_grid", fake_zoom)
    plays, _, _, _ = pipeline._audit_with_gemini(
        _settings(tmp_path), AnalyzeGameRequest(source="game.mp4", players=_players()),
        [{"label": "P1", "path": tmp_path / "game.mp4", "yt_offset": 0}],
        {"P1": [tmp_path / "sheet.jpg"]}, tmp_path, progress,
    )
    assert [play.yt_sec for play in plays] == [100, 106, 112]


@pytest.mark.parametrize("failure", ["worker", "progress"])
def test_audit_failure_cancels_waiting_candidates(
    failure: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, audit_media_stub,
) -> None:
    cancelled = Event()
    started = []

    class ObservedPool(pipeline.ThreadPoolExecutor):
        def submit(self, *args, **kwargs):
            future = super().submit(*args, **kwargs)
            future.add_done_callback(lambda f: cancelled.set() if f.cancelled() else None)
            return future

    def fake_zoom(video, window, direction, path):
        sec = int(path.stem.split("_")[1])
        started.append(sec)
        if sec:
            assert cancelled.wait(5)
        elif failure == "worker":
            raise RuntimeError("worker")

    def progress(stage, pct, message):
        if message.startswith("Jugada revisada") and failure == "progress":
            raise RuntimeError("progress")

    monkeypatch.setattr(pipeline, "ThreadPoolExecutor", ObservedPool)
    monkeypatch.setattr(pipeline, "build_zoom_grid", fake_zoom)
    monkeypatch.setattr(
        pipeline, "_vision_generate_json",
        lambda settings, stage, prompt, images, **kwargs: {"scoreboard_increments_yt_sec": list(range(10))}
        if stage == "scan" else {"include_clip": False},
    )
    with pytest.raises(RuntimeError, match=failure):
        pipeline._audit_with_gemini(
            _settings(tmp_path), AnalyzeGameRequest(source="game.mp4", players=_players()),
            [{"label": "P1", "path": tmp_path / "game.mp4", "yt_offset": 0}],
            {"P1": [tmp_path / "sheet.jpg"]}, tmp_path, progress,
        )
    assert cancelled.is_set()
    assert len(started) < 10


def test_pick_original_hls_audio_avoids_dubbed_track() -> None:
    formats = [
        {"format_id": "234-1", "format_note": "English (auto-dubbed)", "url": "https://example.com/en.m3u8"},
        {"format_id": "234-0", "format_note": "Spanish (original)", "url": "https://example.com/es.m3u8"},
    ]
    picked = pipeline._pick_original_hls_audio(formats)
    assert picked is not None
    assert picked["format_id"] == "234-0"


@pytest.mark.parametrize("note", ["Spanish (original)", "", "English (auto-dubbed)"])
def test_audio_prefers_234_within_tier(note: str) -> None:
    formats = [{"format_id": fid, "format_note": note, "url": "audio"} for fid in ("233", "234")]
    assert pipeline._pick_original_hls_audio(formats) is formats[1]


def test_audio_prefers_original_233_over_unlabelled_234() -> None:
    formats = [
        {"format_id": "234", "url": "audio"},
        {"format_id": "233", "format_note": "Spanish (original)", "url": "audio"},
    ]
    assert pipeline._pick_original_hls_audio(formats) is formats[1]


def test_refresh_cache_deletes_cached_period_and_redownloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.models import PeriodRange
    cache_dir = tmp_path / "cache" / "youtube" / "dQw4w9WgXcQ"
    cache_dir.mkdir(parents=True)
    cached_p1 = cache_dir / "100_200.mp4"
    cached_p1.write_bytes(b"0" * 1_000_001)
    pipeline._write_cached_offset(cached_p1, 96.5, 1080)

    class FakeYDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, source, download=False, ie_key=None, process=False):
            return {
                "formats": [
                    {
                        "format_id": "270",
                        "height": 1080,
                        "protocol": "m3u8_native",
                        "vcodec": "avc1",
                        "url": "https://r1.googlevideo.com/v.m3u8",
                    }
                ]
            }

    import yt_dlp

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    monkeypatch.setattr(pipeline, "parse_m3u8", lambda _u: [(100.0, "https://r1.googlevideo.com/seg.ts")])
    monkeypatch.setattr(pipeline, "_download_segments", lambda _s, _a, _b, dest: (dest.write_bytes(b"ts"), 99.0)[1])
    monkeypatch.setattr(pipeline, "_ffmpeg", lambda cmd: Path(cmd[-1]).write_bytes(b"new-mp4-bytes"))

    req = AnalyzeGameRequest(
        source="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        periods=[PeriodRange(label="P1", start_sec=100, end_sec=200)],
        players=_players(),
        refresh_cache=True,
    )
    out = pipeline.prepare_period_videos(req, tmp_path / "jobs" / "job2", _settings(tmp_path), lambda *a: None)
    assert out == [{"label": "P1", "path": tmp_path / "jobs/job2/downloads/P1_100_200.mp4", "yt_offset": 99.0}]
    assert cached_p1.read_bytes() == b"new-mp4-bytes"
    cached_p1.unlink()
    assert pipeline.prepare_period_videos(req, tmp_path / "jobs/job2", _settings(tmp_path), lambda *a: None) == out
    assert not cached_p1.exists() and out[0]["path"].read_bytes() == b"new-mp4-bytes"


def test_configured_period_attack_direction_overrides_stage1_guess_and_renders_in_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.templates import render_home_page

    sheet = tmp_path / "P4_sheet_01.jpg"
    sheet.write_bytes(b"jpg")
    prompts = []

    def fake_gemini(api_key: str, model: str, prompt: str, images: list[Path], on_attempt=None) -> dict:
        prompts.append(prompt)
        return {"attack_direction": "RIGHT", "scoreboard_increments_yt_sec": [1900], "notable_hustle_yt_sec": []}

    monkeypatch.setattr(pipeline, "_gemini_generate_json", fake_gemini)
    req = AnalyzeGameRequest(
        source="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        periods=[PeriodRange(label="P4", start_sec=1800, end_sec=2400, attack_direction="LEFT")],
        players=_players(),
    )
    candidates, notes = pipeline._scan_period_batches(
        _settings(tmp_path), req, "P4", 1800.0, [sheet], 1, 1, lambda *a: None,
    )
    assert candidates[1900].direction == "LEFT"
    assert notes == ["P4: equipo ataca aro LEFT (configurado)"]
    assert "Confirmed attack direction for this period: LEFT basket" in prompts[0]

    html = render_home_page([], "http://localhost:8080", queue_positions={})
    assert "Aro atacado" in html and 'data-pf="direction"' in html
