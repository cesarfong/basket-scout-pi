"""MCP Server exposing Basket Scout job submission, progress, and text summaries."""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer

from app.jobs import JobManager
from app.models import (
    AnalyzeGameRequest,
    JobStage,
    PeriodRange,
    PlayerProfile,
    default_sample_player,
)


def create_mcp_server(job_manager: JobManager) -> MCPServer:
    """Create an MCPServer instance bound to the shared JobManager."""
    mcp = MCPServer("basket-scout")

    @mcp.tool()
    def analyze_game(
        source: str,
        title: str = "Partido de Basketball",
        players: list[dict] | None = None,
        periods: list[dict] | None = None,
        team_name_on_scoreboard: str = "NORTE",
    ) -> dict:
        """Start a background basketball video analysis job.

        Args:
            source: YouTube URL or local MP4 path on the server.
            title: Game title for the dashboard.
            players: Optional list of player dicts ({name, number, team, position, uniform, shoes, arrow_color}). Defaults to sample player #10.
            periods: Optional list of period dicts ({label, start_sec, end_sec}).
            team_name_on_scoreboard: Team name shown on the scoreboard.
        """
        parsed_players = (
            [PlayerProfile.model_validate(p) for p in players]
            if players
            else [default_sample_player()]
        )
        parsed_periods = (
            [PeriodRange.model_validate(p) for p in periods] if periods else []
        )
        req = AnalyzeGameRequest(
            source=source,
            title=title,
            players=parsed_players,
            periods=parsed_periods,
            team_name_on_scoreboard=team_name_on_scoreboard,
        )
        state = job_manager.submit(req)
        base = job_manager.settings.public_base_url
        return {
            "job_id": state.job_id,
            "stage": state.stage.value,
            "message": state.message,
            "dashboard_url": f"{base}/games/{state.job_id}",
            "api_status_url": f"{base}/api/games/{state.job_id}",
        }

    @mcp.tool()
    def get_job_status(job_id: str) -> dict:
        """Check live progress of a game analysis job. Returns lightweight JSON + dashboard URL."""
        state = job_manager.get_job(job_id)
        if not state:
            return {"error": f"No se encontró el job '{job_id}'."}

        base = job_manager.settings.public_base_url
        payload: dict = {
            "job_id": state.job_id,
            "title": state.title,
            "stage": state.stage.value,
            "progress_pct": state.progress_pct,
            "message": state.message,
            "dashboard_url": f"{base}/games/{state.job_id}",
        }
        if state.error:
            payload["error"] = state.error
        if state.stage == JobStage.COMPLETED and state.summary:
            payload["summary"] = _compact_summary_dict(state.summary, base, state.job_id)
        return payload

    @mcp.tool()
    def get_game_summary(job_id: str) -> dict:
        """Return the full verified text/stats summary and video URLs without loading media into chat."""
        state = job_manager.get_job(job_id)
        if not state:
            return {"error": f"No se encontró el job '{job_id}'."}
        if not state.summary:
            return {
                "job_id": state.job_id,
                "stage": state.stage.value,
                "progress_pct": state.progress_pct,
                "message": state.message,
            }
        return _compact_summary_dict(
            state.summary, job_manager.settings.public_base_url, state.job_id
        )

    @mcp.tool()
    def list_games() -> list[dict]:
        """List all queued, running, and completed basketball analysis jobs."""
        base = job_manager.settings.public_base_url
        return [
            {
                "job_id": j.job_id,
                "title": j.title,
                "club": j.request.team_name_on_scoreboard,
                "players": [f"#{p.number} {p.name}" for p in j.request.players],
                "stage": j.stage.value,
                "progress_pct": j.progress_pct,
                "created_at": j.created_at,
                "dashboard_url": f"{base}/games/{j.job_id}",
            }
            for j in job_manager.list_jobs()
        ]

    return mcp


def _compact_summary_dict(summary, base_url: str, job_id: str) -> dict:
    """Serialize summary with direct FastAPI video URLs for browser playback."""
    data = summary.model_dump()
    data["dashboard_url"] = f"{base_url}/games/{job_id}"
    if summary.master_video_filename:
        data["master_video_url"] = (
            f"{base_url}/media/{job_id}/{summary.master_video_filename}"
        )
    for play in data.get("plays", []):
        if play.get("clip_filename"):
            play["clip_url"] = f"{base_url}/media/{job_id}/{play['clip_filename']}"
    return data
