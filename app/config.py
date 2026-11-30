"""Cross-platform configuration loaded from .env."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def credentials_path() -> Path:
    return Path(os.getenv("CREDENTIALS_FILE") or (PROJECT_ROOT / "data" / "credentials.sqlite3")).expanduser()


def _base_url(value: str, *, local_http: bool = False) -> str:
    url = urlsplit(value)
    if (not url.hostname or url.username is not None or url.password is not None
            or url.query or url.fragment or not (
                url.scheme == "https" or local_http and url.scheme == "http" and
                url.hostname in ("localhost", "127.0.0.1", "::1"))):
        raise ValueError("Configure an HTTPS base URL without credentials, query or fragment")
    return value.rstrip("/")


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
    credentials_file: Path = PROJECT_ROOT / "data" / "credentials.sqlite3"
    web_base_url: str = ""
    local_media_dir: Path | None = None
    vision_provider: str = "gemini"
    kimi_api_key: str = ""
    kimi_base_url: str = "https://api.moonshot.ai/v1"
    kimi_scan_model: str = "kimi-k2.5"
    kimi_audit_model: str = "kimi-k2.5"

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
            host=os.getenv("HOST", "127.0.0.1").strip(),
            port=port,
            public_base_url=_base_url(public_base_url, local_http=True),
            web_base_url=_base_url(web) if (web := os.getenv("WEB_BASE_URL", "").strip()) else "",
            credentials_file=credentials_path(),
            local_media_dir=Path(media).expanduser().resolve() if (media := os.getenv("LOCAL_MEDIA_DIR", "").strip()) else None,
            data_dir=data_dir,
            ffmpeg_bin=resolve_ffmpeg_bin(),
            vision_provider=(os.getenv("VISION_PROVIDER", "gemini").strip().lower() or "gemini"),
            kimi_api_key=os.getenv("KIMI_API_KEY", "").strip(),
            kimi_base_url=(
                os.getenv("KIMI_BASE_URL", "https://api.moonshot.ai/v1").strip().rstrip("/")
                or "https://api.moonshot.ai/v1"
            ),
            kimi_scan_model=(os.getenv("KIMI_SCAN_MODEL", "kimi-k2.5").strip() or "kimi-k2.5"),
            kimi_audit_model=(os.getenv("KIMI_AUDIT_MODEL", "kimi-k2.5").strip() or "kimi-k2.5"),
        )
