"""OS-agnostic basketball vision, download, audit, and annotation pipeline."""

from __future__ import annotations

import base64
import json
import math
import ntpath
import os
import re
import stat
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Callable
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx

if TYPE_CHECKING:
    from PIL import ImageFont

from app.config import PROJECT_ROOT, Settings
from app.models import (
    AnalyzeGameRequest,
    CandidateAudit,
    GameSummary,
    JobStage,
    PeriodRange,
    PlayEvent,
    PlayerKeyframe,
    PlayerProfile,
    PlayerSummaryStats,
)

ProgressCallback = Callable[[JobStage, int, str], None]
_cancel_check: ContextVar[Callable[[], None]] = ContextVar("cancel_check", default=lambda: None)


@contextmanager
def cancellation_scope(check: Callable[[], None]):
    token = _cancel_check.set(check)
    try:
        yield
    finally:
        _cancel_check.reset(token)


def _ffmpeg(cmd: list[str]) -> None:
    check = _cancel_check.get()
    check()
    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL) as proc:
        try:
            while True:
                check()
                try:
                    code = proc.wait(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if proc.poll() is None:
                proc.kill()
        if code:
            raise subprocess.CalledProcessError(code, cmd)


class JobSourceError(ValueError):
    """The source is neither an approved YouTube video nor an allowed local MP4."""


def extract_youtube_id(source: str) -> str | None:
    """Extract a YouTube video ID from standard watch, short, or live URLs."""
    if "\\" in source or any(ord(c) < 33 or ord(c) == 127 for c in source):
        return None
    try:
        parsed = urlsplit(source)
    except ValueError:
        return None
    if parsed.scheme != "https":
        return None
    host = parsed.netloc.lower().removesuffix(":443")
    video_id = None
    if host == "youtu.be":
        video_id = parsed.path.removeprefix("/").removesuffix("/")
    elif host in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
        if parsed.path == "/watch":
            ids = parse_qs(parsed.query, keep_blank_values=True).get("v", [])
            if len(ids) == 1:
                video_id = ids[0]
        elif match := re.fullmatch(r"/(?:live|shorts|embed)/([^/]+)/?", parsed.path):
            video_id = match[1]
    return video_id if video_id and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id) else None


def _reserved_name(name: str) -> bool:
    if hasattr(ntpath, "isreserved"):
        return ntpath.isreserved(name)
    return PureWindowsPath(name).is_reserved()  # Python 3.10–3.12


def validate_source(source: str, settings: Settings) -> str | Path:
    """Return only a canonical watch URL or a regular MP4 below the dedicated root."""
    if video_id := extract_youtube_id(source):
        return f"https://www.youtube.com/watch?v={video_id}"
    invalid = JobSourceError("Se requiere una URL HTTPS de YouTube o un MP4 en LOCAL_MEDIA_DIR.")
    if not settings.local_media_dir or not source or source.replace("/", "\\").startswith("\\\\"):
        raise invalid
    name = Path(source)
    if (name.suffix.lower() != ".mp4" or ".." in name.parts or
            ":" in source[len(name.drive):] or any(ord(c) < 32 for c in source)):
        raise invalid
    try:
        root = settings.local_media_dir.resolve(strict=True)
        if (root != settings.local_media_dir.absolute() or not root.is_dir() or
                str(root).startswith("\\\\") or
                any(p.resolve().is_relative_to(root) for p in (
                    PROJECT_ROOT, Path.home(), settings.data_dir, settings.credentials_file
                )) or root.is_relative_to((settings.data_dir / "jobs").resolve())):
            raise invalid
        if os.name == "nt" and (name.drive and not name.is_absolute() or
                                  any(_reserved_name(p) for p in name.parts)):
            raise invalid
        candidate = root / name
        if not candidate.is_relative_to(root):
            raise invalid
        path = candidate.resolve(strict=True)
        if not path.is_relative_to(root) or path.suffix.lower() != ".mp4" or not path.is_file():
            raise invalid
        return path
    except (OSError, RuntimeError, ValueError):
        raise invalid from None


def validate_request_source(request: AnalyzeGameRequest, settings: Settings) -> str | Path:
    # Labels become filenames in multiple pipeline stages (including ffmpeg concat lists).
    for period in request.periods:
        if (not re.fullmatch(r"[\w -]{1,64}", period.label) or not period.label.strip()
                or _reserved_name(period.label)):
            raise JobSourceError("Etiqueta de período no válida.")
    return validate_source(request.source, settings)


def _opened_path(fd: int) -> Path:
    """Identify the file actually opened, even if a directory entry was replaced."""
    if os.name != "nt":
        return Path(os.readlink(f"/proc/self/fd/{fd}"))
    import ctypes
    import msvcrt
    from ctypes import wintypes

    final_name = ctypes.windll.kernel32.GetFinalPathNameByHandleW
    buffer = ctypes.create_unicode_buffer(32768)
    size = final_name(wintypes.HANDLE(msvcrt.get_osfhandle(fd)), buffer, len(buffer), 0)
    if not 0 < size < len(buffer):
        raise OSError("Cannot identify opened media")
    return Path(buffer.value.removeprefix("\\\\?\\"))


def _copy_input(source: Path, destination: Path) -> None:
    # Never hand the caller-controlled path to a decoder that may reopen it later.
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(source, flags)
    except OSError:
        raise JobSourceError("No se pudo abrir el MP4 autorizado.") from None
    with os.fdopen(fd, "rb") as media:
        try:
            if _opened_path(fd) != source or not stat.S_ISREG(os.fstat(fd).st_mode):
                raise JobSourceError("La fuente local cambió antes de su lectura.")
        except OSError:
            raise JobSourceError("No se pudo verificar el MP4 autorizado.") from None
        with destination.open("xb") as snapshot:
            while chunk := media.read(1024 * 1024):
                _cancel_check.get()()
                snapshot.write(chunk)


def format_mmss(total_sec: int | float) -> str:
    """Format seconds as MM:SS."""
    sec = max(0, int(round(total_sec)))
    return f"{sec // 60:02d}:{sec % 60:02d}"


def load_cross_platform_font(size: int, bold: bool = True) -> "ImageFont.ImageFont":
    """Load a TrueType font across Windows and Linux/Raspberry Pi OS."""
    from PIL import ImageFont

    candidates = (
        [
            "C:/Windows/Fonts/arialbd.ttf",
            "C:/Windows/Fonts/segoeui.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        ]
        if bold
        else [
            "C:/Windows/Fonts/arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        ]
    )
    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default()


def hex_to_bgr(hex_color: str) -> tuple[int, int, int]:
    """Convert '#RRGGBB' to OpenCV (B, G, R)."""
    clean = hex_color.lstrip("#")
    if len(clean) != 6:
        return (60, 210, 255)
    r, g, b = int(clean[0:2], 16), int(clean[2:4], 16), int(clean[4:6], 16)
    return (b, g, r)


def _cdn_get(url: str) -> httpx.Response:
    check = _cancel_check.get()

    def validate(request: httpx.Request) -> None:
        check()
        target = request.url
        if (target.scheme != "https" or not target.host.endswith(".googlevideo.com") or
                target.port not in (None, 443) or target.userinfo):
            raise JobSourceError("El origen del stream no pertenece al CDN de YouTube.")

    # Validate every outgoing request, including redirects, before connecting.
    with httpx.Client(timeout=30, follow_redirects=True, max_redirects=5,
                      event_hooks={"request": [validate]}) as client:
        response = client.get(url)
        response.raise_for_status()
        return response


def parse_m3u8(m3u8_url: str) -> list[tuple[float, str]]:
    """Parse an HLS media playlist into (duration_sec, segment_url) tuples."""
    resp = _cdn_get(m3u8_url)
    segments: list[tuple[float, str]] = []
    cur_dur = 0.0
    for line in resp.text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            cur_dur = float(line.split(":", 1)[1].split(",", 1)[0])
        elif line and not line.startswith("#"):
            segments.append((cur_dur, urljoin(str(resp.url), line)))
    return segments


def _download_segments(
    segments: list[tuple[float, str]],
    start_sec: int,
    end_sec: int,
    out_ts: Path,
) -> float:
    """Download HLS segments covering [start_sec, end_sec] in parallel."""
    selected: list[tuple[int, str]] = []
    acc = 0.0
    first_offset: float | None = None
    for idx, (dur, url) in enumerate(segments):
        seg_start = acc
        seg_end = acc + dur
        acc = seg_end
        if seg_end >= start_sec and seg_start <= end_sec:
            if first_offset is None:
                first_offset = seg_start
            selected.append((idx, url))

    if not selected or first_offset is None:
        raise RuntimeError(f"No HLS segments matched {start_sec}s..{end_sec}s")

    check = _cancel_check.get()

    def fetch(item: tuple[int, str]) -> tuple[int, bytes]:
        idx, url = item
        with cancellation_scope(check):
            check()
            return idx, _cdn_get(url).content

    with ThreadPoolExecutor(max_workers=24) as pool, out_ts.open("wb") as fh:
        for _, chunk in pool.map(fetch, selected):
            check()
            fh.write(chunk)
    return first_offset


_AUDIO_POLICY = "original-first-234"
_VIDEO_POLICY = "prefer-hls-1080p"


def _read_cached_offset(mp4_path: Path) -> float | None:
    if not mp4_path.is_file() or mp4_path.stat().st_size <= 1_000_000:
        return None
    meta_path = mp4_path.with_suffix(".json")
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(data, dict) or data.get("audio_policy") != _AUDIO_POLICY
            or data.get("video_policy") != _VIDEO_POLICY):
        return None
    offset = data.get("yt_offset")
    if isinstance(offset, bool) or not isinstance(offset, (int, float)):
        return None
    offset_f = float(offset)
    return offset_f if math.isfinite(offset_f) and offset_f >= 0 else None


def _write_cached_offset(mp4_path: Path, offset: float, height: int) -> None:
    meta_path = mp4_path.with_suffix(".json")
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=mp4_path.parent,
        suffix=".json",
        delete=False,
    ) as tmp:
        pending_meta = Path(tmp.name)
        json.dump({"yt_offset": offset, "audio_policy": _AUDIO_POLICY,
                   "video_policy": _VIDEO_POLICY, "height": height}, tmp)
    try:
        pending_meta.replace(meta_path)
    finally:
        pending_meta.unlink(missing_ok=True)


def _pick_hls_video(formats: list[dict]) -> dict:
    for height in (1080, 720):
        for fmt in formats:
            if (fmt.get("height") == height and fmt.get("protocol") in {"m3u8", "m3u8_native"}
                    and fmt.get("url") and not fmt.get("has_drm") and fmt.get("vcodec") != "none"):
                return fmt
    raise RuntimeError("No se encontró un stream de video HLS de YouTube en 1080p ni en 720p.")


def _pick_original_hls_audio(formats: list[dict]) -> dict | None:
    """Select the original-language HLS audio stream (avoiding YouTube auto-dubbed tracks)."""
    hls_audio = [
        f
        for f in formats
        if f.get("url") and str(f.get("format_id", "")).startswith(("234", "233"))
    ]
    if not hls_audio:
        return None
    hls_audio.sort(key=lambda f: not str(f["format_id"]).startswith("234"))
    for f in hls_audio:
        note = str(f.get("format_note", "")).lower()
        if "original" in note and "dubbed" not in note:
            return f
    for f in hls_audio:
        note = str(f.get("format_note", "")).lower()
        if "dubbed" not in note:
            return f
    return hls_audio[0]


def prepare_period_videos(
    request: AnalyzeGameRequest,
    job_dir: Path,
    settings: Settings,
    on_progress: ProgressCallback,
) -> list[dict]:
    """Download or slice period MP4 files in an OS-agnostic way."""
    dl_dir = job_dir / "downloads"
    dl_dir.mkdir(parents=True, exist_ok=True)
    source = validate_request_source(request, settings)
    ffmpeg_bin = settings.ffmpeg_bin

    periods = request.periods or [PeriodRange(label="FULL", start_sec=0, end_sec=7200)]
    outputs: list[dict] = []

    if isinstance(source, Path):
        on_progress(JobStage.DOWNLOADING, 15, f"Procesando archivo local: {source.name}")
        snapshot = job_dir / "input.mp4"
        try:
            _copy_input(source, snapshot)
            for idx, p in enumerate(periods, start=1):
                out_mp4 = dl_dir / f"{p.label}.mp4"
                cmd = [ffmpeg_bin, "-y", "-protocol_whitelist", "file", "-f", "mov"]
                if request.periods:
                    cmd.extend(["-ss", str(p.start_sec), "-to", str(p.end_sec)])
                cmd.extend(["-i", str(snapshot), "-map", "0:v:0", "-map", "0:a:0?",
                            "-c", "copy", str(out_mp4)])
                _ffmpeg(cmd)
                outputs.append({"label": p.label, "path": out_mp4, "yt_offset": float(p.start_sec)})
                pct = 10 + int(15 * idx / len(periods))
                on_progress(JobStage.DOWNLOADING, pct, f"Preparado período {p.label}")
        finally:
            snapshot.unlink(missing_ok=True)
        return outputs

    yt_id = extract_youtube_id(source) or "youtube"
    cache_dir = job_dir.parent.parent / "cache" / "youtube" / yt_id
    cache_dir.mkdir(parents=True, exist_ok=True)

    if request.refresh_cache:
        for p in periods:
            for stale in (
                dl_dir / f"{p.label}_{p.start_sec}_{p.end_sec}.mp4",
                cache_dir / f"{p.start_sec}_{p.end_sec}.mp4",
            ):
                stale.unlink(missing_ok=True)
                stale.with_suffix(".json").unlink(missing_ok=True)

    # If every requested period is already cached from an earlier job, skip YouTube completely.
    cached_outputs: list[dict] = []
    for p in periods:
        local_mp4 = dl_dir / f"{p.label}_{p.start_sec}_{p.end_sec}.mp4"
        cached_mp4 = cache_dir / f"{p.start_sec}_{p.end_sec}.mp4"
        hit: tuple[Path, float] | None = None
        for candidate in (local_mp4, cached_mp4):
            cached_offset = _read_cached_offset(candidate)
            if cached_offset is not None:
                hit = (candidate, cached_offset)
                break
        if hit is None:
            cached_outputs = []
            break
        cached_outputs.append({"label": p.label, "path": hit[0], "yt_offset": hit[1]})
    if cached_outputs:
        on_progress(JobStage.DOWNLOADING, 25, "Video reutilizado desde caché local (sin re-descarga).")
        return cached_outputs

    on_progress(JobStage.DOWNLOADING, 8, "Buscando video HLS de YouTube en 1080p o 720p...")
    import yt_dlp

    ydl_opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 30}
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(source, download=False, ie_key="Youtube", process=False)

    formats = info.get("formats", [])
    v_fmt = _pick_hls_video(formats)
    a_fmt = _pick_original_hls_audio(formats)

    v_segs = parse_m3u8(v_fmt["url"])
    a_segs = parse_m3u8(a_fmt["url"]) if a_fmt else None

    for idx, p in enumerate(periods, start=1):
        out_mp4 = dl_dir / f"{p.label}_{p.start_sec}_{p.end_sec}.mp4"
        cached_mp4 = cache_dir / f"{p.start_sec}_{p.end_sec}.mp4"
        hit = None
        for candidate in (out_mp4, cached_mp4):
            cached_offset = _read_cached_offset(candidate)
            if cached_offset is not None:
                hit = (candidate, cached_offset)
                break
        if hit is not None:
            outputs.append({"label": p.label, "path": hit[0], "yt_offset": hit[1]})
            continue

        on_progress(
            JobStage.DOWNLOADING,
            10 + int(15 * (idx - 1) / len(periods)),
            f"Descargando {p.label} en {v_fmt['height']}p ({format_mmss(p.start_sec)} - {format_mmss(p.end_sec)})...",
        )
        v_ts = dl_dir / f"{p.label}_v.ts"
        a_ts = dl_dir / f"{p.label}_a.ts"
        offset = _download_segments(v_segs, p.start_sec, p.end_sec, v_ts)
        cmd = [ffmpeg_bin, "-y", "-i", str(v_ts)]
        if a_segs:
            _download_segments(a_segs, p.start_sec, p.end_sec, a_ts)
            cmd.extend(["-i", str(a_ts), "-map", "0:v:0", "-map", "1:a:0"])
        with tempfile.NamedTemporaryFile(dir=cache_dir, suffix=".mp4", delete=False) as tmp:
            pending_mp4 = Path(tmp.name)
        try:
            cmd.extend(["-c", "copy", "-movflags", "+faststart", str(pending_mp4)])
            _ffmpeg(cmd)
            pending_mp4.replace(cached_mp4)
        finally:
            pending_mp4.unlink(missing_ok=True)
        _write_cached_offset(cached_mp4, offset, v_fmt["height"])
        v_ts.unlink(missing_ok=True)
        a_ts.unlink(missing_ok=True)
        outputs.append({"label": p.label, "path": cached_mp4, "yt_offset": offset})

    return outputs


def build_storyboards(
    period_videos: list[dict],
    job_dir: Path,
    on_progress: ProgressCallback,
    interval_sec: float = 3.0,
) -> dict[str, list[Path]]:
    """Build 4x5 storyboard contact sheets labeled with YT MM:SS and +MM:SS."""
    import cv2
    from PIL import Image, ImageDraw

    sb_root = job_dir / "storyboards"
    sb_root.mkdir(parents=True, exist_ok=True)
    font = load_cross_platform_font(14, bold=True)
    result: dict[str, list[Path]] = {}
    tile_w, tile_h = 480, 270

    for p_idx, pinfo in enumerate(period_videos, start=1):
        label = pinfo["label"]
        cap = cv2.VideoCapture(str(pinfo["path"]))
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        duration = total_frames / fps
        yt_offset = pinfo["yt_offset"]

        sheets: list[Path] = []
        t = 0.0
        try:
            while t < duration:
                sheet = Image.new("RGB", (4 * tile_w, 5 * tile_h), (10, 15, 28))
                filled = 0
                while filled < STORYBOARD_TILES_PER_SHEET and t < duration:
                    _cancel_check.get()()
                    cap.set(cv2.CAP_PROP_POS_FRAMES, int(t * fps))
                    ok, frame = cap.read()
                    if not ok:
                        break
                    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                    thumb = Image.fromarray(rgb).resize((tile_w, tile_h), Image.Resampling.BILINEAR)
                    draw = ImageDraw.Draw(thumb)
                    badge = f"YT {format_mmss(yt_offset + t)} | +{format_mmss(t)}"
                    draw.rectangle([4, 4, 175, 24], fill=(15, 23, 42))
                    draw.text((8, 6), badge, fill=(255, 210, 60), font=font)
                    r, c = divmod(filled, 4)
                    sheet.paste(thumb, (c * tile_w, r * tile_h))
                    filled += 1
                    t += interval_sec
                if filled:
                    out_path = sb_root / f"{label}_sheet_{len(sheets) + 1:02d}.jpg"
                    sheet.save(out_path, quality=80)
                    sheets.append(out_path)
                if filled < STORYBOARD_TILES_PER_SHEET:
                    break
        finally:
            cap.release()
        result[label] = sheets
        pct = 28 + int(14 * p_idx / len(period_videos))
        on_progress(JobStage.STORYBOARDS, pct, f"Storyboards listos para {label} ({len(sheets)} hojas)")

    return result


def _audit_window(yt_sec: int, yt_offset: float) -> tuple[float, float]:
    rel_end = max(1.0, yt_sec - yt_offset)
    return max(0.0, rel_end - 12.0), rel_end


# Zoom grid layout shown to the audit model. Keyframes come back in tile space and are
# mapped to a 1280x720 reference frame of the full video (see PlayerKeyframe).
ZOOM_COLS, ZOOM_ROWS = 4, 3
ZOOM_TILES = ZOOM_COLS * ZOOM_ROWS
ZOOM_TILE_W, ZOOM_TILE_H = 480, 270
ZOOM_CROP_FRACTION = 0.65
REF_W, REF_H = 1280, 720


@dataclass(frozen=True)
class ZoomGeometry:
    """Where the zoom-grid tiles come from in the source video, in space and time."""

    width: int
    height: int
    x0: int
    crop_w: int
    rel_start: float
    span: float

    def tile_offset_sec(self, tile_idx: int) -> float:
        """Seconds from the clip start (== rel_start) at which a tile was sampled."""
        return tile_idx * self.span / (ZOOM_TILES - 1)

    def tile_to_reference(self, x_tile: float, y_tile: float) -> tuple[float, float]:
        """Map a pixel inside a 480x270 tile to the 1280x720 reference frame."""
        x_src = self.x0 + x_tile * self.crop_w / ZOOM_TILE_W
        y_src = y_tile * self.height / ZOOM_TILE_H
        return x_src * REF_W / self.width, y_src * REF_H / self.height


def zoom_geometry(
    width: int, height: int, yt_sec: int, yt_offset: float, attack_direction: str
) -> ZoomGeometry:
    rel_start, rel_end = _audit_window(yt_sec, yt_offset)
    crop_w = int(width * ZOOM_CROP_FRACTION)
    x0 = 0 if attack_direction.upper() == "LEFT" else max(0, width - crop_w)
    return ZoomGeometry(width, height, x0, crop_w, rel_start, max(1.0, rel_end - rel_start))


def _video_size(video_path: Path) -> tuple[int, int]:
    import cv2

    cap = cv2.VideoCapture(str(video_path))
    try:
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) if cap.isOpened() else 0
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) if cap.isOpened() else 0
    finally:
        cap.release()
    # Same fallback build_zoom_grid uses when the container does not report a size.
    return (width, height) if width > 0 and height > 0 else (1280, 720)


def build_zoom_grid(
    video_path: Path,
    yt_offset: float,
    yt_sec: int,
    attack_direction: str,
    out_path: Path,
) -> Path:
    """Create a 4x3 (12s) offensive-rim sequence around a candidate play.

    Tiles are numbered 0-11 (left to right, top to bottom) so the audit model can report
    player positions as (tile_idx, x, y) inside one 480x270 tile; see ZoomGeometry.
    """
    import cv2
    from PIL import Image, ImageDraw

    cap = cv2.VideoCapture(str(video_path))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or 1280
    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or 720
    font = load_cross_platform_font(18, bold=True)

    geom = zoom_geometry(width, height, yt_sec, yt_offset, attack_direction)
    x1 = geom.x0 + geom.crop_w

    sheet = Image.new("RGB", (ZOOM_COLS * ZOOM_TILE_W, ZOOM_ROWS * ZOOM_TILE_H), (10, 15, 28))
    for i in range(ZOOM_TILES):
        _cancel_check.get()()
        t = geom.rel_start + geom.tile_offset_sec(i)
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(t * fps))
        ok, frame = cap.read()
        if not ok:
            continue
        cropped = frame[0:height, geom.x0:x1]
        rgb = cv2.cvtColor(cropped, cv2.COLOR_BGR2RGB)
        tile = Image.fromarray(rgb).resize((ZOOM_TILE_W, ZOOM_TILE_H), Image.Resampling.BICUBIC)
        draw = ImageDraw.Draw(tile)
        draw.rectangle([6, 6, 205, 32], fill=(15, 23, 42))
        draw.text((10, 9), f"{i:>2} | YT {format_mmss(yt_offset + t)}", fill=(56, 189, 248), font=font)
        r, c = divmod(i, ZOOM_COLS)
        sheet.paste(tile, (c * ZOOM_TILE_W, r * ZOOM_TILE_H))
    cap.release()
    sheet.save(out_path, quality=88)
    return out_path


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    out = float(value)
    return out if math.isfinite(out) else None


def tile_keyframes_to_clip(
    raw_keyframes: object, geom: ZoomGeometry, tracked: set[str]
) -> list[PlayerKeyframe]:
    """Convert audit keyframes given in zoom-tile space into clip time + reference pixels.

    Anything incomplete, outside the grid, or about an untracked player is dropped rather
    than replaced by a default position: no arrow is better than an arrow in the wrong place.
    """
    out: list[PlayerKeyframe] = []
    for k in raw_keyframes if isinstance(raw_keyframes, list) else []:
        if not isinstance(k, dict):
            continue
        number = _norm_jersey(k.get("player_number"))
        idx, x, head, feet = (_number(k.get(f)) for f in ("tile_idx", "x", "head_y", "feet_y"))
        if number not in tracked or None in (idx, x, head, feet):
            continue
        if (idx != int(idx) or not 0 <= idx < ZOOM_TILES or not 0 <= x <= ZOOM_TILE_W
                or not 0 <= head < feet <= ZOOM_TILE_H):
            continue
        ref_x, ref_head = geom.tile_to_reference(x, head)
        _, ref_feet = geom.tile_to_reference(x, feet)
        out.append(
            PlayerKeyframe(
                t_sec=geom.tile_offset_sec(int(idx)),
                player_number=number,
                x_px=round(ref_x),
                head_y=round(ref_head),
                feet_y=round(ref_feet),
            )
        )
    return out


def _gemini_retry_delay(retry_after: str | None, attempt: int) -> float:
    if retry_after:
        try:
            if re.fullmatch(r"[0-9]+", retry_after):
                return float(int(retry_after))
            when = parsedate_to_datetime(retry_after)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            return max(0.0, when.timestamp() - time.time())
        except (ValueError, OverflowError, OSError):
            pass
    return 2 ** attempt  # With three attempts, wait 1s then 2s.


def _gemini_generate_json(
    api_key: str,
    model: str,
    prompt: str,
    image_paths: list[Path],
) -> dict:
    """Call Gemini generateContent REST API with inline images and JSON schema."""
    _cancel_check.get()()
    parts: list[dict] = [{"text": prompt}]
    for img_path in image_paths:
        b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
        parts.append({"inlineData": {"mimeType": "image/jpeg", "data": b64}})

    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent"
    )
    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "temperature": 0.0,
            "seed": 42,
            "responseMimeType": "application/json",
        },
    }
    resp: httpx.Response | None = None
    for attempt in range(3):
        _cancel_check.get()()
        retry_after = None
        try:
            resp = httpx.post(
                url,
                json=payload,
                headers={"x-goog-api-key": api_key},
                timeout=httpx.Timeout(300.0, connect=30.0),
            )
            if resp.status_code not in {429, 500, 502, 503, 504} or attempt == 2:
                break
            retry_after = resp.headers.get("Retry-After")
        except (httpx.ReadTimeout, httpx.ConnectTimeout) as exc:
            if attempt == 2:
                raise RuntimeError(
                    f"Gemini API ({model}) tardó demasiado en responder (timeout tras 3 intentos)."
                ) from exc
        deadline = time.monotonic() + _gemini_retry_delay(retry_after, attempt)
        while (remaining := deadline - time.monotonic()) > 0:
            _cancel_check.get()()
            time.sleep(min(remaining, 0.25))
    assert resp is not None
    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        detail = resp.text[:400]
        if resp.status_code == 402:
            raise RuntimeError(
                f"Gemini API devolvió 402 Payment Required para {model}. "
                "Verifica que estés usando una API key estándar de Google AI Studio (empieza con AIza...) "
                "o que el proyecto tenga facturación/cuota activa. Detalle: " + detail
            ) from exc
        if resp.status_code == 404:
            raise RuntimeError(
                f"Gemini API devolvió 404 para el modelo {model}: no existe o fue retirado. "
                "Actualiza GEMINI_SCAN_MODEL / GEMINI_AUDIT_MODEL en tu .env con un modelo vigente "
                "(ver https://ai.google.dev/gemini-api/docs/models). Detalle: " + detail
            ) from exc
        raise RuntimeError(
            f"Error HTTP {resp.status_code} de Gemini API ({model}): {detail}"
        ) from exc
    data = resp.json()
    text = data["candidates"][0]["content"]["parts"][0]["text"]
    cleaned = re.sub(r"^```json\s*|\s*```$", "", text.strip())
    return json.loads(cleaned)


def _kimi_generate_json(
    api_key: str,
    base_url: str,
    model: str,
    prompt: str,
    image_paths: list[Path],
) -> dict:
    """Call Kimi (Moonshot AI OpenAI-compatible) chat completions API with base64 images."""
    _cancel_check.get()()
    content: list[dict] = [{"type": "text", "text": prompt}]
    for img_path in image_paths:
        b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
            }
        )

    url = f"{base_url.rstrip('/')}/chat/completions"
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "response_format": {"type": "json_object"},
    }
    resp: httpx.Response | None = None
    for attempt in range(3):
        _cancel_check.get()()
        retry_after = None
        try:
            resp = httpx.post(
                url,
                json=payload,
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=httpx.Timeout(300.0, connect=30.0),
            )
            if resp.status_code not in {429, 500, 502, 503, 504} or attempt == 2:
                break
            retry_after = resp.headers.get("Retry-After")
        except (httpx.ReadTimeout, httpx.ConnectTimeout) as exc:
            if attempt == 2:
                raise RuntimeError(
                    f"Kimi API ({model}) tardó demasiado en responder (timeout tras 3 intentos)."
                ) from exc
        deadline = time.monotonic() + _gemini_retry_delay(retry_after, attempt)
        while (remaining := deadline - time.monotonic()) > 0:
            _cancel_check.get()()
            time.sleep(min(remaining, 0.25))
    assert resp is not None
    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        detail = resp.text[:400]
        raise RuntimeError(
            f"Error HTTP {resp.status_code} de Kimi API ({model}): {detail}"
        ) from exc
    data = resp.json()
    text = data["choices"][0]["message"]["content"]
    cleaned = re.sub(r"^```json\s*|\s*```$", "", text.strip())
    return json.loads(cleaned)


def _vision_generate_json(
    settings: Settings,
    stage: str,
    prompt: str,
    image_paths: list[Path],
) -> dict:
    """Dispatch vision JSON call to Gemini or Kimi according to VISION_PROVIDER."""
    provider = (settings.vision_provider or "gemini").strip().lower()
    if provider == "kimi":
        model = settings.kimi_scan_model if stage == "scan" else settings.kimi_audit_model
        return _kimi_generate_json(
            settings.kimi_api_key, settings.kimi_base_url, model, prompt, image_paths
        )
    if provider != "gemini":
        raise RuntimeError(
            f"VISION_PROVIDER='{settings.vision_provider}' no soportado. Usa 'gemini' o 'kimi'."
        )
    model = settings.gemini_scan_model if stage == "scan" else settings.gemini_audit_model
    return _gemini_generate_json(settings.gemini_api_key, model, prompt, image_paths)


SCAN_SHEETS_PER_CALL = 2
STORYBOARD_TILES_PER_SHEET = 20


def _audit_progress_pct(period_idx: int, n_periods: int, period_fraction: float) -> int:
    """Split 45–71% across periods, reserving 72% for rendering."""
    return 45 + int(26 * (period_idx - 1 + period_fraction) / n_periods)


def _scan_period_batches(
    settings: Settings,
    request: AnalyzeGameRequest,
    label: str,
    yt_offset: float,
    sheets: list[Path],
    period_idx: int,
    n_periods: int,
    on_progress: ProgressCallback,
    interval_sec: float = 3.0,
) -> tuple[dict[int, str], list[str], set[int]]:
    """Scan every storyboard sheet of a period in batches with the scan model.

    Returns candidate YouTube seconds mapped to the rim attacked in their batch, audit
    notes, and the subset of candidate seconds that were scoreboard increments. Each
    batch keeps its own attack direction, so a full-game video that switches rims at
    halftime is still zoomed on the correct side.
    """
    sheet_span = STORYBOARD_TILES_PER_SHEET * interval_sec
    batches = [
        sheets[i : i + SCAN_SHEETS_PER_CALL] for i in range(0, len(sheets), SCAN_SHEETS_PER_CALL)
    ]
    direction_by_sec: dict[int, str] = {}
    scoreboard_secs: set[int] = set()
    spans: list[tuple[float, float, str]] = []

    for b_idx, batch in enumerate(batches):
        start = yt_offset + b_idx * SCAN_SHEETS_PER_CALL * sheet_span
        end = start + len(batch) * sheet_span
        pct = _audit_progress_pct(period_idx, n_periods, 0.5 * b_idx / len(batches))
        on_progress(
            JobStage.AUDITING,
            pct,
            f"Detectando dirección de aro y canastas en {label} "
            f"(YT {format_mmss(start)}–{format_mmss(end)})...",
        )
        roster_lines = "\n".join(
            f"- {p.name} (#{p.number}, {p.uniform}; {p.shoes}; {p.socks})"
            for p in request.players
        )
        prompt = (
            f"Analyze these basketball storyboard contact sheets for period {label}, "
            f"covering YouTube time {format_mmss(start)} to {format_mmss(end)}.\n"
            f"Team on scoreboard: {request.team_name_on_scoreboard}.\n"
            f"Tracked players:\n{roster_lines}\n"
            "Each tile is labeled with its YouTube timestamp (YT MM:SS).\n"
            "Return JSON with keys:\n"
            '  "attack_direction": "LEFT" or "RIGHT" (which rim the team attacks),\n'
            '  "scoreboard_increments_yt_sec": [every integer YouTube second when this team\'s score increases or scores a visible basket],\n'
            '  "notable_hustle_yt_sec": [up to 3 integer YouTube seconds where a tracked player drives, rebounds, steals, defends, or has a coachable moment].'
        )
        res = _vision_generate_json(settings, "scan", prompt, batch)
        direction = str(res.get("attack_direction", "RIGHT")).upper()
        if direction not in {"LEFT", "RIGHT"}:
            direction = "RIGHT"
        spans.append((start, end, direction))
        increments = list(res.get("scoreboard_increments_yt_sec", []) or [])
        hustle = list(res.get("notable_hustle_yt_sec", []) or [])
        for n, sec in enumerate(increments + hustle):
            if isinstance(sec, (int, float)) and not isinstance(sec, bool):
                direction_by_sec.setdefault(int(sec), direction)
                if n < len(increments):
                    scoreboard_secs.add(int(sec))

    if request.periods and spans:
        # A single quarter never switches rims mid-period; majority-vote removes noisy flips.
        left_count = sum(1 for _, _, d in spans if d == "LEFT")
        right_count = len(spans) - left_count
        majority = "LEFT" if left_count > right_count else "RIGHT"
        direction_by_sec = {sec: majority for sec in direction_by_sec}
        notes = [f"{label}: equipo ataca aro {majority}"]
    elif len({d for _, _, d in spans}) <= 1:
        notes = [f"{label}: equipo ataca aro {spans[0][2]}"] if spans else []
    else:
        notes = [
            f"{label} (YT {format_mmss(a)}–{format_mmss(b)}): equipo ataca aro {d}"
            for a, b, d in spans
        ]
    return direction_by_sec, notes, scoreboard_secs


def _norm_jersey(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lstrip("#").strip()
    if not text or text.lower() in {"null", "none", "unknown", "?"}:
        return None
    return text


def resolve_attribution(res: dict, tracked: set[str]) -> dict:
    """Turn a stage-2 audit response into explicit, conservative scorer/assist roles.

    Points go only to the player who released the made shot and the assist only to the
    passer. Older responses without explicit roles are attributed only when exactly one
    tracked player appears in the play; otherwise the play counts for nobody.
    """
    numbers: list[str] = []
    for raw in res.get("player_numbers", []) or []:
        num = _norm_jersey(raw)
        if num and num not in numbers:
            numbers.append(num)

    try:
        basket = int(res.get("basket_points", res.get("is_direct_points", 0)) or 0)
    except (TypeError, ValueError):
        basket = 0
    basket = min(max(basket, 0), 3)

    scorer = _norm_jersey(res.get("scorer_number"))
    assister = _norm_jersey(res.get("assist_number"))
    legacy_assist = bool(res.get("is_assist", False))
    tracked_in_play = [n for n in numbers if n in tracked]

    if "scorer_number" not in res and basket and not legacy_assist and len(tracked_in_play) == 1:
        scorer = tracked_in_play[0]
    if "assist_number" not in res and legacy_assist and len(tracked_in_play) == 1:
        assister = tracked_in_play[0]
    if assister is not None and assister == scorer:
        assister = None

    for num in (scorer, assister):
        if num and num in tracked and num not in numbers:
            numbers.append(num)

    return {
        "player_numbers": numbers,
        "basket_points": basket,
        "scorer_number": scorer,
        "assist_number": assister,
        "is_direct_points": basket if scorer in tracked else 0,
        "is_assist": bool(assister in tracked and (basket > 0 or legacy_assist)),
    }


def compute_player_stats(
    players: list[PlayerProfile], plays: list[PlayEvent], n_periods: int
) -> list[PlayerSummaryStats]:
    """Aggregate per-player stats from verified plays using explicit roles."""
    stats = {
        p.number: PlayerSummaryStats(
            name=p.name,
            number=p.number,
            estimated_distance_m=n_periods * 1150,
        )
        for p in players
    }
    for play in plays:
        scorer = stats.get(play.scorer_number or "")
        if scorer and play.is_direct_points:
            scorer.points += play.is_direct_points
        assister = stats.get(play.assist_number or "")
        if assister and play.is_assist:
            assister.assists += 1
            assister.points_created += play.basket_points or 2
        for num in set(play.player_numbers):
            st = stats.get(num)
            if not st:
                continue
            if play.category == "REBOTE":
                st.rebounds += 1
            elif play.category == "DEFENSA":
                st.steals_blocks += 1
    return list(stats.values())


def _audit_with_gemini(
    settings: Settings,
    request: AnalyzeGameRequest,
    period_videos: list[dict],
    storyboards: dict[str, list[Path]],
    job_dir: Path,
    on_progress: ProgressCallback,
) -> tuple[list[PlayEvent], list[PlayerSummaryStats], list[str], list[CandidateAudit]]:
    """Run two-stage Vision audit (storyboards -> 2.5x zoomed rim verification) via Gemini or Kimi."""
    provider = (settings.vision_provider or "gemini").strip().lower()
    if provider == "kimi":
        if not settings.kimi_api_key or settings.kimi_api_key == "your_kimi_api_key_here":
            raise RuntimeError(
                "KIMI_API_KEY no está configurada en .env. Agrégala para usar VISION_PROVIDER=kimi."
            )
    elif provider == "gemini":
        if not settings.gemini_api_key or settings.gemini_api_key == "your_gemini_api_key_here":
            raise RuntimeError(
                "GEMINI_API_KEY no está configurada en .env. Agrégala para ejecutar el análisis visual."
            )
    else:
        raise RuntimeError(
            f"VISION_PROVIDER='{settings.vision_provider}' no soportado. Usa 'gemini' o 'kimi'."
        )

    zoom_dir = job_dir / "scoring_plays"
    zoom_dir.mkdir(parents=True, exist_ok=True)
    roster_desc = "\n".join(
        f"- {p.name} (#{p.number}, {p.team}, {p.position}): {p.uniform}; {p.shoes}; {p.socks}"
        for p in request.players
    )

    tracked_numbers = {p.number for p in request.players}
    all_plays: list[PlayEvent] = []
    audit_notes: list[str] = []
    candidates: list[CandidateAudit] = []

    for idx, pinfo in enumerate(period_videos, start=1):
        label = pinfo["label"]
        sheets = storyboards.get(label, [])
        if not sheets:
            continue

        direction_by_sec, scan_notes, scoreboard_secs = _scan_period_batches(
            settings,
            request,
            label,
            float(pinfo["yt_offset"]),
            sheets,
            idx,
            len(period_videos),
            on_progress,
        )
        audit_notes.extend(scan_notes)
        candidate_secs = sorted(direction_by_sec)
        total_cands = len(candidate_secs)
        if not total_cands:
            continue
        width, height = _video_size(pinfo["path"])

        def _audit_one(yt_sec: int) -> dict:
            direction = direction_by_sec[yt_sec]
            zoom_path = zoom_dir / f"{label}_{yt_sec}.jpg"
            build_zoom_grid(pinfo["path"], pinfo["yt_offset"], yt_sec, direction, zoom_path)
            stage2_prompt = (
                "You are an expert youth basketball video scout. Inspect this 4x3 (12s) 2.5x-zoomed sequence "
                f"from period {label} around YT {format_mmss(yt_sec)} (attacking {direction}).\n"
                f"The image is a grid of {ZOOM_TILES} tiles, {ZOOM_COLS} columns x {ZOOM_ROWS} rows, "
                f"each exactly {ZOOM_TILE_W}x{ZOOM_TILE_H} px. Tiles are in time order and numbered "
                f"0-{ZOOM_TILES - 1} left to right, top to bottom; the number is printed in each "
                "tile's top-left badge.\n"
                f"Tracked players:\n{roster_desc}\n\n"
                "NEVER confuse an assist/pass with a shot made by the tracked player. "
                "Verify shoes, socks, and jersey number (match by shoes+uniform+socks if the jersey number is partially occluded). "
                "Set include_clip=true whenever ANY tracked player scores, assists, rebounds, defends, or has a clear coachable moment.\n"
                "Report who released the made shot (scorer_number) and who delivered the "
                "assisting pass (assist_number), tracked or not; use null when the frames "
                "do not clearly show it. Always fill basket_points, scorer_number and "
                "assist_number, even when include_clip is false (e.g. a teammate's basket).\n"
                "keyframes locate tracked players only, 2 to 4 per player, in tiles where the "
                "player is clearly visible: tile_idx is the tile number; x, head_y and feet_y are "
                f"pixels INSIDE that tile (x 0-{ZOOM_TILE_W}, y 0-{ZOOM_TILE_H}, origin at the "
                "tile's top-left corner): x is the player's horizontal center, head_y the top of "
                "the head, feet_y the sneakers. Omit a keyframe rather than guess.\n"
                "Return JSON:\n"
                '{\n'
                '  "include_clip": true/false,\n'
                '  "category": "DOBLE"|"TRIPLE"|"ASISTENCIA"|"REBOTE"|"DEFENSA"|"MEJORAR",\n'
                '  "player_numbers": ["31"],\n'
                '  "title": "Short Spanish TV title",\n'
                '  "coach_tip": "1-sentence actionable Spanish coaching tip",\n'
                '  "basket_points": 0|1|2|3 (value of the made basket in this play, 0 if none),\n'
                '  "scorer_number": "31" or null,\n'
                '  "assist_number": "10" or null,\n'
                '  "keyframes": [{"tile_idx": 5, "player_number": "31", "x": 212, "head_y": 96, "feet_y": 171}]\n'
                '}'
            )
            return _vision_generate_json(settings, "audit", stage2_prompt, [zoom_path])

        stage2_results: dict[int, dict] = {}
        pool = ThreadPoolExecutor(max_workers=min(3, total_cands))
        try:
            fut_map = {
                pool.submit(copy_context().run, _audit_one, sec): sec for sec in candidate_secs
            }
            for done_count, fut in enumerate(as_completed(fut_map), start=1):
                yt_sec = fut_map[fut]
                stage2_results[yt_sec] = fut.result()
                pct = _audit_progress_pct(idx, len(period_videos), 0.5 + 0.5 * done_count / total_cands)
                on_progress(
                    JobStage.AUDITING,
                    pct,
                    f"Auditando jugada {done_count}/{total_cands} en {label} (YT {format_mmss(yt_sec)})...",
                )
        finally:
            pool.shutdown(wait=True, cancel_futures=True)

        for c_idx, yt_sec in enumerate(candidate_secs, start=1):
            res = stage2_results[yt_sec]
            roles = resolve_attribution(res, tracked_numbers)
            candidate = CandidateAudit(
                period=label,
                yt_sec=yt_sec,
                yt_timestamp=format_mmss(yt_sec),
                origin="MARCADOR" if yt_sec in scoreboard_secs else "JUGADA",
                basket_points=roles["basket_points"],
                scorer_number=roles["scorer_number"],
                assist_number=roles["assist_number"],
                player_numbers=roles["player_numbers"],
            )
            candidates.append(candidate)
            if not res.get("include_clip", False):
                continue

            clip_start, rel_end = _audit_window(yt_sec, pinfo["yt_offset"])
            geom = zoom_geometry(width, height, yt_sec, pinfo["yt_offset"], direction_by_sec[yt_sec])
            kfs = tile_keyframes_to_clip(res.get("keyframes"), geom, tracked_numbers)
            if roles["basket_points"] and roles["scorer_number"] is None:
                audit_notes.append(
                    f"{label} YT {format_mmss(yt_sec)}: canasta sin anotador verificado; "
                    "no suma puntos a nadie."
                )
            play_id = f"{label}_{c_idx:02d}"
            candidate.included, candidate.play_id = True, play_id
            all_plays.append(
                PlayEvent(
                    play_id=play_id,
                    period=label,
                    yt_sec=yt_sec,
                    yt_timestamp=format_mmss(yt_sec),
                    category=res.get("category", "REBOTE"),
                    player_numbers=roles["player_numbers"],
                    title=str(res.get("title", f"Jugada {label}")),
                    coach_tip=str(res.get("coach_tip", "Mantener visión periférica.")),
                    is_direct_points=roles["is_direct_points"],
                    is_assist=roles["is_assist"],
                    basket_points=roles["basket_points"],
                    scorer_number=roles["scorer_number"],
                    assist_number=roles["assist_number"],
                    clip_start_sec=clip_start,
                    clip_duration_sec=rel_end - clip_start + 3.0,
                    keyframes=kfs,
                )
            )

    stats = compute_player_stats(request.players, all_plays, len(period_videos))
    return all_plays, stats, audit_notes, candidates


def _interpolate_keyframe(
    keyframes: list[PlayerKeyframe], t_sec: float
) -> tuple[int, int, int] | None:
    """Linearly interpolate (x_px, head_y, feet_y) for one player's keyframes."""
    if not keyframes:
        return None
    ordered = sorted(keyframes, key=lambda k: k.t_sec)
    if t_sec <= ordered[0].t_sec:
        k = ordered[0]
        return k.x_px, k.head_y, k.feet_y
    if t_sec >= ordered[-1].t_sec:
        k = ordered[-1]
        return k.x_px, k.head_y, k.feet_y
    for a, b in zip(ordered, ordered[1:]):
        if a.t_sec <= t_sec <= b.t_sec:
            span = max(0.001, b.t_sec - a.t_sec)
            ratio = (t_sec - a.t_sec) / span
            return (
                int(a.x_px + (b.x_px - a.x_px) * ratio),
                int(a.head_y + (b.head_y - a.head_y) * ratio),
                int(a.feet_y + (b.feet_y - a.feet_y) * ratio),
            )
    return None


def render_annotated_clips(
    period_videos: list[dict],
    players: list[PlayerProfile],
    plays: list[PlayEvent],
    job_dir: Path,
    ffmpeg_bin: str,
    on_progress: ProgressCallback,
    *,
    youtube_source: bool = False,
) -> str | None:
    """Cut raw clips, burn non-overlapping banners + multi-player arrows, and merge master MP4."""
    import cv2
    import numpy as np
    from PIL import Image, ImageDraw

    raw_dir = job_dir / "clips"
    ann_dir = job_dir / "clips_annotated"
    raw_dir.mkdir(parents=True, exist_ok=True)
    ann_dir.mkdir(parents=True, exist_ok=True)

    video_map = {p["label"]: p["path"] for p in period_videos}
    player_colors = {p.number: hex_to_bgr(p.arrow_color) for p in players}
    font_title = load_cross_platform_font(22, bold=True)
    font_tip = load_cross_platform_font(16, bold=False)

    annotated_paths: list[Path] = []
    for idx, play in enumerate(plays, start=1):
        src_video = video_map.get(play.period)
        if not src_video:
            continue

        raw_mp4 = raw_dir / f"{play.play_id}.mp4"
        ann_mp4 = ann_dir / f"{play.play_id}_anotado.mp4"
        tmp_silent = ann_dir / f"{play.play_id}_silent.mp4"

        _ffmpeg(
            [
                ffmpeg_bin,
                "-y",
                "-ss",
                f"{play.clip_start_sec:.2f}",
                "-t",
                f"{play.clip_duration_sec:.2f}",
                "-i",
                str(src_video),
                "-c",
                "copy",
                str(raw_mp4),
            ],
        )

        cap = cv2.VideoCapture(str(raw_mp4))
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or 1280
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or 720
        if youtube_source and h > 720:
            w, h = 2 * round(w * 360 / h), 720
        writer = cv2.VideoWriter(
            str(tmp_silent), cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h)
        )

        kfs_by_player: dict[str, list[PlayerKeyframe]] = {}
        for kf in play.keyframes:
            kfs_by_player.setdefault(kf.player_number, []).append(kf)
        sx, sy = w / REF_W, h / REF_H  # keyframes live in the 1280x720 reference frame

        f_idx = 0
        while True:
            _cancel_check.get()()
            ok, frame = cap.read()
            if not ok:
                break
            if frame.shape[:2] != (h, w):
                frame = cv2.resize(frame, (w, h), interpolation=cv2.INTER_AREA)
            t_rel = f_idx / fps

            # Pulsing tracking arrows and floor rings for each player in the play
            for p_num, kfs in kfs_by_player.items():
                pos = _interpolate_keyframe(kfs, t_rel)
                if not pos:
                    continue
                x_px, head_y, feet_y = round(pos[0] * sx), round(pos[1] * sy), round(pos[2] * sy)
                bgr = player_colors.get(p_num, (60, 210, 255))
                pulse = int(4 * math.sin(t_rel * 6.0))
                cv2.ellipse(frame, (x_px, feet_y), (32, 11), 0, 0, 360, bgr, 3)
                tip_y = max(95, head_y - 10 + pulse)
                tri = np.array(
                    [[x_px, tip_y], [x_px - 12, tip_y - 18], [x_px + 12, tip_y - 18]],
                    np.int32,
                )
                cv2.fillPoly(frame, [tri], bgr)
                cv2.rectangle(
                    frame, (x_px - 22, tip_y - 42), (x_px + 22, tip_y - 20), (15, 23, 42), -1
                )
                cv2.putText(
                    frame,
                    f"#{p_num}",
                    (x_px - 17, tip_y - 25),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.55,
                    bgr,
                    2,
                )

            # Top TV-style non-overlapping coaching banner
            pil_img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            draw = ImageDraw.Draw(pil_img, "RGBA")
            draw.rectangle([0, 0, w, 82], fill=(10, 15, 28, 215))
            draw.rounded_rectangle([16, 12, 148, 44], radius=8, fill=(56, 189, 248, 255))
            draw.text((26, 17), play.category, fill=(10, 15, 28), font=font_tip)
            draw.text((164, 12), play.title[:68], fill=(248, 250, 252), font=font_title)
            draw.text((16, 50), f"Entrenador: {play.coach_tip[:95]}", fill=(203, 213, 225), font=font_tip)
            draw.text(
                (w - 170, 50),
                f"{play.period} | YT {play.yt_timestamp}",
                fill=(255, 210, 60),
                font=font_tip,
            )
            frame = cv2.cvtColor(np.array(pil_img), cv2.COLOR_RGB2BGR)
            writer.write(frame)
            f_idx += 1

        cap.release()
        writer.release()

        _ffmpeg(
            [
                ffmpeg_bin,
                "-y",
                "-i",
                str(tmp_silent),
                "-i",
                str(raw_mp4),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0?",
                "-c:v",
                "libx264",
                "-preset",
                "fast",
                "-crf",
                "21",
                "-c:a",
                "aac",
                "-movflags",
                "+faststart",
                str(ann_mp4),
            ],
        )
        tmp_silent.unlink(missing_ok=True)
        play.clip_filename = ann_mp4.name
        annotated_paths.append(ann_mp4)

        pct = 72 + int(25 * idx / max(1, len(plays)))
        on_progress(
            JobStage.RENDERING, pct, f"Renderizado clip {idx}/{len(plays)}: {play.title}"
        )

    if not annotated_paths:
        return None

    concat_list = ann_dir / "concat.txt"
    concat_list.write_text(
        "\n".join(f"file '{p.name}'" for p in annotated_paths), encoding="utf-8"
    )
    master_name = "Resumen_Anotado.mp4"
    master_path = ann_dir / master_name
    _ffmpeg(
        [
            ffmpeg_bin,
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(master_path),
        ],
    )
    return master_name


PREVIEW_FILENAME = "preview_alineacion.jpg"
PREVIEW_PANELS = 4


def _preview_frame_time(play: PlayEvent) -> float:
    """Middle keyframe time: where the arrow is pinned to a real audit observation."""
    times = sorted(k.t_sec for k in play.keyframes)
    return times[len(times) // 2]


def build_alignment_preview(plays: list[PlayEvent], ann_dir: Path) -> str | None:
    """Grab annotated frames at keyframe times into one JPG (up to 2x2) to eyeball arrow alignment.

    Reads the final annotated clips, so the check covers exactly what the coach will see.
    """
    import cv2
    from PIL import Image, ImageDraw

    with_arrows = [p for p in plays if p.keyframes and p.clip_filename]
    if not with_arrows:
        return None
    step = max(1, len(with_arrows) / PREVIEW_PANELS)
    chosen = [with_arrows[int(i * step)] for i in range(min(PREVIEW_PANELS, len(with_arrows)))]

    panel_w, panel_h = 960, 540
    cols = min(2, len(chosen))
    rows = math.ceil(len(chosen) / cols)
    sheet = Image.new("RGB", (cols * panel_w, rows * panel_h), (10, 15, 28))
    font = load_cross_platform_font(22, bold=True)
    for i, play in enumerate(chosen):
        _cancel_check.get()()
        t = _preview_frame_time(play)
        cap = cv2.VideoCapture(str(ann_dir / play.clip_filename))
        try:
            fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(t * fps))
            ok, frame = cap.read()
        finally:
            cap.release()
        if not ok:
            continue
        panel = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)).resize(
            (panel_w, panel_h), Image.Resampling.BILINEAR
        )
        draw = ImageDraw.Draw(panel)
        players = " ".join(sorted({f"#{k.player_number}" for k in play.keyframes}))
        caption = f"{play.play_id} | YT {play.yt_timestamp} | +{t:.1f}s | {players}"
        draw.rectangle([0, panel_h - 38, panel_w, panel_h], fill=(15, 23, 42))
        draw.text((12, panel_h - 33), caption, fill=(255, 210, 60), font=font)
        r, c = divmod(i, cols)
        sheet.paste(panel, (c * panel_w, r * panel_h))
    sheet.save(ann_dir / PREVIEW_FILENAME, quality=85)
    return PREVIEW_FILENAME


def run_full_pipeline(
    job_id: str,
    request: AnalyzeGameRequest,
    settings: Settings,
    on_progress: ProgressCallback,
) -> GameSummary:
    """Execute the end-to-end basketball scouting pipeline for one game."""
    job_dir = settings.data_dir / "jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    period_videos = prepare_period_videos(request, job_dir, settings, on_progress)
    storyboards = build_storyboards(period_videos, job_dir, on_progress)
    plays, stats, notes, candidates = _audit_with_gemini(
        settings, request, period_videos, storyboards, job_dir, on_progress
    )
    youtube_id = extract_youtube_id(request.source)
    master_name = render_annotated_clips(
        period_videos, request.players, plays, job_dir, settings.ffmpeg_bin, on_progress,
        youtube_source=youtube_id is not None,
    )
    preview_name = build_alignment_preview(plays, job_dir / "clips_annotated")

    return GameSummary(
        game_id=job_id,
        title=request.title,
        source=request.source,
        youtube_id=youtube_id,
        periods_analyzed=[p["label"] for p in period_videos],
        player_stats=stats,
        plays=plays,
        scoring_audit_notes=notes,
        candidate_audit=candidates,
        master_video_filename=master_name,
        preview_filename=preview_name,
    )
