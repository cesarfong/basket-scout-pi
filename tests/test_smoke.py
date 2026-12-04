"""Smoke tests for OS-agnostic config, FastAPI routes, dashboard HTML, and MCP tools."""

from __future__ import annotations

import re
from contextlib import contextmanager
from pathlib import Path

from fastapi.testclient import TestClient

from app import version
from app.auth import Credentials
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
    credentials_file = tmp_path / "auth.sqlite3"
    Credentials.create(credentials_file)
    return Settings(
        gemini_api_key="",
        gemini_scan_model="gemini-3.8-flash",
        gemini_audit_model="gemini-4-carbon",
        host="127.0.0.1",
        port=8080,
        public_base_url="https://scout.example.ts.net",
        web_base_url="https://scout.example.ts.net",
        credentials_file=credentials_file,
        data_dir=tmp_path,
        ffmpeg_bin="ffmpeg",
    )


@contextmanager
def _client(app, **kwargs):
    settings = app.state.settings
    registry = Credentials(settings.credentials_file)
    token = registry.issue("machine", "bearer", {"read", "analyze", "manage"})
    with TestClient(app, base_url=settings.web_base_url or "https://scout.example.ts.net",
                    headers={"Authorization": f"Bearer {token}"}, **kwargs) as client:
        if settings.web_base_url:
            secret = registry.issue("coach", "web", {"read", "analyze", "manage"})
            form = client.get("/login")
            csrf = re.search(r'name="csrf" value="([^"]+)"', form.text).group(1)
            login = client.post("/login", headers={"Origin": settings.web_base_url},
                                data={"secret": secret, "csrf": csrf}, follow_redirects=False)
            assert login.status_code == 303
        yield client


def test_health_and_home_page(tmp_path: Path, monkeypatch) -> None:
    commit = "0123456789abcdef0123456789abcdef01234567"
    git_output = {
        ("rev-parse", "HEAD"): commit,
        ("status", "--porcelain", "--untracked-files=no"): " M app/main.py",
    }
    monkeypatch.setattr(version, "_git", lambda *args: git_output[args])

    app = create_app(_test_settings(tmp_path))
    with _client(app) as client:
        r_health = client.get("/api/health")
        assert r_health.status_code == 200
        health = r_health.json()
        assert health["status"] == "ok"
        assert health["commit"] == commit
        assert health["commit_short"] == commit[:7]
        assert health["dirty"] is True
        assert health["started_at"]

        r_home = client.get("/")
        assert r_home.status_code == 200
        assert "Basket Scout" in r_home.text


def _seed_job(manager, job_id: str, stage: JobStage) -> None:
    req = AnalyzeGameRequest(source="game.mp4", title="Partido de prueba")
    manager.save_job(
        JobState(job_id=job_id, title=req.title, source=req.source, stage=stage, request=req)
    )


def test_cancel_and_delete_games_from_the_list(tmp_path: Path) -> None:
    app = create_app(_test_settings(tmp_path))
    manager = app.state.job_manager
    _seed_job(manager, "stuck01", JobStage.AUDITING)

    with _client(app) as client:
        assert 'data-cancel="stuck01"' in client.get("/").text
        # An analysis in progress must be cancelled before its files are removed.
        assert client.delete("/api/games/stuck01").status_code == 409

        assert client.post("/api/games/stuck01/cancel").json()["stage"] == "cancelled"
        home = client.get("/").text
        assert 'data-delete="stuck01"' in home and "CANCELADO" in home

        assert client.delete("/api/games/stuck01").status_code == 200
        assert not (tmp_path / "jobs" / "stuck01").exists()
        assert client.delete("/api/games/stuck01").status_code == 404
        assert client.delete("/api/games/..").status_code == 404


def test_cancelling_a_running_job_stops_the_worker(tmp_path: Path, monkeypatch) -> None:
    from app import jobs

    manager = create_app(_test_settings(tmp_path)).state.job_manager
    _seed_job(manager, "run01", JobStage.QUEUED)
    reached_end = []

    def fake_pipeline(job_id, request, settings, on_progress):
        on_progress(JobStage.DOWNLOADING, 10, "Descargando")
        manager.cancel(job_id)
        on_progress(JobStage.STORYBOARDS, 30, "Storyboards")
        reached_end.append(True)

    monkeypatch.setattr(jobs, "run_full_pipeline", fake_pipeline)
    manager._run_job("run01", manager.get_job("run01").request)

    assert not reached_end
    assert manager.get_job("run01").stage == JobStage.CANCELLED
    assert manager.delete("run01") is True


def test_mcp_endpoint_answers_at_the_advertised_public_url(tmp_path: Path) -> None:
    settings = _test_settings(tmp_path)
    settings = settings.__class__(
        **{**settings.__dict__, "public_base_url": "https://scout.example.ts.net/basket-scout",
           "web_base_url": ""}
    )
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    }
    headers = {"Accept": "application/json, text/event-stream"}

    with _client(create_app(settings), follow_redirects=False) as client:
        for host in ("scout.example.ts.net:443", "scout.example.ts.net", "localhost:8080"):
            r = client.post("/mcp", json=init, headers={**headers, "Host": host})
            assert r.status_code == 200, host
            assert '"serverInfo"' in r.text
        r_other = client.post("/mcp", json=init, headers={**headers, "Host": "evil.example"})
        assert r_other.status_code == 421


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

    with _client(app) as client:
        r_home = client.get("/")
        assert r_home.status_code == 200
        assert "#10 Jugador Demo" in r_home.text
        assert "NORTE" in r_home.text

        r_dash = client.get(f"/games/{job_id}")
        assert r_dash.status_code == 200
        assert "Coast-to-coast de Jugador #10" in r_dash.text

        # Re-analysis reopens the form with this game's stored request.
        assert f'href="/?from={job_id}"' in r_dash.text
        r_prefill = client.get(f"/?from={job_id}")
        assert '"prefill": {"source": "https://www.youtube.com/watch?v=demo1234567"' in r_prefill.text
        assert '"prefill": null' in client.get("/?from=missing").text

        r_media = client.get(f"/media/{job_id}/P4_01_anotado.mp4")
        assert r_media.status_code == 200
        assert r_media.content == b"fake-mp4-bytes"

        # Verify MCP tool handlers directly
        mcp = app.state.mcp
        tools = {t.name: t for t in mcp._tool_manager.list_tools()}
        assert {"analyze_game", "get_job_status", "get_game_summary", "list_games"} <= set(tools)

        # Verify live HTTP /mcp endpoint works with external Tailscale Host header
        r_mcp = client.post(
            "/mcp",
            headers={
                "Host": "scout.example.ts.net",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "test-client", "version": "1.0"},
                },
            },
        )
        assert r_mcp.status_code == 200
        assert "basket-scout" in r_mcp.text


def test_build_info_without_git(monkeypatch) -> None:
    from app import version

    monkeypatch.setattr(version, "_git", lambda *args: None)
    info = version.read_build_info()
    assert info["commit"] is None
    assert info["commit_short"] is None
    assert info["dirty"] is None
    assert info["started_at"]
