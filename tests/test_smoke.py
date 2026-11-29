"""Smoke tests for OS-agnostic config, FastAPI routes, dashboard HTML, and MCP tools."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import (
    AnalyzeGameRequest,
    GameSummary,
    JobStage,
    JobState,
    PlayEvent,
    PlayerSummaryStats,
    default_sample_player,
)


def _test_settings(tmp_path: Path) -> Settings:
    return Settings(
        gemini_api_key="",
        gemini_scan_model="gemini-3.8-flash",
        gemini_audit_model="gemini-4-carbon",
        host="127.0.0.1",
        port=8080,
        public_base_url="http://localhost:8080",
        data_dir=tmp_path,
        ffmpeg_bin="ffmpeg",
    )


def test_health_and_home_page(tmp_path: Path) -> None:
    app = create_app(_test_settings(tmp_path))
    with TestClient(app) as client:
        r_health = client.get("/api/health")
        assert r_health.status_code == 200
        assert r_health.json()["status"] == "ok"

        r_home = client.get("/")
        assert r_home.status_code == 200
        assert "Basket Scout" in r_home.text


def test_completed_game_dashboard_and_mcp_tools(tmp_path: Path) -> None:
    settings = _test_settings(tmp_path)
    app = create_app(settings)
    manager = app.state.job_manager

    # Seed a completed job with multi-player stats & a dummy MP4
    job_id = "demo10"
    ann_dir = tmp_path / "jobs" / job_id / "clips_annotated"
    ann_dir.mkdir(parents=True, exist_ok=True)
    (ann_dir / "P4_01_anotado.mp4").write_bytes(b"fake-mp4-bytes")

    req = AnalyzeGameRequest(
        source="https://www.youtube.com/watch?v=demo1234567",
        title="Club Atlético Norte vs Club Sur",
        players=[default_sample_player()],
    )
    summary = GameSummary(
        game_id=job_id,
        title=req.title,
        source=req.source,
        youtube_id="demo1234567",
        periods_analyzed=["P2", "P4", "P5"],
        player_stats=[
            PlayerSummaryStats(
                name="Jugador Demo",
                number="10",
                points=2,
                assists=6,
                points_created=12,
                rebounds=3,
                estimated_distance_m=3450,
            )
        ],
        plays=[
            PlayEvent(
                play_id="P4_01",
                period="P4",
                yt_sec=1968,
                yt_timestamp="32:48",
                category="DOBLE",
                player_numbers=["10"],
                title="Coast-to-coast de Jugador #10",
                coach_tip="Mantener la cabeza arriba al atacar el aro.",
                is_direct_points=2,
                clip_filename="P4_01_anotado.mp4",
            )
        ],
        master_video_filename="P4_01_anotado.mp4",
    )
    manager.save_job(
        JobState(
            job_id=job_id,
            title=req.title,
            source=req.source,
            stage=JobStage.COMPLETED,
            progress_pct=100,
            message="Completado",
            request=req,
            summary=summary,
        )
    )

    with TestClient(app) as client:
        r_home = client.get("/")
        assert r_home.status_code == 200
        assert "#10 Jugador Demo" in r_home.text
        assert "NORTE" in r_home.text

        r_dash = client.get(f"/games/{job_id}")
        assert r_dash.status_code == 200
        assert "Coast-to-coast de Jugador #10" in r_dash.text

        r_media = client.get(f"/media/{job_id}/P4_01_anotado.mp4")
        assert r_media.status_code == 200
        assert r_media.content == b"fake-mp4-bytes"

        # Verify MCP tool handlers directly
        mcp = app.state.mcp
        tools = {t.name: t for t in mcp._tool_manager.list_tools()}
        assert {"analyze_game", "get_job_status", "get_game_summary", "list_games"} <= set(tools)
