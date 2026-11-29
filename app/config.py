"""Cross-platform configuration loaded from .env."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def resolve_ffmpeg_bin() -> str:
    """Return a working ffmpeg binary path on Windows or Linux/ARM64."""
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:  # pragma: no cover - environment fallback
        raise RuntimeError(
            "No ffmpeg binary found. Install system ffmpeg or imageio-ffmpeg."
        ) from exc


@dataclass(frozen=True)
class Settings:
    """Runtime settings for Basket Scout."""

    gemini_api_key: str
    gemini_scan_model: str
    gemini_audit_model: str
    host: str
    port: int
    public_base_url: str
    data_dir: Path
    ffmpeg_bin: str
    api_token: str = ""

    @classmethod
    def from_env(cls, env_path: Path | None = None) -> "Settings":
        """Load configuration from .env and process environment."""
        load_dotenv(env_path or (PROJECT_ROOT / ".env"), override=False)

        raw_data_dir = os.getenv("DATA_DIR", "").strip()
        data_dir = Path(raw_data_dir).expanduser() if raw_data_dir else (PROJECT_ROOT / "data")
        data_dir.mkdir(parents=True, exist_ok=True)

        port = int(os.getenv("PORT", "8080"))
        public_base_url = os.getenv("PUBLIC_BASE_URL", f"http://localhost:{port}").rstrip("/")
        legacy_model = os.getenv("GEMINI_MODEL", "").strip()

        return cls(
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            gemini_scan_model=(
                os.getenv("GEMINI_SCAN_MODEL", "").strip()
                or legacy_model
                or "gemini-3.8-flash"
            ),
            gemini_audit_model=(
                os.getenv("GEMINI_AUDIT_MODEL", "").strip()
                or legacy_model
                or "gemini-4-carbon"
            ),
            host=os.getenv("HOST", "0.0.0.0").strip(),
            port=port,
            public_base_url=public_base_url,
            data_dir=data_dir,
            ffmpeg_bin=resolve_ffmpeg_bin(),
            api_token=os.getenv("API_TOKEN", "").strip(),
        )
