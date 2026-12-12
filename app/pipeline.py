"""OS-agnostic basketball vision, download, audit, and annotation pipeline."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import ntpath
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Callable
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
from pydantic import TypeAdapter

if TYPE_CHECKING:
    from PIL import ImageFont

from app.config import PROJECT_ROOT, Settings
from app.scoring_evidence import FramePeriod, FrameSheet, build_bursts, offensive_crop_box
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
VisionAttemptCallback = Callable[[str, int], None]
_cancel_check: ContextVar[Callable[[], None]] = ContextVar("cancel_check", default=lambda: None)


def _checkpoint(job_dir: Path, name: str) -> Path:
    return job_dir / "checkpoints-v1" / (name + ".json")


def _save_checkpoint(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _load_checkpoint(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _saved_artifact(path: Path) -> Path:
    if not path.is_file() or not path.stat().st_size:
        raise RuntimeError(f"Falta el archivo guardado {path.name}. Inicia un análisis desde cero.")
    return path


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
    """Download HLS segments overlapping [start_sec, end_sec) in playlist order."""
    selected: list[tuple[int, str]] = []
    acc = 0.0
    first_offset: float | None = None
    for idx, (dur, url) in enumerate(segments):
        seg_start = acc
        seg_end = acc + dur
        acc = seg_end
        if seg_end > start_sec and seg_start < end_sec:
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
_INTERVAL_POLICY = "half-open"


def _read_cached_offset(mp4_path: Path) -> float | None:
    if not mp4_path.is_file() or mp4_path.stat().st_size <= 1_000_000:
        return None
    meta_path = mp4_path.with_suffix(".json")
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(data, dict) or data.get("audio_policy") != _AUDIO_POLICY
            or data.get("video_policy") != _VIDEO_POLICY
            or data.get("interval_policy") != _INTERVAL_POLICY):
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
                   "video_policy": _VIDEO_POLICY, "interval_policy": _INTERVAL_POLICY,
                   "height": height}, tmp)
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
    ffmpeg_bin = settings.ffmpeg_bin

    periods = request.periods or [PeriodRange(label="FULL", start_sec=0, end_sec=7200)]
    outputs: dict[int, dict] = {}
    remaining = []
    for idx, p in enumerate(periods, start=1):
        saved = _checkpoint(job_dir, f"media-{idx}")
        if saved.exists():
            name, offset = _load_checkpoint(saved)
            outputs[idx] = dict(label=p.label, path=_saved_artifact(dl_dir / name), yt_offset=offset)
        else:
            remaining.append((idx, p))

    def record(idx, period, path, offset):
        if path.parent != dl_dir:
            # Keep the exact input even when another job refreshes the shared cache.
            target = dl_dir / f"{period.label}_{period.start_sec}_{period.end_sec}.mp4"
            target.unlink(missing_ok=True)
            try:
                target.hardlink_to(path)
            except OSError:
                shutil.copyfile(path, target)
            path = target
        outputs[idx] = dict(label=period.label, path=path, yt_offset=offset)
        _save_checkpoint(_checkpoint(job_dir, f"media-{idx}"), [path.name, offset])

    snapshot = job_dir / "input.mp4"
    if not remaining:
        snapshot.unlink(missing_ok=True)
        return list(outputs.values())
    source = snapshot if snapshot.is_file() else validate_request_source(request, settings)

    if isinstance(source, Path):
        on_progress(JobStage.DOWNLOADING, 15, "Procesando el video local...")
        if source != snapshot:
            pending = job_dir / "input.pending.mp4"
            pending.unlink(missing_ok=True)
            try:
                _copy_input(source, pending)
                pending.replace(snapshot)
            finally:
                pending.unlink(missing_ok=True)
        for idx, p in remaining:
            out_mp4 = dl_dir / f"{p.label}.mp4"
            cmd = [ffmpeg_bin, "-y", "-protocol_whitelist", "file", "-f", "mov"]
            if request.periods:
                cmd.extend(["-ss", str(p.start_sec), "-to", str(p.end_sec)])
            cmd.extend(["-i", str(snapshot), "-map", "0:v:0", "-map", "0:a:0?",
                        "-c", "copy", str(out_mp4)])
            _ffmpeg(cmd)
            record(idx, p, out_mp4, float(p.start_sec))
            pct = 10 + int(15 * idx / len(periods))
            on_progress(JobStage.DOWNLOADING, pct, f"Preparado período {p.label}")
        snapshot.unlink(missing_ok=True)
        return [outputs[i] for i in sorted(outputs)]

    yt_id = extract_youtube_id(source) or "youtube"
    cache_dir = job_dir.parent.parent / "cache" / "youtube" / yt_id
    cache_dir.mkdir(parents=True, exist_ok=True)

    if request.refresh_cache:
        for _, p in remaining:
            for stale in (
                dl_dir / f"{p.label}_{p.start_sec}_{p.end_sec}.mp4",
                cache_dir / f"{p.start_sec}_{p.end_sec}.mp4",
            ):
                stale.unlink(missing_ok=True)
                stale.with_suffix(".json").unlink(missing_ok=True)

    # If every requested period is already cached from an earlier job, skip YouTube completely.
    missing = []
    for idx, p in remaining:
        local_mp4 = dl_dir / f"{p.label}_{p.start_sec}_{p.end_sec}.mp4"
        cached_mp4 = cache_dir / f"{p.start_sec}_{p.end_sec}.mp4"
        hit: tuple[Path, float] | None = None
        for candidate in (local_mp4, cached_mp4):
            cached_offset = _read_cached_offset(candidate)
            if cached_offset is not None:
                hit = (candidate, cached_offset)
                break
        if hit is None:
            missing.append((idx, p))
        else:
            record(idx, p, *hit)
    if not missing:
        on_progress(JobStage.DOWNLOADING, 25, "Video reutilizado desde caché local (sin re-descarga).")
        return [outputs[i] for i in sorted(outputs)]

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

    for idx, p in missing:
        cached_mp4 = cache_dir / f"{p.start_sec}_{p.end_sec}.mp4"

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
        record(idx, p, cached_mp4, offset)

    return [outputs[i] for i in sorted(outputs)]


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
        saved = _checkpoint(job_dir, f"boards-{p_idx}")
        if saved.exists():
            result[label] = [_saved_artifact(sb_root / name) for name in _load_checkpoint(saved)]
            continue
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
        _save_checkpoint(saved, [p.name for p in sheets])
        pct = 28 + int(14 * p_idx / len(period_videos))
        on_progress(JobStage.STORYBOARDS, pct, f"Storyboards listos para {label} ({len(sheets)} hojas)")

    return result


# Zoom grid shown to the locator. Keyframes come back in tile space and are mapped to a
# 1280x720 reference frame of the full video (see PlayerKeyframe); rendering scales that.
ZOOM_COLS, ZOOM_ROWS = 4, 3
ZOOM_TILES = ZOOM_COLS * ZOOM_ROWS
ZOOM_TILE_W, ZOOM_TILE_H = 480, 416
ZOOM_CROP_FRACTION = 0.65
REF_W, REF_H = 1280, 720


@dataclass(frozen=True)
class ZoomGrid:
    """Where each zoom tile comes from: its source frame time and the court crop."""

    path: Path
    times: tuple[float, ...]  # absolute YouTube seconds of each tile's frame
    width: int
    height: int
    x0: int
    crop_w: int
    y0: int = 0
    crop_h: int | None = None

    def to_reference(self, x_tile: float, y_tile: float) -> tuple[float, float]:
        """Map a pixel inside one 480x416 tile to the 1280x720 reference frame."""
        crop_h = self.crop_h or self.height
        x_src = self.x0 + x_tile * self.crop_w / ZOOM_TILE_W
        y_src = self.y0 + y_tile * crop_h / ZOOM_TILE_H
        return x_src * REF_W / self.width, y_src * REF_H / self.height


def build_zoom_grid(
    video: FramePeriod,
    window: tuple[float, float],
    attack_direction: str,
    out_path: Path,
    rim_xy: tuple[int, int] | None = None,
) -> ZoomGrid:
    """Create a 4x3 (12s) offensive-rim sequence around a candidate play.

    Tiles are numbered 0-11 (left to right, top to bottom) so the locator can report player
    positions as (tile_idx, x, y) inside one 480x416 tile; see ZoomGrid.to_reference.
    """
    import cv2
    from PIL import Image, ImageDraw

    cap = cv2.VideoCapture(str(video.path))
    font = load_cross_platform_font(18, bold=True)

    sheet = Image.new("RGB", (ZOOM_COLS * ZOOM_TILE_W, ZOOM_ROWS * ZOOM_TILE_H), (10, 15, 28))
    first, stop = video.indices(window)
    times: list[float] = []
    width = height = x0 = y0 = crop_w = crop_h = 0
    try:
        for i in range(ZOOM_TILES):
            _cancel_check.get()()
            index = first + round(i * (stop - first - 1) / (ZOOM_TILES - 1))
            cap.set(cv2.CAP_PROP_POS_FRAMES, index)
            ok, frame = cap.read()
            if not ok:
                raise RuntimeError(f"No se pudo leer F{index} para el mosaico.")
            height, width = frame.shape[:2]
            x0, y0, crop_w, crop_h = offensive_crop_box(
                width, height, attack_direction, rim_xy,
                w_fraction=0.52, h_fraction=0.62, fallback_fraction=ZOOM_CROP_FRACTION,
            )
            rgb = cv2.cvtColor(frame[y0:y0 + crop_h, x0:x0 + crop_w], cv2.COLOR_BGR2RGB)
            tile = Image.fromarray(rgb).resize((ZOOM_TILE_W, ZOOM_TILE_H), Image.Resampling.BICUBIC)
            draw = ImageDraw.Draw(tile)
            draw.rectangle([6, 6, 245, 32], fill=(15, 23, 42))
            draw.text((10, 9), f"{i:>2} | YT {video.time(index):.3f}s", fill=(56, 189, 248), font=font)
            r, c = divmod(i, ZOOM_COLS)
            sheet.paste(tile, (c * ZOOM_TILE_W, r * ZOOM_TILE_H))
            times.append(video.time(index))
    finally:
        cap.release()
    sheet.save(out_path, quality=88)
    return ZoomGrid(out_path, tuple(times), width, height, x0, crop_w, y0, crop_h)


def _finite(value: object) -> float | None:
    if type(value) not in (int, float) or not math.isfinite(value):
        return None
    return float(value)


def tile_keyframes(raw: object, grid: ZoomGrid | None) -> list[tuple[float, str, int, int, int]]:
    """Turn locator keyframes given in tile space into (absolute time, number, x, head, feet).

    Coordinates land in the 1280x720 reference frame. Anything incomplete, off the grid or
    unreadable is dropped: no arrow is better than an arrow on the wrong spot.
    """
    out = []
    if grid is None or not isinstance(raw, list):
        return out
    for k in raw:
        if not isinstance(k, dict):
            continue
        number = _norm_jersey(k.get("player_number"))
        idx, x, head, feet = (_finite(k.get(f)) for f in ("tile_idx", "x", "head_y", "feet_y"))
        if number is None or None in (idx, x, head, feet):
            continue
        if (idx != int(idx) or not 0 <= idx < len(grid.times) or not 0 <= x <= ZOOM_TILE_W
                or not 0 <= head < feet <= ZOOM_TILE_H):
            continue
        ref_x, ref_head = grid.to_reference(x, head)
        _, ref_feet = grid.to_reference(x, feet)
        out.append((grid.times[int(idx)], number, round(ref_x), round(ref_head), round(ref_feet)))
    return out


def _vision_retry_delay(retry_after: str | None, attempt: int) -> float:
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


def _decode_model_json(text: str) -> dict:
    cleaned = text.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.DOTALL | re.I)
    if fenced:
        cleaned = fenced[1]
    else:
        first, last = cleaned.find("{"), cleaned.rfind("}")
        if first >= 0 and last > first:
            cleaned = cleaned[first:last + 1]
    result = json.loads(cleaned)
    if not isinstance(result, dict):
        raise json.JSONDecodeError("La respuesta JSON no es un objeto", cleaned, 0)
    return result


def _gemini_thinking_level(model: str, prompt: str, has_images: bool) -> str | None:
    """Bound reasoning effort on Gemini 3/4 models without breaking older/mock model names."""
    if not re.match(r"^gemini-(?:[3-9]|\d{2,})(?:[.-]|$)", model.strip().lower()):
        return None
    if not has_images or "scoreboard_increments_yt_sec" in prompt or "storyboard" in prompt.lower() or "Locate the action" in prompt:
        return "LOW"
    return "MEDIUM"


def _extract_gemini_text(resp: httpx.Response) -> object:
    parts = resp.json()["candidates"][0]["content"]["parts"]
    for part in parts:
        if isinstance(part, dict) and not part.get("thought") and "text" in part:
            return part["text"]
    return parts[0]["text"]


def _gemini_generate_json(
    api_key: str,
    model: str,
    prompt: str,
    image_paths: list[Path],
    on_attempt: VisionAttemptCallback | None = None,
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
    generation_config: dict = {
        "temperature": 0.0,
        "seed": 42,
        "responseMimeType": "application/json",
    }
    if thinking_level := _gemini_thinking_level(model, prompt, bool(image_paths)):
        generation_config["thinkingConfig"] = {"thinkingLevel": thinking_level}
    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": generation_config,
    }
    def http_hint(status: int) -> str:
        if status == 402:
            return (
                " Verifica que estés usando una API key estándar de Google AI Studio (empieza con AIza...) "
                "o que el proyecto tenga facturación/cuota activa."
            )
        if status == 404:
            return (
                " El modelo no existe o fue retirado. Actualiza GEMINI_SCAN_MODEL / GEMINI_AUDIT_MODEL "
                "en tu .env con un modelo vigente (ver https://ai.google.dev/gemini-api/docs/models)."
            )
        return ""

    return _request_vision_json(
        f"Gemini API ({model})", url, {"x-goog-api-key": api_key}, payload, parts[0],
        _extract_gemini_text,
        on_attempt, http_hint,
    )


VISION_REQUEST_BUDGET_SEC = 180.0
VISION_MAX_ATTEMPTS = 3


class VisionRequestError(RuntimeError):
    """Keep the diagnostic safe to export, separate from the provider's raw detail."""

    def __init__(self, diagnostic: str, detail: str = "") -> None:
        super().__init__(f"{diagnostic} Detalle: {detail}" if detail else diagnostic)
        self.diagnostic = diagnostic


def redact_activity_text(text: str, *secrets: str) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redactado]")
    text = re.sub(
        r"(?i)(?:https?://|data:)[^\s<>\"']+"
        r"|\bbearer\s+[^\s,;]+"
        r"""|["']?\b(?:api[-_ ]?key|token|password|secret|authorization)["']?\s*[:=]\s*"""
        r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;]+)"""
        r"|\b(?:AIza|sk-)[a-zA-Z0-9_-]{8,}|\b[a-zA-Z0-9+/=_-]{64,}\b",
        "[redactado]", text,
    )
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())


def _provider_error_detail(resp: httpx.Response, headers: dict[str, str], prompt: str) -> str:
    if len(resp.content) > 64_000:
        return ""
    try:
        data = resp.json()
    except ValueError:
        return ""
    error = data.get("error") if isinstance(data, dict) else None
    if not isinstance(error, dict):
        return ""

    fields = []
    for field in ("code", "type", "status"):
        value = error.get(field)
        if type(value) is int or (isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,48}", value)):
            fields.append(f"{field}={value}")

    message = error.get("message")
    if isinstance(message, str):
        if prompt:
            message = message.replace(prompt, "[contenido omitido]")
        fields.append(message)

    return redact_activity_text(
        " | ".join(fields), *(value.removeprefix("Bearer ") for value in headers.values()),
    )[:400]


async def _post_vision(
    url: str, *, headers: dict[str, str], json: dict, deadline: float,
) -> httpx.Response:
    async with httpx.AsyncClient(timeout=httpx.Timeout(VISION_REQUEST_BUDGET_SEC, connect=15.0)) as client:
        task = asyncio.create_task(client.post(url, json=json, headers=headers))
        try:
            while True:
                _cancel_check.get()()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                done, _ = await asyncio.wait((task,), timeout=min(remaining, 0.25))
                if done:
                    _cancel_check.get()()
                    return task.result()
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def _kimi_generate_json(
    api_key: str,
    base_url: str,
    model: str,
    prompt: str,
    image_paths: list[Path],
    on_attempt: VisionAttemptCallback | None = None,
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
    return _request_vision_json(
        f"Kimi API ({model})", url, {"Authorization": f"Bearer {api_key}"}, payload, content[0],
        lambda resp: resp.json()["choices"][0]["message"]["content"], on_attempt,
    )


def _request_vision_json(
    model_label: str,
    url: str,
    headers: dict[str, str],
    payload: dict,
    prompt_part: dict,
    extract_text: Callable[[httpx.Response], object],
    on_attempt: VisionAttemptCallback | None,
    http_hint: Callable[[int], str] | None = None,
) -> dict:
    deadline = time.monotonic() + VISION_REQUEST_BUDGET_SEC
    requested_strict_json = False
    last_provider_error = ""
    original_prompt = prompt_part["text"]
    for attempt in range(VISION_MAX_ATTEMPTS):
        _cancel_check.get()()
        if time.monotonic() >= deadline:
            break
        if on_attempt is not None:
            on_attempt(model_label, attempt + 1)
        last_attempt = attempt + 1 == VISION_MAX_ATTEMPTS
        retry_after = None
        try:
            resp = asyncio.run(_post_vision(url, json=payload, headers=headers, deadline=deadline))
        except TimeoutError:
            break
        except httpx.TimeoutException as exc:
            if last_attempt:
                raise VisionRequestError(
                    f"{model_label} tardó demasiado en responder (timeout tras {VISION_MAX_ATTEMPTS} intentos)."
                ) from exc
        except httpx.RequestError as exc:
            raise VisionRequestError(
                f"No se pudo consultar {model_label} ({type(exc).__name__}).", str(exc),
            ) from exc
        else:
            try:
                resp.raise_for_status()
            except httpx.HTTPStatusError as exc:
                hint = http_hint(resp.status_code) if http_hint else ""
                detail = _provider_error_detail(resp, headers, original_prompt)
                last_provider_error = f"Error HTTP {resp.status_code} de {model_label}.{hint}"
                if detail:
                    last_provider_error += f" Proveedor: {detail}"
                if last_attempt or resp.status_code not in {429, 500, 502, 503, 504}:
                    raise VisionRequestError(last_provider_error) from exc
                retry_after = resp.headers.get("Retry-After")
            else:
                try:
                    text = extract_text(resp)
                    if not isinstance(text, str):
                        raise TypeError("El texto de la respuesta no es una cadena")
                    return _decode_model_json(text)
                except (ValueError, KeyError, IndexError, TypeError) as exc:
                    if last_attempt:
                        raise VisionRequestError(
                            f"{model_label} devolvió JSON inválido tras {VISION_MAX_ATTEMPTS} intentos.",
                            str(exc),
                        ) from exc
                    if not requested_strict_json:
                        prompt_part["text"] += (
                            "\nThe previous response was malformed. Return one strict JSON object only."
                        )
                        requested_strict_json = True
        retry_at = min(deadline, time.monotonic() + _vision_retry_delay(retry_after, attempt))
        while (remaining := retry_at - time.monotonic()) > 0:
            _cancel_check.get()()
            time.sleep(min(remaining, 0.25))
    diagnostic = f"{model_label} agotó el límite de {VISION_REQUEST_BUDGET_SEC:g} s de la solicitud."
    if last_provider_error:
        diagnostic += f" Última respuesta de error: {last_provider_error}"
    raise VisionRequestError(diagnostic)


def _vision_generate_json(
    settings: Settings,
    stage: str,
    prompt: str,
    image_paths: list[Path],
    *,
    on_attempt: VisionAttemptCallback | None = None,
) -> dict:
    """Dispatch vision JSON call to Gemini or Kimi according to VISION_PROVIDER."""
    provider = (settings.vision_provider or "gemini").strip().lower()
    if provider == "kimi":
        model = settings.kimi_scan_model if stage == "scan" else settings.kimi_audit_model
        return _kimi_generate_json(
            settings.kimi_api_key, settings.kimi_base_url, model, prompt, image_paths, on_attempt
        )
    if provider != "gemini":
        raise RuntimeError(
            f"VISION_PROVIDER='{settings.vision_provider}' no soportado. Usa 'gemini' o 'kimi'."
        )
    model = settings.gemini_scan_model if stage == "scan" else settings.gemini_audit_model
    return _gemini_generate_json(settings.gemini_api_key, model, prompt, image_paths, on_attempt)


SCAN_SHEETS_PER_CALL = 2
STORYBOARD_TILES_PER_SHEET = 20


def _audit_progress_pct(period_idx: int, n_periods: int, period_fraction: float) -> int:
    """Split 45–71% across periods, reserving 72% for rendering."""
    return 45 + int(26 * (period_idx - 1 + period_fraction) / n_periods)


@dataclass
class _Candidate:
    direction: str
    score_increment: bool = False
    hustle: bool = False
    rim_xy: tuple[int, int] | None = None


def _parse_rim_xy(value: object, direction: str) -> tuple[int, int] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    x, y = value
    if isinstance(x, bool) or isinstance(y, bool):
        return None
    if type(x) not in (int, float) or type(y) not in (int, float):
        return None
    if not (math.isfinite(x) and math.isfinite(y)):
        return None
    rx, ry = round(x), round(y)
    if not (50 <= ry <= 650):
        return None
    if direction == "RIGHT" and not (400 <= rx <= 980):
        return None
    if direction == "LEFT" and not (20 <= rx <= 600):
        return None
    return rx, ry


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
    job_dir: Path | None = None,
) -> tuple[dict[int, _Candidate], list[str]]:
    """Scan every storyboard sheet of a period in batches with the scan model.

    Retains both scan signals even when they refer to the same second. Each batch
    keeps its own attack direction, so a full-game video that
    switches rims at halftime is still zoomed on the correct side.
    """
    period_cfg = next((p for p in request.periods if p.label == label), None)
    forced_direction = (
        period_cfg.attack_direction
        if period_cfg and period_cfg.attack_direction in {"LEFT", "RIGHT"}
        else None
    )
    sheet_span = STORYBOARD_TILES_PER_SHEET * interval_sec
    batches = [
        sheets[i : i + SCAN_SHEETS_PER_CALL] for i in range(0, len(sheets), SCAN_SHEETS_PER_CALL)
    ]
    candidates: dict[int, _Candidate] = {}
    spans: list[tuple[float, float, str, tuple[int, int] | None]] = []

    for b_idx, batch in enumerate(batches):
        start = yt_offset + b_idx * SCAN_SHEETS_PER_CALL * sheet_span
        end = start + len(batch) * sheet_span
        pct = _audit_progress_pct(period_idx, n_periods, 0.5 * b_idx / len(batches))
        saved = _checkpoint(job_dir, f"scan-{period_idx}-{b_idx}") if job_dir else None
        cached = saved is not None and saved.exists()
        segment = f"{label} (YT {format_mmss(start)}–{format_mmss(end)})"
        roster_lines = "\n".join(
            f"- {p.name} (#{p.number}, {p.uniform}; {p.shoes}; {p.socks})"
            for p in request.players
        )
        direction_hint = (
            f"Confirmed attack direction for this period: {forced_direction} basket "
            f"(only record scoreboard increments or visible baskets for {request.team_name_on_scoreboard} "
            f"attacking {forced_direction}; ignore opponent baskets on the opposite rim).\n"
            if forced_direction
            else "Verify which rim (LEFT or RIGHT of the frame) this team's uniform actually attacks "
                 "before its score increases; teams switch sides after halftime.\n"
        )
        prompt = (
            f"Analyze these basketball storyboard contact sheets for period {label}, "
            f"covering YouTube time {format_mmss(start)} to {format_mmss(end)}.\n"
            f"Team on scoreboard: {request.team_name_on_scoreboard}.\n"
            f"Tracked players:\n{roster_lines}\n"
            f"{direction_hint}"
            "Each tile is labeled with its YouTube timestamp (YT MM:SS).\n"
            "Return JSON with keys:\n"
            '  "attack_direction": "LEFT" or "RIGHT" (which rim the team attacks),\n'
            '  "rim_xy": [x, y] (integers 0-1000 normalized center of the attacked basketball HOOP/BACKBOARD inside the court frame, NEVER the scoreboard bar, or null),\n'
            '  "scoreboard_increments_yt_sec": [every integer YouTube second when this team\'s score increases or scores a visible basket],\n'
            '  "notable_hustle_yt_sec": [up to 3 integer YouTube seconds where a tracked player drives, rebounds, steals, defends, or has a coachable moment].'
        )
        if saved is not None and cached:
            res = _load_checkpoint(saved)
        else:
            def report_attempt(model_label: str, attempt: int) -> None:
                on_progress(
                    JobStage.AUDITING, pct,
                    f"Consultando {model_label} para {segment}. Intento {attempt}/{VISION_MAX_ATTEMPTS}.",
                )

            res = _vision_generate_json(settings, "scan", prompt, batch, on_attempt=report_attempt)
        if not isinstance(res, dict) or "error" in res or not {
            "scoreboard_increments_yt_sec", "notable_hustle_yt_sec"
        } & res.keys():
            raise RuntimeError("Respuesta del escaneo no válida: faltan las candidatas del período.")
        direction = forced_direction or str(res.get("attack_direction", "RIGHT")).upper()
        if direction not in {"LEFT", "RIGHT"}:
            direction = "RIGHT"
        rim_xy = _parse_rim_xy(res.get("rim_xy"), direction)
        spans.append((start, end, direction, rim_xy))
        for field in ("scoreboard_increments_yt_sec", "notable_hustle_yt_sec"):
            for sec in res.get(field, []) or []:
                if type(sec) in (int, float) and math.isfinite(sec):
                    candidate = candidates.setdefault(int(sec), _Candidate(direction, rim_xy=rim_xy))
                    if field == "scoreboard_increments_yt_sec":
                        candidate.score_increment = True
                    else:
                        candidate.hustle = True
        if saved is not None and not cached:
            _save_checkpoint(saved, res)

    def median_rim(target_dir: str) -> tuple[int, int] | None:
        pts = [r for _, _, d, r in spans if d == target_dir and r is not None]
        if not pts:
            return None
        xs = sorted(p[0] for p in pts)
        ys = sorted(p[1] for p in pts)
        return xs[len(xs) // 2], ys[len(ys) // 2]

    if forced_direction:
        period_rim = median_rim(forced_direction)
        for candidate in candidates.values():
            candidate.rim_xy = period_rim
        notes = [f"{label}: equipo ataca aro {forced_direction} (configurado)"]
    elif request.periods and spans:
        # A single quarter never switches rims mid-period; majority-vote removes noisy flips.
        left_count = sum(1 for _, _, d, _ in spans if d == "LEFT")
        right_count = len(spans) - left_count
        majority = "LEFT" if left_count > right_count else "RIGHT"
        period_rim = median_rim(majority)
        for candidate in candidates.values():
            candidate.direction = majority
            candidate.rim_xy = period_rim
        notes = [f"{label}: equipo ataca aro {majority}"]
    elif len({d for _, _, d, _ in spans}) <= 1:
        if spans:
            period_rim = median_rim(spans[0][2])
            for candidate in candidates.values():
                candidate.rim_xy = period_rim
        notes = [f"{label}: equipo ataca aro {spans[0][2]}"] if spans else []
    else:
        notes = [
            f"{label} (YT {format_mmss(a)}–{format_mmss(b)}): equipo ataca aro {d}"
            for a, b, d, _ in spans
        ]
    return candidates, notes


def _locate_play(settings, label, yt_sec, candidate, roster_desc, zoom_path):
    prompt = (
        f"Locate the action for {label} around YT {yt_sec}s (attacking {candidate.direction}). "
        f"Scan signals: score increment={candidate.score_increment}, hustle={candidate.hustle}.\n"
        f"Tracked players:\n{roster_desc}\n"
        "Use this sparse 4x3 offensive-rim overview ONLY to locate a possible pass, shot "
        "release and ball entering the basket, NOT to assign scorer or assist. Give your best "
        "approximate absolute YouTube second for each visible moment or null. For pass_yt_sec "
        "locate only a possible assisting pass for the attacking team. Report a possible "
        "basket/assist even if no tracked player is identified or include_clip=false. If the "
        "decisive action is outside the overview, indicate earlier (e.g. delayed scoreboard) "
        "or later. Include tracked rebounds, defense and clear coachable moments as before.\n"
        "Return JSON: "
        '{"possible_scoring":true/false,"pass_yt_sec":number|null,"release_yt_sec":number|null,'
        '"make_yt_sec":number|null,"search_direction":"earlier"|"later"|null,'
        '"include_clip":true/false,"category":"TIRO_LIBRE"|"DOBLE"|"TRIPLE"|"ASISTENCIA"|"REBOTE"|"DEFENSA"|"MEJORAR",'
        '"player_numbers":["31"],"title":"short Spanish title","coach_tip":"Spanish coaching tip",'
        '"keyframes":[{"tile_idx":5,"player_number":"31","x":212,"head_y":96,"feet_y":171}]}. '
        f"The image is {ZOOM_COLS} columns x {ZOOM_ROWS} rows of tiles, each exactly "
        f"{ZOOM_TILE_W}x{ZOOM_TILE_H} px, numbered 0-{ZOOM_TILES - 1} left to right then top to "
        "bottom; the number is printed in each tile's top-left badge. keyframes locate tracked "
        "players only, 2 to 4 per player, in tiles where the player is clearly visible: "
        "tile_idx is the tile number; x, head_y and feet_y are pixels INSIDE that tile "
        f"(x 0-{ZOOM_TILE_W}, y 0-{ZOOM_TILE_H}, origin at the tile's top-left corner): x is the "
        "player's horizontal center, head_y the top of the head, feet_y the sneakers. "
        "Omit a keyframe rather than guess."
    )
    overview = _vision_generate_json(settings, "audit", prompt, [zoom_path])
    if not isinstance(overview, dict) or type(overview.get("include_clip")) is not bool or "error" in overview:
        raise RuntimeError("Respuesta del localizador no válida: falta la decisión sobre el clip.")
    return overview


def _needs_verification(candidate: _Candidate, overview: dict) -> bool:
    return (
        candidate.score_increment or overview.get("possible_scoring") is True
        or overview.get("category") in {"TIRO_LIBRE", "DOBLE", "TRIPLE", "ASISTENCIA"}
        or any(overview.get(k) is not None for k in ("pass_yt_sec", "release_yt_sec", "make_yt_sec"))
    )


def _burst_centers(overview: dict, window: tuple[float, float]) -> list[float]:
    def moment(field):
        t = overview.get(field)
        return t if type(t) in (float, int) and math.isfinite(t) else None

    passed, release, make = (moment(k) for k in ("pass_yt_sec", "release_yt_sec", "make_yt_sec"))
    if passed is None and release is None and make is None:
        # Cover -6.3s to -0.3s continuously with 4 bursts of BURST_SEC=1.5s (±0.75s).
        return [window[1] - 5.55, window[1] - 4.05, window[1] - 2.55, window[1] - 1.05]
    if release is None:
        release = make - 0.8 if make is not None else window[1] - 2
        if passed is not None and make is None:
            release = passed + 1.2
    return [passed if passed is not None else release - 1.2, release, make if make is not None else release + 0.8]


def _verify_bursts(settings, roster, sheets, anchor=None):
    sheets = sorted(sheets, key=lambda s: s.first)
    prompt = (
        "Verify this ONE team scoring candidate using ONLY the attached ordered JPEG frame bursts, "
        "which are cropped/zoomed onto the offensive half attacking the team's basket. "
        "Tiles read left to right then top to bottom. F labels are absolute MP4 frame indices, "
        "not tile numbers. Frames inside a burst are consecutive; never infer a pass, identity or "
        "make across an ambiguous gap. Ignore unrelated possessions and scoreboard-only evidence.\n"
        f"Tracked roster:\n{roster}\n"
        "Cite the frame where the ball enters the basket and the point value. For the scorer, "
        "cite the release of THAT shot and the nearby frame showing the shooter's identity. For "
        "the assist, independently cite the pass, the passer's identity and confirm that this "
        "pass directly led to this made basket (the shooter's number may be unreadable). Match "
        "team, number and uniform details; proximity or the roster alone never identifies either role. "
        "Report untracked numbers too. Return null for missing or uncertain evidence, not guesses. "
        "If a decisive moment is outside the search window, specify earlier or later.\n"
        'Return JSON: {"basket_points":0|1|2|3,"make_frame":int|null,"release_frame":int|null,'
        '"scorer_number":string|null,"scorer_identity_frame":int|null,"pass_frame":int|null,'
        '"assist_number":string|null,"passer_identity_frame":int|null,"pass_leads_to_made_shot":bool,'
        '"search_direction":"earlier"|"later"|null}.'
    )
    if anchor is not None:
        prompt += f" Recheck only the same basket previously located at F{anchor}; cite that make frame."
    raw = _vision_generate_json(settings, "audit", prompt, [s.path for s in sheets])
    if not isinstance(raw, dict) or "error" in raw or not {"basket_points", "make_frame"} & raw.keys():
        raise RuntimeError("Respuesta de verificación visual no válida: falta el resultado de la canasta.")
    return raw


def _norm_jersey(value: object) -> str | None:
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    text = str(value).strip().lstrip("#").strip()
    return text if text.isascii() and text.isdigit() else None


def resolve_attribution(res: dict, tracked: set[str], sheets: list[FrameSheet]) -> dict:
    """Only credit explicit identities supported by submitted frames of the same play."""
    shown = {i for sheet in sheets for i in range(sheet.first, sheet.stop)}

    def reference(key):
        value = res.get(key)
        if isinstance(value, str):
            match = re.fullmatch(r"F?\s*(\d+)", value.strip(), flags=re.IGNORECASE)
            i = int(match[1]) if match else None
        else:
            i = value
        if type(i) is not int or i not in shown:
            return None
        # Keep validated references numeric for downstream audit consumers.
        res[key] = i
        return i

    def identity(role, action, field):
        identity_frame = reference(field)
        if action is None or identity_frame is None:
            return None
        # Identity must be traceable in uninterrupted frames up to the action.
        if all(i in shown for i in range(min(action, identity_frame), max(action, identity_frame) + 1)):
            return _norm_jersey(res.get(role))
        return None

    make, release, passed = (reference(k) for k in ("make_frame", "release_frame", "pass_frame"))
    points = res.get("basket_points")
    if isinstance(points, str) and re.fullmatch(r"[123]", points.strip()):
        points = int(points.strip())
    basket = points if make is not None and type(points) is int and points in {1, 2, 3} else 0
    scorer = assister = None
    if basket and release is not None and release < make:
        scorer = identity("scorer_number", release, "scorer_identity_frame")
    shot = release if basket and release is not None and release < make else make
    if basket and passed is not None and passed < shot and res.get("pass_leads_to_made_shot") is True:
        assister = identity("assist_number", passed, "passer_identity_frame")
    if assister is not None and assister == scorer:
        assister = None

    return {
        "player_numbers": [n for n in (scorer, assister) if n in tracked],
        "basket_points": basket,
        "scorer_number": scorer,
        "assist_number": assister,
        "is_direct_points": basket if scorer in tracked else 0,
        "is_assist": assister in tracked,
    }


# Distance covered per minute of a period, as estimated in the original manual analysis.
DISTANCE_M_PER_MIN = (112, 115, 118)  # low, central, high


def period_minutes(request: AnalyzeGameRequest, period_videos: list[dict]) -> dict[str, float]:
    """Real span in minutes of each requested period, clamped to what its video covers."""
    spans: dict[str, float] = {}
    for pinfo in period_videos:
        requested = next((p for p in request.periods if p.label == pinfo["label"]), None)
        if requested is None:
            continue
        try:
            video = FramePeriod.open(pinfo["path"], float(pinfo["yt_offset"]), requested)
            span = video.end - video.start
        except RuntimeError:
            span = requested.end_sec - requested.start_sec
        spans[pinfo["label"]] = max(0.0, span) / 60
    return spans


def played_minutes(request: AnalyzeGameRequest, period_videos: list[dict]) -> float | None:
    """Minutes of the periods the tracked players played: the real span of each period.

    Only known when the request lists the periods; a whole video also holds breaks and
    periods on the bench, so it gives no minutes at all.
    """
    if not request.periods:
        return None
    return round(sum(period_minutes(request, period_videos).values()), 1)


def compute_player_stats(
    players: list[PlayerProfile], plays: list[PlayEvent], minutes: float | None
) -> list[PlayerSummaryStats]:
    """Aggregate per-player stats from verified plays using explicit roles."""
    low, mid, high = (round(minutes * rate) if minutes else 0 for rate in DISTANCE_M_PER_MIN)
    stats = {
        p.number: PlayerSummaryStats(
            name=p.name,
            number=p.number,
            minutes_played=minutes,
            estimated_distance_m=mid,
            estimated_distance_low_m=low,
            estimated_distance_high_m=high,
        )
        for p in players
    }
    for play in plays:
        scorer = stats.get(play.scorer_number or "")
        if scorer and play.is_direct_points:
            scorer.points += play.is_direct_points
        assister = stats.get(play.assist_number or "")
        if assister and play.is_assist and play.basket_points:
            assister.assists += 1
            assister.points_created += play.basket_points
        for num in set(play.player_numbers):
            st = stats.get(num)
            if not st:
                continue
            if play.category == "REBOTE":
                st.rebounds += 1
            elif play.category == "DEFENSA":
                st.steals_blocks += 1
    return list(stats.values())


def _scoring_caption(roles, overview_category):
    scorer, assister = roles["scorer_number"], roles["assist_number"]
    if roles["is_direct_points"]:
        pts = roles["basket_points"]
        title = f"{'Tiro libre' if pts == 1 else 'Canasta'} de #{scorer}"
        if roles["is_assist"]:
            title += f" con asistencia de #{assister}"
        return {1: "TIRO_LIBRE", 2: "DOBLE", 3: "TRIPLE"}[pts], title
    if roles["is_assist"]:
        return "ASISTENCIA", f"Asistencia de #{assister}"
    if overview_category in ("REBOTE", "DEFENSA"):
        return overview_category, {"REBOTE": "Rebote", "DEFENSA": "Acción defensiva"}[overview_category]
    if roles["basket_points"] == 1:
        return "TIRO_LIBRE", "Tiro libre convertido"
    return "MEJORAR", "Secuencia ofensiva para revisar"


def _expanded_verdict(raw, roles, more, tracked, sheets):
    """A second search must not reuse unsent references or mix different baskets."""
    if not roles["basket_points"]:
        return more
    proven = {**raw, "scorer_number": roles["scorer_number"], "assist_number": roles["assist_number"]}
    if not roles["scorer_number"]:
        proven["release_frame"] = None
    new_roles = resolve_attribution(more, tracked, sheets)
    if more.get("make_frame") != raw["make_frame"] or new_roles["basket_points"] != roles["basket_points"]:
        return proven
    for role, fields in (
        ("scorer_number", ("release_frame", "scorer_identity_frame")),
        ("assist_number", ("pass_frame", "passer_identity_frame", "pass_leads_to_made_shot")),
    ):
        if roles[role] and new_roles[role] and roles[role] != new_roles[role]:
            proven[role] = None
        elif not roles[role] and new_roles[role]:
            proven.update({k: more[k] for k in (role, *fields)})
    return proven


@dataclass
class _Audited:
    event: dict
    include: bool
    make_frame: int | None
    note: str | None
    evidence_filenames: list[str] = field(default_factory=list)


def _audit_candidate(settings, video, label, sec, candidate, roster, tracked, zoom_dir):
    end = min(video.end, max(sec, video.start + 1))
    # The PR #20 overview ends on the candidate: include that frame, not the next one.
    stop = video.time(math.floor((end - video.offset) * video.fps + 1e-8) + 1)
    window = (max(video.start, end - 12), min(video.end, stop))
    base = zoom_dir / f"{label}_{sec}.jpg"

    grids: list[ZoomGrid | None] = []
    evidence_filenames: list[str] = []

    def locate(w, path):
        if candidate.rim_xy is not None:
            grids.append(build_zoom_grid(video, w, candidate.direction, path, candidate.rim_xy))
        else:
            grids.append(build_zoom_grid(video, w, candidate.direction, path))
        result = _locate_play(settings, label, sec, candidate, roster, path)
        evidence_filenames.append(path.name)
        return result

    overview = locate(window, base)
    views = [(window, overview)]
    start, event_time = window[0], sec
    make_frame = None
    note = None
    roles = resolve_attribution({}, tracked, [])
    category = overview.get("category", "MEJORAR")
    title = overview.get("title", f"Jugada {label}")
    tip = overview.get("coach_tip", "Mantener visión periférica.")
    included = overview.get("include_clip") is True
    if _needs_verification(candidate, overview):
        font = load_cross_platform_font(17, bold=True)
        sheets: list[FrameSheet] = []

        def gather(w, view):
            args = (candidate.direction, candidate.rim_xy) if candidate.rim_xy is not None else (candidate.direction,)
            sheets.extend(
                build_bursts(
                    video, w, _burst_centers(view, w), base, _cancel_check.get(), font,
                    *args,
                )
            )

        def expand(direction):
            extra = ((max(video.start, window[0] - 12), window[0]) if direction == "earlier"
                     else (window[1], min(video.end, window[1] + 12)))
            first, stop = video.indices(extra)
            if first >= stop:
                return False
            view = locate(extra, base.with_stem(f"{base.stem}_expanded"))
            views.append((extra, view))
            gather(extra, view)
            return True

        def gather_tail(tail_start: float) -> bool:
            if tail_start >= window[1] - 0.25:
                return False
            span = window[1] - tail_start
            n_centers = max(1, math.ceil(span / 1.5))
            centers = [min(window[1] - 0.75, tail_start + 0.75 + 1.5 * i) for i in range(n_centers)]
            before = len(sheets)
            args = (candidate.direction, candidate.rim_xy) if candidate.rim_xy is not None else (candidate.direction,)
            sheets.extend(
                build_bursts(
                    video, (tail_start, window[1]), centers, base, _cancel_check.get(), font,
                    *args,
                )
            )
            return len(sheets) > before

        gather(window, overview)
        direction = overview.get("search_direction")
        if direction not in ("earlier", "later"):
            for key in ("make_yt_sec", "release_yt_sec", "pass_yt_sec"):
                t = overview.get(key)
                if type(t) in (int, float) and math.isfinite(t) and not window[0] <= t <= window[1]:
                    direction = "earlier" if t < window[0] else "later"
                    break
        expanded = direction in ("earlier", "later") and expand(direction)
        context = f"{roster}\nPeriod {label}, candidate YT {sec}s, attacking {candidate.direction}."

        def verify(anchor=None):
            result = _verify_bursts(settings, context, sheets, anchor)
            evidence_filenames.extend(s.path.name for s in sheets)
            return result

        raw = verify()
        roles = resolve_attribution(raw, tracked, sheets)
        direction = raw.get("search_direction")
        _, stop_win = video.indices(window)
        max_stop = max((s.stop for s in sheets), default=stop_win)
        missing_pre_scoreboard_tail = (
            candidate.score_increment
            and not roles["basket_points"]
            and bool(sheets)
            and direction != "earlier"
            and max_stop < stop_win - round(1.5 * video.fps)
        )
        if missing_pre_scoreboard_tail and gather_tail(video.time(max_stop)):
            more = verify()
            raw = _expanded_verdict(raw, roles, more, tracked, sheets)
            roles = resolve_attribution(raw, tracked, sheets)
        else:
            if direction not in ("earlier", "later") and candidate.score_increment and not roles["basket_points"]:
                direction = "earlier"  # A delayed scoreboard often places the play before the locator.
            if candidate.score_increment and direction == "later":
                direction = None  # Scoreboard increments follow the basket; don't jump past sec.
            if not expanded and direction in ("earlier", "later"):
                if not roles["basket_points"] and len(sheets) > 4:
                    # Keep boundary sheets only so Pass 2 does not re-upload 15+ empty sheets.
                    sheets[:] = [sheets[0], sheets[-1]]
                if expand(direction):
                    anchor = raw.get("make_frame") if roles["basket_points"] else None
                    more = verify(anchor)
                    raw = _expanded_verdict(raw, roles, more, tracked, sheets)
                    roles = resolve_attribution(raw, tracked, sheets)

        scorer, assister = roles["scorer_number"], roles["assist_number"]
        refs = []
        if roles["basket_points"]:
            make_frame = raw["make_frame"]
            refs.append(make_frame)
            make_time = video.time(make_frame)
            if not window[0] <= make_time <= window[1]:
                event_time = int(make_time)
        if scorer:
            refs.extend([raw["release_frame"], raw["scorer_identity_frame"]])
        if assister:
            refs.extend([raw["pass_frame"], raw["passer_identity_frame"]])
        if refs:
            start = min(start, video.time(min(refs)))
            end = max(end, video.time(max(refs)) + 1 / video.fps)
        note = "; ".join((
            f"{label} YT {format_mmss(sec)}: " + (f"canasta F{refs[0]}" if refs else "entrada de balón o valor no verificables"),
            f"anotador #{scorer} (lanzamiento F{raw['release_frame']}, identidad F{raw['scorer_identity_frame']})"
            if scorer else "sin anotador: no se acredita lanzamiento e identidad en la canasta",
            f"asistente #{assister} (pase F{raw['pass_frame']}, identidad F{raw['passer_identity_frame']})"
            if assister else "sin asistencia: no se acredita un pase identificable que conduce a la canasta",
        ))
        included |= bool(roles["player_numbers"])
        category, title = _scoring_caption(roles, category)
        tip = "Observa la posición de los jugadores y las líneas de pase."

    if note is None or not roles["basket_points"] or category in ("DEFENSA", "REBOTE"):
        roles["player_numbers"] = list(dict.fromkeys(
            n for raw in overview.get("player_numbers", []) or [] if (n := _norm_jersey(raw)) in tracked
        ))
    clip_end = min(video.end, end + 3)
    keyframes = []
    for ((a, b), view), grid in zip(views, grids):
        for t, number, x, head, feet in tile_keyframes(view.get("keyframes"), grid):
            if number in roles["player_numbers"] and max(a, start) <= t < min(b, clip_end):
                keyframes.append(PlayerKeyframe(t_sec=t - start, player_number=number,
                                                x_px=x, head_y=head, feet_y=feet))
    return _Audited(dict(
        yt_sec=event_time, yt_timestamp=format_mmss(event_time), category=category, title=title,
        coach_tip=tip, clip_start_sec=start - video.offset, clip_duration_sec=clip_end - start,
        keyframes=keyframes, **roles,
    ), included, make_frame, note, list(dict.fromkeys(evidence_filenames)))


def _merge_same_basket(hits: list[_Audited], tracked: set[str]) -> dict:
    """Multiple scan anchors may resolve to exactly the same made frame within a period."""
    events = [hit.event for hit in hits]
    merged = dict(events[0])

    def agreed(key):
        values = {e[key] for e in events if e[key] is not None}
        return next(iter(values)) if len(values) == 1 else None

    points = agreed("basket_points") or 0
    scorer, assister = agreed("scorer_number"), agreed("assist_number")
    if not points:
        scorer = assister = None
    if scorer == assister:
        assister = None
    merged.update(basket_points=points, scorer_number=scorer, assist_number=assister,
                  is_direct_points=points if scorer in tracked else 0, is_assist=assister in tracked,
                  player_numbers=[n for n in (scorer, assister) if n in tracked])
    merged["category"], merged["title"] = _scoring_caption(merged, merged["category"])
    if merged["category"] in ("DEFENSA", "REBOTE"):
        merged["player_numbers"] = list(dict.fromkeys(
            n for e in events if e["category"] == merged["category"] for n in e["player_numbers"]
        ))
    start = min(e["clip_start_sec"] for e in events)
    end = max(e["clip_start_sec"] + e["clip_duration_sec"] for e in events)
    merged.update(clip_start_sec=start, clip_duration_sec=end - start, keyframes=[
        k.model_copy(update={"t_sec": k.t_sec + e["clip_start_sec"] - start})
        for e in events for k in e["keyframes"] if k.player_number in merged["player_numbers"]
    ])
    return merged


def _audit_with_gemini(
    settings: Settings,
    request: AnalyzeGameRequest,
    period_videos: list[dict],
    storyboards: dict[str, list[Path]],
    job_dir: Path,
    on_progress: ProgressCallback,
) -> tuple[list[PlayEvent], list[PlayerSummaryStats], list[str], list[CandidateAudit]]:
    """Scan storyboards, locate plays in rim overviews, then verify possible scoring roles."""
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
    reviewed: list[CandidateAudit] = []

    for idx, pinfo in enumerate(period_videos, start=1):
        label = pinfo["label"]
        sheets = storyboards.get(label, [])
        if not sheets:
            continue

        candidates, scan_notes = _scan_period_batches(
            settings,
            request,
            label,
            float(pinfo["yt_offset"]),
            sheets,
            idx,
            len(period_videos),
            on_progress,
            job_dir=job_dir,
        )
        audit_notes.extend(scan_notes)
        if not candidates:
            continue
        requested = next((p for p in request.periods if p.label == label), None)
        video = FramePeriod.open(pinfo["path"], pinfo["yt_offset"], requested)
        first, stop = video.indices((video.start, video.end))
        # Storyboard badges round to whole seconds, including the first/last partial second.
        candidate_secs = sorted(s for s in candidates if first < stop
                                and round(video.time(first)) <= s <= round(video.time(stop - 1)))
        total_cands = len(candidate_secs)
        if not total_cands:
            continue

        def audit_one(sec: int) -> _Audited:
            saved = _checkpoint(job_dir, f"audit-{idx}-{sec}")
            if saved.exists():
                hit = _Audited(**_load_checkpoint(saved))
                hit.event["keyframes"] = [PlayerKeyframe.model_validate(k) for k in hit.event["keyframes"]]
                return hit
            hit = _audit_candidate(settings, video, label, sec, candidates[sec], roster_desc,
                                   tracked_numbers, zoom_dir)
            if hit.include:
                # Final clip IDs are assigned after candidates for the same basket are merged.
                PlayEvent(play_id=f"{label}_{sec}", period=label, **hit.event)
            _save_checkpoint(saved, TypeAdapter(_Audited).dump_python(hit, mode="json"))
            return hit

        stage2_results = {}
        on_progress(
            JobStage.AUDITING, _audit_progress_pct(idx, len(period_videos), 0.5),
            f"Revisando {total_cands} jugadas en {label}...",
        )
        pool = ThreadPoolExecutor(max_workers=min(2, total_cands))
        try:
            fut_map = {
                pool.submit(copy_context().run, audit_one, sec): sec
                for sec in candidate_secs
            }
            for done_count, fut in enumerate(as_completed(fut_map), start=1):
                yt_sec = fut_map[fut]
                stage2_results[yt_sec] = fut.result()
                pct = _audit_progress_pct(idx, len(period_videos), 0.5 + 0.5 * done_count / total_cands)
                on_progress(
                    JobStage.AUDITING,
                    pct,
                    f"Jugada revisada {done_count}/{total_cands} en {label} (YT {format_mmss(yt_sec)}).",
                )
        finally:
            pool.shutdown(wait=True, cancel_futures=True)

        groups: dict[tuple[str, int], list[int]] = {}
        for sec in candidate_secs:
            hit = stage2_results[sec]
            if hit.note:
                audit_notes.append(hit.note)
            key = ("make", hit.make_frame) if hit.make_frame is not None else ("candidate", sec)
            groups.setdefault(key, []).append(sec)
        for c_idx, secs in enumerate(groups.values(), start=1):
            hits = [stage2_results[sec] for sec in secs]
            result = hits[0].event if len(hits) == 1 else _merge_same_basket(hits, tracked_numbers)
            included = any(hit.include for hit in hits)
            play_id = f"{label}_{c_idx:02d}"
            if included:
                if len(hits) > 1:
                    audit_notes.append(
                        f"{label} F{hits[0].make_frame}: {len(hits)} candidatas corresponden a una "
                        "sola canasta; solo se conservan atribuciones compatibles."
                    )
                all_plays.append(PlayEvent(play_id=play_id, period=label, **result))
            reviewed.append(CandidateAudit(
                period=label,
                yt_sec=result["yt_sec"],
                yt_timestamp=result["yt_timestamp"],
                scan_secs=secs,
                origin="MARCADOR" if any(candidates[s].score_increment for s in secs) else "JUGADA",
                verified=any(hit.note is not None for hit in hits),
                basket_points=result["basket_points"],
                scorer_number=result["scorer_number"],
                assist_number=result["assist_number"],
                make_frame=hits[0].make_frame,
                evidence_filenames=list(dict.fromkeys(
                    filename for hit in hits for filename in hit.evidence_filenames
                )),
                included=included,
                play_id=play_id if included else None,
            ))

    stats = compute_player_stats(request.players, all_plays, played_minutes(request, period_videos))
    return all_plays, stats, audit_notes, reviewed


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


SUMMARY_MAX_ITEMS = 3
SUMMARY_MAX_CHARS = 600
ITEM_MAX_CHARS = 160


def _player_plays(plays: list[PlayEvent], number: str) -> list[PlayEvent]:
    return [p for p in plays
            if number in p.player_numbers or number in (p.scorer_number, p.assist_number)]


def _play_line(play: PlayEvent, number: str) -> str:
    if play.scorer_number == number and play.is_direct_points:
        role = f"anotó {play.basket_points} pts"
    elif play.assist_number == number and play.is_assist:
        role = "asistió"
    else:
        role = "participó"
    return (f"- id {play.play_id} | período {play.period} | {play.category} | {role} | "
            f"{play.title} | consejo: {play.coach_tip}")


def summarize_players(
    settings: Settings,
    request: AnalyzeGameRequest,
    period_videos: list[dict],
    plays: list[PlayEvent],
    stats: list[PlayerSummaryStats],
) -> list[str]:
    """Write a short description of each tracked player's analyzed periods.

    One text-only call to the audit model, fed only the verified plays and numbers. Every
    strength and improvement must rest on that player's verified plays (play ids, used as
    evidence only and never shown); anything else is dropped. Returns audit notes; a failed
    call leaves the summaries empty instead of failing the finished analysis.
    """
    by_number = {s.number: s for s in stats}
    evidence = {s.number: _player_plays(plays, s.number) for s in stats}
    if not any(evidence.values()):
        return []
    minutes = period_minutes(request, period_videos)
    periods = ", ".join(
        f"{label} ({minutes[label]:.1f} min)" if label in minutes else label
        for label in (p["label"] for p in period_videos)
    )
    blocks = []
    for p in request.players:
        st = by_number[p.number]
        lines = "\n".join(_play_line(play, p.number) for play in evidence[p.number])
        blocks.append(
            f"Player #{p.number} {p.name} ({p.position}): {st.points} pts, {st.assists} assists, "
            f"{st.points_created} points created, {st.rebounds} rebounds, "
            f"{st.steals_blocks} steals/blocks.\nVerified plays:\n{lines or '- none'}"
        )
    prompt = (
        "You are a youth basketball coach writing the post-game summary for each tracked player, "
        f"covering only the analyzed periods: {periods}. Team: {request.team_name_on_scoreboard}.\n"
        "Use ONLY the numbers and verified plays below. Do not mention anything they do not show "
        "(no minutes, distance or stats that are not listed, no guesses about the rest of the game).\n\n"
        + "\n\n".join(blocks) +
        "\n\nFor each player write in Spanish, addressed to the coach and parents:\n"
        f"- summary: 2 to 4 sentences describing how the player played across these periods "
        f"(max {SUMMARY_MAX_CHARS} characters). Do not cite play ids or timestamps.\n"
        f"- strengths and improvements: up to {SUMMARY_MAX_ITEMS} each, one short general sentence "
        f"(max {ITEM_MAX_CHARS} characters) about a pattern, not a single frame. Back each one with "
        "the ids of that player's verified plays it is based on (evidence only, not shown). "
        "Improvements come from MEJORAR plays and coach tips. Leave a list empty without evidence.\n"
        'Return JSON: {"players":[{"number":"31","summary":"...",'
        '"strengths":[{"text":"...","play_ids":["P2_01"]}],'
        '"improvements":[{"text":"...","play_ids":["P2_05"]}]}]}'
    )
    try:
        res = _vision_generate_json(settings, "audit", prompt, [])
        entries = res.get("players") if isinstance(res, dict) else None
        if not isinstance(entries, list):
            raise ValueError("falta la lista de jugadores")
    except (RuntimeError, ValueError, KeyError, IndexError, TypeError, httpx.HTTPError) as exc:
        return [f"No se pudo redactar el resumen por jugador: {exc}"]

    def items(raw: object, allowed: set[str]) -> list[str]:
        out = []
        for item in raw if isinstance(raw, list) else []:
            if len(out) == SUMMARY_MAX_ITEMS or not isinstance(item, dict):
                continue
            text, ids = item.get("text"), item.get("play_ids")
            if (isinstance(text, str) and 0 < len(text.strip()) <= ITEM_MAX_CHARS
                    and isinstance(ids, list) and ids
                    and all(isinstance(i, str) and i in allowed for i in ids)):
                out.append(text.strip())
        return out

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        number = _norm_jersey(entry.get("number"))
        st = by_number.get(number or "")
        if st is None or not evidence[st.number]:
            continue  # no verified plays: nothing to describe without inventing
        allowed = {play.play_id for play in evidence[st.number]}
        summary = entry.get("summary")
        if isinstance(summary, str) and 0 < len(summary.strip()) <= SUMMARY_MAX_CHARS:
            st.summary = summary.strip()
        st.strengths = items(entry.get("strengths"), allowed)
        st.improvements = items(entry.get("improvements"), allowed)
    return []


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
        saved = _checkpoint(job_dir, f"clip-{idx}")
        if saved.exists():
            annotated_paths.append(_saved_artifact(ann_mp4))
            play.clip_filename = ann_mp4.name
            continue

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
            draw.text((26, 17), play.category.replace("_", " "), fill=(10, 15, 28), font=font_tip)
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
        _save_checkpoint(saved, ann_mp4.name)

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
    saved = _checkpoint(job_dir, "master")
    if saved.exists():
        _saved_artifact(master_path)
        return master_name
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
    _save_checkpoint(saved, master_name)
    return master_name


def run_full_pipeline(
    job_id: str,
    request: AnalyzeGameRequest,
    settings: Settings,
    on_progress: ProgressCallback,
) -> GameSummary:
    """Execute the end-to-end basketball scouting pipeline for one game."""
    from app.media import build_clip_preview

    job_dir = settings.data_dir / "jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    period_videos = prepare_period_videos(request, job_dir, settings, on_progress)
    audit = _checkpoint(job_dir, "analysis")
    result_type = TypeAdapter(tuple[list[PlayEvent], list[PlayerSummaryStats], list[str], list[CandidateAudit]])
    if audit.exists():
        plays, stats, notes, reviewed = result_type.validate_json(audit.read_bytes())
    else:
        storyboards = build_storyboards(period_videos, job_dir, on_progress)
        plays, stats, notes, reviewed = _audit_with_gemini(
            settings, request, period_videos, storyboards, job_dir, on_progress
        )
        on_progress(JobStage.AUDITING, 71, "Redactando el resumen de cada jugador...")
        notes.extend(summarize_players(settings, request, period_videos, plays, stats))
        _save_checkpoint(audit, result_type.dump_python((plays, stats, notes, reviewed), mode="json"))
    youtube_id = extract_youtube_id(request.source)
    on_progress(JobStage.RENDERING, 72, "Preparando los clips anotados...")
    master_name = render_annotated_clips(
        period_videos, request.players, plays, job_dir, settings.ffmpeg_bin, on_progress,
        youtube_source=youtube_id is not None,
    )
    preview_name = build_clip_preview(job_dir / "clips_annotated", plays)

    return GameSummary(
        game_id=job_id,
        title=request.title,
        source=request.source,
        youtube_id=youtube_id,
        periods_analyzed=[p["label"] for p in period_videos],
        player_stats=stats,
        plays=plays,
        scoring_audit_notes=notes,
        candidate_audit=reviewed,
        master_video_filename=master_name,
        preview_filename=preview_name,
    )
