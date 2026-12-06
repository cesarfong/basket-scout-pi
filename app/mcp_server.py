"""MCP Server exposing Basket Scout job submission, progress, and text summaries."""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from app.auth import require_scope
from app.config import Settings
from app.jobs import JobCapacityError, JobManager, JobSourceError
from app.media import preview_url_path
from app.models import (
    AnalyzeGameRequest,
    JobStage,
    JobState,
    PeriodRange,
    PlayerProfile,
    default_sample_player,
)


def _authorize(scope: str) -> None:
    try:
        require_scope(scope)
    except PermissionError as exc:
        raise ToolError(str(exc)) from exc


def _dashboard_link(base_url: str | None, job_id: str) -> dict[str, str]:
    return {"dashboard_url": f"{base_url}/games/{job_id}"} if base_url else {}


def create_mcp_server(job_manager: JobManager) -> MCPServer:
    """Create an MCPServer instance bound to the shared JobManager."""
    mcp = MCPServer("basket-scout")
    cfg = job_manager.settings

    @mcp.tool()
    def analyze_game(
        source: str,
        title: str = "Partido de Basketball",
        players: list[dict] | None = None,
        periods: list[dict] | None = None,
        team_name_on_scoreboard: str = "NORTE",
        refresh_cache: bool = False,
    ) -> dict:
        """Start a background basketball video analysis job.

        Args:
            source: Video source allowed by the server.
            title: Game title for the dashboard.
            players: Optional list of player dicts ({name, number, team, position, uniform, shoes, arrow_color}). Defaults to sample player #10.
            periods: Optional list of period dicts ({label, start_sec, end_sec, attack_direction?}), where attack_direction is AUTO, LEFT, or RIGHT.
            team_name_on_scoreboard: Team name shown on the scoreboard.
            refresh_cache: If true, delete cached YouTube periods and re-download.
        """
        _authorize("analyze")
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
            refresh_cache=refresh_cache,
        )
        try:
            state = job_manager.submit(req)
        except JobCapacityError as exc:
            raise ToolError(f"Capacidad de análisis agotada: {exc}") from exc
        except JobSourceError as exc:
            raise ToolError(f"Fuente de vídeo no permitida: {exc}") from exc
        return {
            "job_id": state.job_id,
            "stage": state.stage.value,
            "message": state.message,
            **_dashboard_link(cfg.web_base_url, state.job_id),
            "api_status_url": f"{cfg.public_base_url}/api/games/{state.job_id}",
        }

    @mcp.tool()
    def get_job_status(job_id: str) -> dict:
        """Check live progress of a game analysis job. Returns lightweight JSON + dashboard URL."""
        _authorize("read")
        state = job_manager.get_job(job_id)
        if not state:
            return {"error": f"No se encontró el job '{job_id}'."}

        payload: dict = {
            "job_id": state.job_id,
            "title": state.title,
            "stage": state.stage.value,
            "progress_pct": state.progress_pct,
            "message": state.message,
            **_dashboard_link(cfg.web_base_url, state.job_id),
        }
        if state.error:
            payload["error"] = state.error
        if state.stage == JobStage.COMPLETED and state.summary:
            payload["summary"] = _compact_summary_dict(state, cfg)
        return payload

    @mcp.tool()
    def get_game_summary(job_id: str) -> dict:
        """Return the full verified text/stats summary and video URLs without loading media into chat."""
        _authorize("read")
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
        return _compact_summary_dict(state, cfg)

    @mcp.tool()
    def list_games() -> list[dict]:
        """List all queued, running, and completed basketball analysis jobs."""
        _authorize("read")
        return [
            {
                "job_id": j.job_id,
                "title": j.title,
                "club": j.request.team_name_on_scoreboard,
                "players": [f"#{p.number} {p.name}" for p in j.request.players],
                "stage": j.stage.value,
                "progress_pct": j.progress_pct,
                "created_at": j.created_at,
                **_dashboard_link(cfg.web_base_url, j.job_id),
            }
            for j in job_manager.list_jobs()
        ]

    return mcp


def _compact_summary_dict(state: JobState, cfg: Settings) -> dict:
    """Serialize a completed summary with links to browser media on the configured host."""
    summary = state.summary
    assert summary is not None
    data = summary.model_dump()
    base_url = cfg.web_base_url.rstrip("/")
    if not base_url:
        return data
    job_id = state.job_id
    data.update(_dashboard_link(base_url, job_id))
    if preview := preview_url_path(cfg.data_dir, state):
        data["preview_url"] = base_url + preview
    if summary.master_video_filename:
        data["master_video_url"] = (
            f"{base_url}/media/{job_id}/{summary.master_video_filename}"
        )
    for play in data.get("plays", []):
        if play.get("clip_filename"):
            play["clip_url"] = f"{base_url}/media/{job_id}/{play['clip_filename']}"
    return data
