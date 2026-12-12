"""Pydantic data models for players, analysis jobs, plays, and summaries."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class JobStage(str, Enum):
    QUEUED = "queued"
    DOWNLOADING = "downloading"
    STORYBOARDS = "storyboards"
    AUDITING = "auditing"
    RENDERING = "rendering"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class PlayerProfile(BaseModel):
    """Tracked player profile (supports single or multi-player mode)."""

    name: str = Field(..., description="Player display name, e.g. Mariano")
    number: str = Field(..., description="Jersey number without #, e.g. 31")
    team: str = Field(default="Club Atlético Norte", description="Team name")
    position: str = Field(default="Alero", description="Court position")
    uniform: str = Field(
        default="Camiseta azul con números blancos",
        description="Uniform visual description",
    )
    shoes: str = Field(
        default="Zapatillas blancas de básquet",
        description="Shoe color/model for wide-angle tracking",
    )
    socks: str = Field(default="Medias blancas a media pantorrilla")
    arrow_color: str = Field(
        default="#FFD23C",
        description="Hex color for tracking arrow & floor ring",
    )


def default_sample_player() -> PlayerProfile:
    """Return a generic sample player profile (#10)."""
    return PlayerProfile(
        name="Jugador Demo",
        number="10",
        team="Club Atlético Norte",
        position="Alero / Forward",
        uniform="Camiseta azul con números blancos",
        shoes="Zapatillas blancas de básquet",
        socks="Medias blancas a media pantorrilla",
        arrow_color="#FFD23C",
    )


class PeriodRange(BaseModel):
    """Optional YouTube timestamp range for a period played."""

    label: str = Field(..., description="Short period label, e.g. P2, P4, P5")
    start_sec: int = Field(..., ge=0, description="Start time in seconds")
    end_sec: int = Field(..., gt=0, description="End time in seconds")
    attack_direction: Literal["AUTO", "LEFT", "RIGHT"] = Field(
        default="AUTO",
        description="Basket the tracked team attacks in this period (AUTO, LEFT, or RIGHT)",
    )


class AnalyzeGameRequest(BaseModel):
    """Input payload to start a basketball game analysis job."""

    source: str = Field(..., description="HTTPS YouTube video URL, or an MP4 inside LOCAL_MEDIA_DIR")
    title: str = Field(default="Partido de Basketball", description="Game title")
    players: list[PlayerProfile] = Field(
        default_factory=lambda: [default_sample_player()],
        min_length=1,
        description="One or more players to track in this game",
    )
    periods: list[PeriodRange] = Field(
        default_factory=list,
        description="Optional period timestamp ranges; if empty, downloads full video",
    )
    team_name_on_scoreboard: str = Field(
        default="NORTE",
        description="Team label or abbreviation shown on the scoreboard",
    )
    refresh_cache: bool = Field(
        default=False,
        description="If true, delete cached YouTube video files for this game and re-download",
    )


class PlayerKeyframe(BaseModel):
    """Screen-space tracking coordinate for a player inside a clip."""

    t_sec: float = Field(..., ge=0.0, description="Seconds relative to clip start")
    player_number: str = Field(..., description="Jersey number of the tracked player")
    x_px: int = Field(
        ...,
        description="Horizontal pixel center in a 1280x720 reference frame of the full video; "
        "scaled to the rendered clip size when drawing",
    )
    head_y: int = Field(..., description="Pixel Y above player head (1280x720 reference frame)")
    feet_y: int = Field(..., description="Pixel Y at player sneakers (1280x720 reference frame)")


class PlayEvent(BaseModel):
    """Verified play event from the 2.5x zoom frame audit."""

    play_id: str
    period: str
    yt_sec: int
    yt_timestamp: str
    category: Literal["TIRO_LIBRE", "DOBLE", "TRIPLE", "ASISTENCIA", "REBOTE", "DEFENSA", "MEJORAR"]
    player_numbers: list[str]
    title: str
    coach_tip: str
    is_direct_points: int = Field(
        default=0, description="Points scored directly by a tracked player in this play"
    )
    is_assist: bool = Field(default=False, description="A tracked player delivered the assist")
    basket_points: int = Field(
        default=0, ge=0, le=3, description="Value of the made basket in the play (0 if none)"
    )
    scorer_number: str | None = Field(
        default=None, description="Jersey of the player who released the made shot"
    )
    assist_number: str | None = Field(
        default=None, description="Jersey of the player who delivered the assisting pass"
    )
    clip_start_sec: float = 0.0
    clip_duration_sec: float = 12.0
    clip_filename: str | None = None
    keyframes: list[PlayerKeyframe] = Field(default_factory=list)


class CandidateAudit(BaseModel):
    """One reviewed moment (scan candidates resolving to the same basket count once).

    Kept whether or not it became a clip, so discarded baskets (e.g. a teammate's) stay visible.
    """

    period: str
    yt_sec: int
    yt_timestamp: str
    scan_secs: list[int] = Field(default_factory=list, description="Scan seconds merged into this row")
    origin: Literal["MARCADOR", "JUGADA"] = Field(
        ..., description="MARCADOR: the team's score went up; JUGADA: a notable tracked-player moment"
    )
    verified: bool = Field(default=False, description="Frame-by-frame scoring verification ran")
    basket_points: int = Field(default=0, ge=0, le=3, description="Verified basket value, 0 if none")
    scorer_number: str | None = None
    assist_number: str | None = None
    make_frame: int | None = Field(default=None, description="Source frame where the ball goes in")
    evidence_filenames: list[str] = Field(
        default_factory=list, description="JPEG overviews and frame bursts submitted to the vision model"
    )
    included: bool = Field(default=False, description="Whether the moment became a clip")
    play_id: str | None = Field(default=None, description="play_id of the clip, when included")


class PlayerSummaryStats(BaseModel):
    """Aggregated stats for one tracked player."""

    name: str
    number: str
    points: int = 0
    assists: int = 0
    points_created: int = 0
    rebounds: int = 0
    steals_blocks: int = 0
    minutes_played: float | None = Field(
        default=None,
        description="Minutes of the analyzed periods (real video span, stoppages included); "
        "None when no periods were given, since minutes played are then unknown",
    )
    estimated_distance_m: int = Field(
        default=0, description="minutes_played x 115 m/min; 0 when minutes_played is unknown"
    )
    estimated_distance_low_m: int = Field(default=0, description="minutes_played x 112 m/min")
    estimated_distance_high_m: int = Field(default=0, description="minutes_played x 118 m/min")
    summary: str = Field(
        default="", description="Short Spanish description of the player's analyzed periods"
    )
    strengths: list[str] = Field(default_factory=list)
    improvements: list[str] = Field(default_factory=list)


class GameSummary(BaseModel):
    """Complete text/JSON summary returned by MCP and rendered on FastAPI."""

    game_id: str
    title: str
    source: str
    youtube_id: str | None = None
    periods_analyzed: list[str] = Field(default_factory=list)
    player_stats: list[PlayerSummaryStats] = Field(default_factory=list)
    plays: list[PlayEvent] = Field(default_factory=list)
    scoring_audit_notes: list[str] = Field(default_factory=list)
    candidate_audit: list[CandidateAudit] = Field(
        default_factory=list,
        description="Every reviewed basket or moment, kept or discarded",
    )
    master_video_filename: str | None = None
    preview_filename: str | None = None


class JobActivity(BaseModel):
    timestamp: datetime
    message: str


class JobState(BaseModel):
    """Persistent job status saved to disk."""

    job_id: str
    title: str
    source: str
    stage: JobStage = JobStage.QUEUED
    progress_pct: int = 0
    message: str = "En cola para iniciar análisis..."
    activity: list[JobActivity] = Field(default_factory=list)
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    error: str | None = None
    supports_resume: bool = False  # Jobs created before checkpointing can only start fresh.
    request: AnalyzeGameRequest
    summary: GameSummary | None = None
