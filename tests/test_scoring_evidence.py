"""Scoring adjudication with known source frames and simulated vision providers."""

import base64
import io
import json
import re

import cv2
import httpx
import numpy as np
import pytest
from PIL import Image

from app import pipeline
from app.config import Settings
from app.models import AnalyzeGameRequest, PeriodRange, PlayerProfile


@pytest.fixture
def game(tmp_path):
    path = tmp_path / "period.mp4"
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 7.5, (128, 72))
    try:
        assert writer.isOpened()
        for i in range(225):
            bits = np.array([255 if i & (1 << bit) else 0 for bit in range(8)], dtype=np.uint8)
            frame = np.zeros((72, 128, 3), dtype=np.uint8)
            # Write the 8-bit frame barcode inside the 65% RIGHT offensive crop (x=45..125).
            frame[:, 45:125] = bits.repeat(10)[None, :, None]
            writer.write(frame)
    finally:
        writer.release()
    return {"label": "P1", "path": path, "yt_offset": 90.4}


def _run(game, directory, provider="gemini"):
    settings = Settings(
        gemini_api_key="test", gemini_scan_model="scan", gemini_audit_model="audit",
        host="localhost", port=8080, public_base_url="http://localhost", data_dir=directory,
        ffmpeg_bin="ffmpeg", vision_provider=provider, kimi_api_key="test",
    )
    request = AnalyzeGameRequest(source="game.mp4", players=[
        PlayerProfile(number=n, name=f"Jugador {n}") for n in ("7", "10")
    ], periods=[PeriodRange(label="P1", start_sec=92, end_sec=120)])
    sheets = pipeline.build_storyboards([game], directory, lambda *_: None)
    return pipeline._audit_with_gemini(settings, request, [game], sheets, directory, lambda *_: None)


def _indices(image):
    from app.scoring_evidence import BURST_HEADER_H, BURST_TILE_H, BURST_TILE_W

    row_h = BURST_TILE_H + BURST_HEADER_H
    assert image.format == "JPEG" and image.width == 4 * BURST_TILE_W
    result = []
    for y in range(0, image.height, row_h):
        for x in range(0, image.width, BURST_TILE_W):
            # Every occupied tile has a frame/time label above its cropped-court image.
            if image.crop((x, y, x + 250, y + BURST_HEADER_H)).getextrema()[0][1] < 180:
                continue
            result.append(sum(
                1 << bit for bit in range(8)
                if image.getpixel((x + round((10 * bit + 5) * BURST_TILE_W / 83), y + 200))[0] > 128
            ))
    assert result == list(range(result[0], result[-1] + 1))
    return result


@pytest.mark.parametrize("provider", ["gemini", "kimi"])
def test_wire_jpegs_locate_rejected_increment_and_extend_clip(
    provider, game, tmp_path, monkeypatch,
):
    calls = []
    submitted_images = set()

    async def post(url, **kwargs):
        body = kwargs["json"]
        if provider == "kimi":
            parts = body["messages"][0]["content"]
            payloads = [p["image_url"]["url"].split(",")[1] for p in parts[1:]]
        else:
            parts = body["contents"][0]["parts"]
            payloads = [p["inlineData"]["data"] for p in parts[1:]]
        prompt = parts[0]["text"]
        if "storyboard contact sheets" not in prompt:
            submitted_images.update(base64.b64decode(p) for p in payloads)
        if "storyboard contact sheets" in prompt:
            output = {"scoreboard_increments_yt_sec": [110], "notable_hustle_yt_sec": [110]}
        elif "Locate the action" in prompt:
            calls.append("locate")
            output = dict(include_clip=False, title="#7 marca tras pase de #10", coach_tip="Gran asistencia de #10",
                          category="MEJORAR", scorer_number="7", assist_number="10")
            if calls.count("locate") == 2:
                output.update(pass_yt_sec=93.1, release_yt_sec=95, make_yt_sec=95.9)
            output["keyframes"] = [dict(tile_idx=1, player_number=n, x=240, head_y=104, feet_y=312)
                                   for n in ("7", "10")]
        else:
            calls.append("verify")
            groups = []
            for encoded in payloads:
                with Image.open(io.BytesIO(base64.b64decode(encoded))) as im:
                    groups.append(_indices(im))
            numbers = [i for group in groups for i in group]
            assert numbers == sorted(set(numbers))
            assert all(92 <= 90.4 + i / 7.5 < 120 for i in numbers)
            if calls.count("verify") == 1:
                assert min(numbers) >= 57  # Original overview starts at YT 98s.
                output = dict(basket_points=0, search_direction="earlier")
            else:
                assert {20, 34, 41} <= set(numbers)
                assert max(numbers) > 100  # First-pass evidence is still attached.
                output = dict(make_frame=41, basket_points=2, release_frame=34, pass_frame=20,
                              pass_leads_to_made_shot=True, search_direction="earlier")
                if provider == "gemini":
                    output.update(assist_number="10", passer_identity_frame=20,
                                  scorer_number="7", scorer_identity_frame=500)  # Not sent.
                else:
                    output.update(scorer_number="7", scorer_identity_frame=34,
                                  assist_number="10", passer_identity_frame=110)  # Different burst.
        text = json.dumps(output)
        reply = ({"choices": [{"message": {"content": text}}]} if provider == "kimi" else
                 {"candidates": [{"content": {"parts": [{"text": text}]}}]})
        return httpx.Response(200, json=reply, request=httpx.Request("POST", url))

    monkeypatch.setattr(pipeline, "_post_vision", post)
    plays, stats, notes, reviewed = _run(game, tmp_path, provider)
    assert calls == ["locate", "verify", "locate", "verify"]
    row, = reviewed
    assert len(row.evidence_filenames) == len(set(row.evidence_filenames))
    assert {(tmp_path / "scoring_plays" / name).read_bytes()
            for name in row.evidence_filenames} == submitted_images
    play, = plays
    assert play.yt_sec == 95 and any("F41" in n for n in notes)
    # Earlier evidence starts the clip; the original window and its 3s post-roll remain.
    first = 20 if provider == "gemini" else 34
    assert play.clip_start_sec == pytest.approx(first / 7.5)
    assert play.clip_duration_sec + play.clip_start_sec + 90.4 == pytest.approx(113)
    # Overview 98-110.13s: tile 1 is frame 57 + round(90 / 11) = 65, exactly as labelled.
    kf = next(k for k in play.keyframes if k.t_sec == pytest.approx((65 - first) / 7.5))
    # 128x72 source, RIGHT rim: crop x0 = 45, width 83 -> reference 1280x720 scales 480x416 cleanly.
    assert (kf.x_px, kf.head_y, kf.feet_y) == (865, 180, 540)
    if provider == "gemini":
        assert (play.category, play.scorer_number, play.assist_number) == ("ASISTENCIA", None, "10")
        assert "#7" not in play.title + play.coach_tip
        assert [(s.points, s.assists) for s in stats] == [(0, 0), (0, 1)]
    else:
        assert (play.category, play.scorer_number, play.assist_number) == ("DOBLE", "7", None)
        assert "#10" not in play.title + play.coach_tip
        assert [(s.points, s.assists) for s in stats] == [(2, 0), (0, 0)]


def test_same_make_merges_compatible_roles_but_keeps_distinct_baskets_and_defense(game, tmp_path, monkeypatch):
    verified = []
    submitted = {}

    def vision(settings, stage, prompt, images, *, on_attempt=None):
        if stage == "scan":
            return {"scoreboard_increments_yt_sec": [104, 105], "notable_hustle_yt_sec": [110, 119]}
        sec = int(re.search(r"(?:around|candidate) YT (\d+)s", prompt)[1])
        submitted.setdefault(sec, set()).update(image.name for image in images)
        if "Locate the action" in prompt:
            sec = int(re.search(r"around YT (\d+)s", prompt)[1])
            if sec == 119:
                return dict(include_clip=True, category="DEFENSA", title="Buen cierre", player_numbers=["7"])
            t = 103 if sec < 110 else 109
            return dict(include_clip=False, possible_scoring=True, pass_yt_sec=t - 2,
                        release_yt_sec=t - 1, make_yt_sec=t)
        sec = int(re.search(r"candidate YT (\d+)s", prompt)[1])
        verified.append(sec)
        if sec == 104:
            return dict(make_frame=95, basket_points=2, scorer_number="7",
                        release_frame=87, scorer_identity_frame=87)
        if sec == 105:
            return dict(make_frame=95, basket_points=2, assist_number="10", pass_frame=80,
                        passer_identity_frame=80, pass_leads_to_made_shot=True)
        return dict(make_frame=140, basket_points=1, scorer_number="7",
                    release_frame=132, scorer_identity_frame=132)

    monkeypatch.setattr(pipeline, "_vision_generate_json", vision)
    plays, stats, _, reviewed = _run(game, tmp_path)
    assert sorted(verified) == [104, 105, 110]
    # One reviewed row per basket: the two scoreboard anchors of F95 count once.
    assert [(r.scan_secs, r.origin, r.verified, r.basket_points, r.scorer_number, r.assist_number,
             r.make_frame, r.play_id) for r in reviewed] == [
        ([104, 105], "MARCADOR", True, 2, "7", "10", 95, "P1_01"),
        ([110], "JUGADA", True, 1, "7", None, 140, "P1_02"),
        ([119], "JUGADA", False, 0, None, None, None, "P1_03"),
    ]
    assert [(p.category, p.scorer_number, p.assist_number) for p in plays] == [
        ("DOBLE", "7", "10"), ("TIRO_LIBRE", "7", None), ("DEFENSA", None, None),
    ]
    assert plays[-1].clip_start_sec + plays[-1].clip_duration_sec == pytest.approx(120 - 90.4)
    assert [(s.points, s.assists, s.steals_blocks) for s in stats] == [(3, 0, 1), (0, 1, 0)]
    # Requested 92-120 s inside a 90.4-120.4 s video: 28 s of play for both players.
    assert {(s.minutes_played, s.estimated_distance_m) for s in stats} == {(0.5, 58)}
    for row in reviewed:
        assert set(row.evidence_filenames) == set().union(*(submitted[s] for s in row.scan_secs))
    monkeypatch.setattr(pipeline, "_audit_candidate",
                        lambda *args: pytest.fail("A resumed audit must reuse its checkpoint"))
    assert _run(game, tmp_path)[3] == reviewed


@pytest.mark.parametrize("second_make", [72, 71])
def test_second_search_preserves_first_role_and_cannot_join_different_makes(
    game, tmp_path, monkeypatch, second_make,
):
    verifications = 0

    def vision(settings, stage, prompt, images, *, on_attempt=None):
        nonlocal verifications
        if stage == "scan":
            return {"scoreboard_increments_yt_sec": [110]}
        if "Locate the action" in prompt:
            if verifications:
                return dict(include_clip=False, pass_yt_sec=97)
            return dict(include_clip=False, release_yt_sec=99, make_yt_sec=100)
        verifications += 1
        if verifications == 1:
            # The first response cites an unsent pass. Expansion cannot retroactively validate it.
            return dict(make_frame=72, basket_points=2, scorer_number="7", release_frame=65,
                        scorer_identity_frame=65, pass_frame=50, passer_identity_frame=50,
                        assist_number="10", pass_leads_to_made_shot=True, search_direction="earlier")
        return dict(make_frame=second_make, basket_points=2, pass_frame=50, passer_identity_frame=50,
                    assist_number="10", pass_leads_to_made_shot=True)

    monkeypatch.setattr(pipeline, "_vision_generate_json", vision)
    plays, stats, _, _ = _run(game, tmp_path)
    assert verifications == 2 and len(plays) == 1
    assert plays[0].scorer_number == "7" and stats[0].points == 2
    assert stats[1].assists == (1 if second_make == 72 else 0)


@pytest.mark.parametrize("failure", ["transport", "bad-response"])
def test_verification_errors_are_not_missing_visual_evidence(game, tmp_path, monkeypatch, failure):
    def vision(settings, stage, prompt, images, *, on_attempt=None):
        if stage == "scan":
            return {"scoreboard_increments_yt_sec": [101]}
        if "Locate the action" in prompt:
            return {"include_clip": False}
        if failure == "transport":
            raise RuntimeError("timeout proveedor")
        return {"error": "failed"}

    monkeypatch.setattr(pipeline, "_vision_generate_json", vision)
    with pytest.raises(RuntimeError, match="timeout proveedor|Respuesta de verificación visual no válida"):
        _run(game, tmp_path)


def test_bursts_cover_duration_at_high_fps(tmp_path, monkeypatch):
    from app.scoring_evidence import FramePeriod, build_bursts

    video = FramePeriod(tmp_path / "unused.mp4", 0, 30, 0, 200, 6000)
    calls = []

    class Cap:
        def __init__(self, *_):
            pass

        def set(self, _prop, index):
            calls.append([int(index)])
            return True

        def read(self):
            calls[-1].append(calls[-1][-1] + 1)
            return True, np.zeros((72, 128, 3), dtype=np.uint8)

        def get(self, _prop):
            return calls[-1][-1]

        def release(self):
            pass

    monkeypatch.setattr(cv2, "VideoCapture", Cap)
    sheets = build_bursts(video, (90, 102), [100.0], tmp_path / "s.jpg", lambda: None, None)
    frames = {i for s in sheets for i in range(s.first, s.stop)}
    assert all(s.stop - s.first <= 12 for s in sheets)
    assert {round(100.3 * 30), round(99.7 * 30)} <= frames


def test_no_basket_coaching_play_keeps_located_participants(game, tmp_path, monkeypatch):
    calls = []

    def vision(settings, stage, prompt, images, *, on_attempt=None):
        if stage == "scan":
            return {"scoreboard_increments_yt_sec": [], "notable_hustle_yt_sec": [104]}
        if "Locate the action" in prompt:
            calls.append("locate")
            return dict(include_clip=True, category="MEJORAR", title="Tiro forzado", release_yt_sec=103,
                        player_numbers=["7"], keyframes=[dict(tile_idx=11, player_number="7", x=240,
                                                              head_y=54, feet_y=216)])
        calls.append("verify")
        return dict(basket_points=0, make_frame=None)

    monkeypatch.setattr(pipeline, "_vision_generate_json", vision)
    plays, stats, _, _ = _run(game, tmp_path)
    assert calls == ["locate", "verify"]
    play, = plays
    assert play.category == "MEJORAR" and play.player_numbers == ["7"] and play.keyframes
    assert (play.scorer_number, play.assist_number, play.basket_points) == (None, None, 0)
    assert [(s.points, s.assists) for s in stats] == [(0, 0), (0, 0)]


def test_burst_centers_cover_delayed_scoreboard_when_locator_has_no_times():
    centers = pipeline._burst_centers({"include_clip": False}, (617.0, 629.0))
    assert centers == pytest.approx([623.45, 624.95, 626.45, 627.95])
    # With ±0.75s per burst (BURST_SEC=1.5), coverage spans 622.7s..628.7s continuously.


def test_no_timestamp_fallback_verifies_recent_basket(game, tmp_path, monkeypatch):
    from app.scoring_evidence import FramePeriod

    video = FramePeriod.open(game["path"], game["yt_offset"], None)
    recent_make = round((109.5 - video.offset) * video.fps)
    monkeypatch.setattr(pipeline, "build_zoom_grid", lambda *args: None)
    monkeypatch.setattr(
        pipeline, "_locate_play",
        lambda *args: {"include_clip": False, "possible_scoring": True},
    )

    def verify(_settings, _roster, sheets, anchor=None):
        assert any(sheet.first <= recent_make < sheet.stop for sheet in sheets)
        return {"make_frame": recent_make, "basket_points": 2}

    monkeypatch.setattr(pipeline, "_verify_bursts", verify)
    settings = Settings(
        gemini_api_key="test", gemini_scan_model="scan", gemini_audit_model="audit",
        host="localhost", port=8080, public_base_url="http://localhost",
        data_dir=tmp_path, ffmpeg_bin="ffmpeg",
    )
    candidate = pipeline._Candidate("RIGHT", score_increment=True)
    audited = pipeline._audit_candidate(
        settings, video, "P1", 110, candidate, "", set(), tmp_path,
    )
    assert audited.event["basket_points"] == 2


def test_bursts_crop_to_attacked_basket(tmp_path):
    from app.scoring_evidence import BURST_HEADER_H, BURST_TILE_H, BURST_TILE_W, FramePeriod, build_bursts

    path = tmp_path / "half.mp4"
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 10, (200, 100))
    try:
        for _ in range(30):
            frame = np.zeros((100, 200, 3), dtype=np.uint8)
            frame[:, :70] = (0, 0, 255)    # red on far LEFT (not visible on RIGHT crop)
            frame[:, 130:] = (0, 255, 0)   # green on far RIGHT (visible on RIGHT crop)
            writer.write(frame)
    finally:
        writer.release()

    video = FramePeriod.open(path, 0.0, None)
    right_sheets = build_bursts(video, (0.0, 3.0), [1.5], tmp_path / "r.jpg", lambda: None, None, "RIGHT")
    with Image.open(right_sheets[0].path) as im:
        sample = im.getpixel((BURST_TILE_W - 20, BURST_HEADER_H + BURST_TILE_H // 2))
        assert sample[1] > 180 and sample[0] < 80
    left_sheets = build_bursts(video, (0.0, 3.0), [1.5], tmp_path / "l.jpg", lambda: None, None, "LEFT")
    with Image.open(left_sheets[0].path) as im:
        sample = im.getpixel((20, BURST_HEADER_H + BURST_TILE_H // 2))
        assert sample[0] > 180 and sample[1] < 80


def test_discarded_teammate_basket_is_listed_and_bad_keyframes_do_not_fail_the_job(
    game, tmp_path, monkeypatch,
):
    def vision(settings, stage, prompt, images, *, on_attempt=None):
        if stage == "scan":
            return {"scoreboard_increments_yt_sec": [104], "notable_hustle_yt_sec": [112]}
        if "Locate the action" in prompt:
            if "around YT 112s" in prompt:
                return dict(include_clip=True, category="DEFENSA", title="Cierre", player_numbers=["7"],
                            keyframes=[
                                dict(tile_idx=3, player_number="7", x=120.5, head_y=40, feet_y=200),
                                dict(tile_idx=4, player_number="7", x=120, head_y=40),  # no feet_y
                                dict(t_sec=2.0, player_number="7", x_px=640, head_y=280, feet_y=420),
                                dict(tile_idx=12, player_number="7", x=120, head_y=40, feet_y=200),
                            ])
            return dict(include_clip=False, possible_scoring=True, release_yt_sec=102, make_yt_sec=103)
        # Untracked #4 scores: verified, but no clip for the tracked players.
        return dict(make_frame=95, basket_points=2, scorer_number="4",
                    release_frame=87, scorer_identity_frame=87)

    monkeypatch.setattr(pipeline, "_vision_generate_json", vision)
    plays, _, _, reviewed = _run(game, tmp_path)
    assert [(r.origin, r.basket_points, r.scorer_number, r.included, r.play_id) for r in reviewed] == [
        ("MARCADOR", 2, "4", False, None),
        ("JUGADA", 0, None, True, "P1_02"),
    ]
    play, = plays
    assert play.category == "DEFENSA" and len(play.keyframes) == 1


def test_pre_scoreboard_tail_is_verified_without_jumping_past_increment(game, tmp_path, monkeypatch):
    calls = []

    def vision(settings, stage, prompt, images, *, on_attempt=None):
        if stage == "scan":
            return {"scoreboard_increments_yt_sec": [110]}
        if "Locate the action" in prompt:
            calls.append("locate")
            # Simulate an early estimate that cuts off the last ~5s before the scoreboard increment at 110s.
            return dict(include_clip=False, release_yt_sec=103.0, make_yt_sec=103.5)
        calls.append(("verify", len(images)))
        if len([c for c in calls if isinstance(c, tuple)]) == 1:
            return dict(basket_points=0, search_direction="later")
        # Tail frames (~105.5..110s -> frames 113..147 at 7.5 fps) are now included inside window.
        return dict(make_frame=130, basket_points=2, release_frame=125,
                    scorer_number="7", scorer_identity_frame=125)

    monkeypatch.setattr(pipeline, "_vision_generate_json", vision)
    plays, stats, _, reviewed = _run(game, tmp_path)
    # Only ONE locate call (no jump into [110, 122] after scoreboard!) and TWO verify calls.
    assert [c if isinstance(c, str) else c[0] for c in calls] == ["locate", "verify", "verify"]
    play, = plays
    assert (play.basket_points, play.scorer_number) == (2, "7")
    assert stats[0].points == 2
    assert reviewed[0].make_frame == 130


def test_parse_rim_xy_rejects_scoreboard_and_wrong_side():
    assert pipeline._parse_rim_xy([573, 185], "RIGHT") == (573, 185)
    assert pipeline._parse_rim_xy([573, 910], "RIGHT") is None  # scoreboard at bottom
    assert pipeline._parse_rim_xy([120, 200], "RIGHT") is None  # wrong rim side
    assert pipeline._parse_rim_xy([880, 200], "LEFT") is None
    assert pipeline._parse_rim_xy([True, 200], "LEFT") is None


def test_bursts_zoom_around_rim_xy_excluding_empty_floor_and_ceiling(tmp_path):
    from app.scoring_evidence import BURST_HEADER_H, BURST_TILE_H, BURST_TILE_W, FramePeriod, build_bursts

    path = tmp_path / "gym.mp4"
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 10, (1920, 1080))
    try:
        for _ in range(30):
            frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
            frame[100:460, 700:1280] = (0, 255, 0)   # green action zone around rim (573, 185)
            frame[780:, :] = (0, 0, 255)             # red empty bottom floor / scoreboard
            writer.write(frame)
    finally:
        writer.release()

    video = FramePeriod.open(path, 0.0, None)
    sheets = build_bursts(
        video, (0.0, 3.0), [1.5], tmp_path / "roi_b.jpg", lambda: None, None,
        "RIGHT", (573, 185),
    )
    with Image.open(sheets[0].path) as im:
        center_px = im.getpixel((BURST_TILE_W // 2, BURST_HEADER_H + BURST_TILE_H // 2))
        assert center_px[1] > 180 and center_px[0] < 80  # zoomed right onto the green hoop/paint zone


def test_expanded_verify_trims_large_empty_pass1_sheet_list(tmp_path, monkeypatch):
    from app.scoring_evidence import FramePeriod, FrameSheet

    video = FramePeriod(tmp_path / "unused.mp4", 0.0, 30.0, 0.0, 40.0, 1200)
    monkeypatch.setattr(pipeline, "build_zoom_grid", lambda *args: None)
    monkeypatch.setattr(pipeline, "_locate_play", lambda *args: {"include_clip": False, "possible_scoring": True})
    batches = []

    def fake_bursts(vid, window, *_args):
        if window[0] >= 12.0:
            return [FrameSheet(tmp_path / f"p1_{i}.jpg", 360 + i * 12, 372 + i * 12) for i in range(10)]
        return [FrameSheet(tmp_path / f"p2_{i}.jpg", i * 12, 12 + i * 12) for i in range(6)]

    def fake_verify(_settings, _roster, sheets, anchor=None):
        batches.append(len(sheets))
        if len(batches) == 1:
            return {"basket_points": 0, "search_direction": "earlier"}
        return {"make_frame": 20, "basket_points": 2}

    monkeypatch.setattr(pipeline, "build_bursts", fake_bursts)
    monkeypatch.setattr(pipeline, "_verify_bursts", fake_verify)
    settings = Settings(
        gemini_api_key="test", gemini_scan_model="scan", gemini_audit_model="audit",
        host="localhost", port=8080, public_base_url="http://localhost",
        data_dir=tmp_path, ffmpeg_bin="ffmpeg",
    )
    audited = pipeline._audit_candidate(
        settings, video, "P1", 25, pipeline._Candidate("RIGHT", score_increment=True), "", set(), tmp_path,
    )
    assert batches == [10, 8]  # 10 Pass-1 sheets trimmed to 2 boundary sheets + 6 Pass-2 sheets
    assert audited.event["basket_points"] == 2
    assert {f"p1_{i}.jpg" for i in range(10)} <= set(audited.evidence_filenames)
    assert {f"p2_{i}.jpg" for i in range(6)} <= set(audited.evidence_filenames)


def test_discarded_candidate_retains_submitted_evidence(game, tmp_path, monkeypatch):
    submitted = set()

    def vision(settings, stage, prompt, images, *, on_attempt=None):
        if stage == "scan":
            return {"scoreboard_increments_yt_sec": [104]}
        submitted.update(image.name for image in images)
        if "Locate the action" in prompt:
            return {"include_clip": False}
        return {"basket_points": 0}

    monkeypatch.setattr(pipeline, "_vision_generate_json", vision)
    plays, _, _, reviewed = _run(game, tmp_path)
    row, = reviewed
    assert not plays and not row.included and row.verified
    assert set(row.evidence_filenames) == submitted
