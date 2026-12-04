"""Per-player period summary: written by the model, grounded in verified plays only."""

from __future__ import annotations

from pathlib import Path

import pytest

from app import pipeline
from app.models import AnalyzeGameRequest, PeriodRange, PlayEvent, PlayerProfile


def _play(play_id: str, **kw) -> PlayEvent:
    base = dict(play_id=play_id, period="P2", yt_sec=100, yt_timestamp="01:40", category="DOBLE",
                player_numbers=[], title="t", coach_tip="c")
    return PlayEvent(**{**base, **kw})


def _setup(tmp_path: Path):
    request = AnalyzeGameRequest(
        source="game.mp4", team_name_on_scoreboard="REGATAS",
        players=[PlayerProfile(name="Ana", number="31"), PlayerProfile(name="Bea", number="7")],
        periods=[PeriodRange(label="P2", start_sec=600, end_sec=1200),
                 PeriodRange(label="P4", start_sec=1800, end_sec=2310)],
    )
    videos = [{"label": "P2", "path": tmp_path / "missing2.mp4", "yt_offset": 600.0},
              {"label": "P4", "path": tmp_path / "missing4.mp4", "yt_offset": 1800.0}]
    plays = [
        _play("P2_01", category="DOBLE", player_numbers=["31"], scorer_number="31",
              basket_points=2, is_direct_points=2, title="Bandeja tras corte"),
        _play("P2_03", category="MEJORAR", player_numbers=["31"], title="Tiro forzado",
              coach_tip="Buscar el pase extra"),
        _play("P4_02", category="REBOTE", player_numbers=["10"]),  # untracked player only
    ]
    stats = pipeline.compute_player_stats(request.players, plays, 18.5)
    return request, videos, plays, stats


def test_summary_is_grounded_in_each_players_verified_plays(tmp_path, monkeypatch) -> None:
    request, videos, plays, stats = _setup(tmp_path)
    calls = []

    def vision(settings, stage, prompt, images):
        calls.append((stage, prompt, images))
        return {"players": [
            {"number": "#31",
             "summary": "Ana fue la referencia ofensiva en P2 y P4: atacó el aro con decisión.",
             "strengths": [
                 {"text": "Ataca el aro tras cortes sin balón.", "play_ids": ["P2_01"]},
                 {"text": "Sin respaldo.", "play_ids": []},
                 {"text": "Jugada ajena.", "play_ids": ["P4_02"]},
                 {"text": "Id inexistente.", "play_ids": ["P9_99"]},
                 {"text": "x" * 161, "play_ids": ["P2_01"]},
                 {"text": "Id mal formado.", "play_ids": [{"id": "P2_01"}]},
                 {"text": "Lista anidada.", "play_ids": [["P2_01"]]},
                 {"text": "Lee bien los espacios.", "play_ids": ["P2_01", "P2_03"]},
             ],
             "improvements": [{"text": "Buscar el pase extra antes de forzar.", "play_ids": ["P2_03"]}]},
            # No verified plays for #7: nothing to describe without inventing.
            {"number": "7", "summary": "Bea jugó muy bien.",
             "strengths": [{"text": "Gran defensa.", "play_ids": ["P2_01"]}]},
            {"number": "99", "summary": "Untracked."},
        ]}

    monkeypatch.setattr(pipeline, "_vision_generate_json", vision)
    notes = pipeline.summarize_players(object(), request, videos, plays, stats)

    assert notes == []
    (stage, prompt, images), = calls
    assert (stage, images) == ("audit", [])
    assert "P2 (10.0 min), P4 (8.5 min)" in prompt and "REGATAS" in prompt
    assert "id P2_01 | período P2 | DOBLE | anotó 2 pts | Bandeja tras corte" in prompt
    assert "P4_02" not in prompt  # plays without tracked players are not evidence
    ana, bea = stats
    assert ana.summary.startswith("Ana fue la referencia ofensiva")
    assert ana.strengths == ["Ataca el aro tras cortes sin balón.", "Lee bien los espacios."]
    assert ana.improvements == ["Buscar el pase extra antes de forzar."]
    assert (bea.summary, bea.strengths, bea.improvements) == ("", [], [])


@pytest.mark.parametrize("failure", [RuntimeError("timeout"), {"players": "nope"}, ["bad"]])
def test_failed_summary_leaves_a_note_and_keeps_the_analysis(tmp_path, monkeypatch, failure) -> None:
    request, videos, plays, stats = _setup(tmp_path)

    def vision(*args):
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr(pipeline, "_vision_generate_json", vision)
    notes = pipeline.summarize_players(object(), request, videos, plays, stats)
    assert len(notes) == 1 and notes[0].startswith("No se pudo redactar el resumen por jugador")
    assert all((s.summary, s.strengths, s.improvements) == ("", [], []) for s in stats)


def test_cancellation_is_not_swallowed(tmp_path, monkeypatch) -> None:
    class Cancelled(Exception):
        pass

    request, videos, plays, stats = _setup(tmp_path)

    def vision(*args):
        raise Cancelled()

    monkeypatch.setattr(pipeline, "_vision_generate_json", vision)
    with pytest.raises(Cancelled):
        pipeline.summarize_players(object(), request, videos, plays, stats)


def test_no_verified_plays_means_no_call(tmp_path, monkeypatch) -> None:
    request, videos, _, stats = _setup(tmp_path)
    monkeypatch.setattr(pipeline, "_vision_generate_json", lambda *a: pytest.fail("no call expected"))
    assert pipeline.summarize_players(object(), request, videos, [_play("P2_09")], stats) == []
