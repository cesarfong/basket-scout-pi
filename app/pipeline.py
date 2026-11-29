"""OS-agnostic basketball vision, download, audit, and annotation pipeline."""

from __future__ import annotations

import base64
import json
import math
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Callable
from urllib.parse import parse_qs, urlparse

import httpx

if TYPE_CHECKING:
    from PIL import ImageFont

from app.config import Settings
from app.models import (
    AnalyzeGameRequest,
    GameSummary,
    JobStage,
    PeriodRange,
    PlayEvent,
    PlayerKeyframe,
    PlayerProfile,
    PlayerSummaryStats,
)

ProgressCallback = Callable[[JobStage, int, str], None]


def extract_youtube_id(source: str) -> str | None:
    """Extract a YouTube video ID from standard watch, short, or live URLs."""
    parsed = urlparse(source)
    host = parsed.netloc.lower()
    if "youtu.be" in host:
        return parsed.path.strip("/").split("/")[0] or None
    if "youtube.com" in host:
        if parsed.path == "/watch":
            return parse_qs(parsed.query).get("v", [None])[0]
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and parts[0] in {"live", "shorts", "embed"}:
            return parts[1]
    return None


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


def parse_m3u8(m3u8_url: str) -> list[tuple[float, str]]:
    """Parse an HLS media playlist into (duration_sec, segment_url) tuples."""
    resp = httpx.get(m3u8_url, timeout=30, follow_redirects=True)
    resp.raise_for_status()
    segments: list[tuple[float, str]] = []
    cur_dur = 0.0
    for line in resp.text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            cur_dur = float(line.split(":", 1)[1].split(",", 1)[0])
        elif line and not line.startswith("#"):
            segments.append((cur_dur, line))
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

    def fetch(item: tuple[int, str]) -> tuple[int, bytes]:
        idx, url = item
        # YouTube's CDN answers some segment requests with a 302 to another host.
        with httpx.Client(timeout=30, follow_redirects=True) as client:
            r = client.get(url)
            r.raise_for_status()
            return idx, r.content

    with ThreadPoolExecutor(max_workers=24) as pool:
        results = list(pool.map(fetch, selected))
    results.sort(key=lambda pair: pair[0])

    with out_ts.open("wb") as fh:
        for _, chunk in results:
            fh.write(chunk)
    return first_offset


def prepare_period_videos(
    request: AnalyzeGameRequest,
    job_dir: Path,
    ffmpeg_bin: str,
    on_progress: ProgressCallback,
) -> list[dict]:
    """Download or slice period MP4 files in an OS-agnostic way."""
    dl_dir = job_dir / "downloads"
    dl_dir.mkdir(parents=True, exist_ok=True)
    source_path = Path(request.source)

    periods = request.periods or [PeriodRange(label="FULL", start_sec=0, end_sec=7200)]
    outputs: list[dict] = []

    if source_path.is_file():
        on_progress(JobStage.DOWNLOADING, 15, f"Procesando archivo local: {source_path.name}")
        for idx, p in enumerate(periods, start=1):
            out_mp4 = dl_dir / f"{p.label}.mp4"
            if len(periods) == 1 and p.start_sec == 0:
                outputs.append(
                    {"label": p.label, "path": source_path, "yt_offset": 0.0}
                )
            else:
                cmd = [
                    ffmpeg_bin,
                    "-y",
                    "-ss",
                    str(p.start_sec),
                    "-to",
                    str(p.end_sec),
                    "-i",
                    str(source_path),
                    "-c",
                    "copy",
                    str(out_mp4),
                ]
                subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                outputs.append(
                    {"label": p.label, "path": out_mp4, "yt_offset": float(p.start_sec)}
                )
            pct = 10 + int(15 * idx / len(periods))
            on_progress(JobStage.DOWNLOADING, pct, f"Preparado período {p.label}")
        return outputs

    on_progress(JobStage.DOWNLOADING, 8, "Obteniendo manifiesto HLS 720p de YouTube...")
    import yt_dlp

    ydl_opts = {"quiet": True, "no_warnings": True}
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(request.source, download=False)

    formats = info.get("formats", [])
    v_fmt = next((f for f in formats if f.get("format_id") == "232"), None)
    a_fmt = next((f for f in formats if f.get("format_id") == "234-1"), None) or next(
        (f for f in formats if str(f.get("format_id", "")).startswith("234")), None
    )

    if not v_fmt:
        raise RuntimeError("No se encontró el stream HLS 720p (format 232) para este video.")

    v_segs = parse_m3u8(v_fmt["url"])
    a_segs = parse_m3u8(a_fmt["url"]) if a_fmt else None

    for idx, p in enumerate(periods, start=1):
        out_mp4 = dl_dir / f"{p.label}_{p.start_sec}_{p.end_sec}.mp4"
        if out_mp4.is_file() and out_mp4.stat().st_size > 1_000_000:
            outputs.append({"label": p.label, "path": out_mp4, "yt_offset": float(p.start_sec)})
            continue

        on_progress(
            JobStage.DOWNLOADING,
            10 + int(15 * (idx - 1) / len(periods)),
            f"Descargando {p.label} ({format_mmss(p.start_sec)} - {format_mmss(p.end_sec)})...",
        )
        v_ts = dl_dir / f"{p.label}_v.ts"
        a_ts = dl_dir / f"{p.label}_a.ts"
        offset = _download_segments(v_segs, p.start_sec, p.end_sec, v_ts)
        cmd = [ffmpeg_bin, "-y", "-i", str(v_ts)]
        if a_segs:
            _download_segments(a_segs, p.start_sec, p.end_sec, a_ts)
            cmd.extend(["-i", str(a_ts), "-map", "0:v:0", "-map", "1:a:0"])
        cmd.extend(["-c", "copy", "-movflags", "+faststart", str(out_mp4)])
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        v_ts.unlink(missing_ok=True)
        a_ts.unlink(missing_ok=True)
        outputs.append({"label": p.label, "path": out_mp4, "yt_offset": offset})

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
    font = load_cross_platform_font(20, bold=True)
    result: dict[str, list[Path]] = {}

    for p_idx, pinfo in enumerate(period_videos, start=1):
        label = pinfo["label"]
        cap = cv2.VideoCapture(str(pinfo["path"]))
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        duration = total_frames / fps
        yt_offset = pinfo["yt_offset"]

        tiles: list[Image.Image] = []
        t = 0.0
        while t < duration:
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(t * fps))
            ok, frame = cap.read()
            if not ok:
                break
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            thumb = Image.fromarray(rgb).resize((480, 270), Image.Resampling.BILINEAR)
            draw = ImageDraw.Draw(thumb)
            badge = f"YT {format_mmss(yt_offset + t)} | +{format_mmss(t)}"
            draw.rectangle([6, 6, 250, 34], fill=(15, 23, 42))
            draw.text((12, 9), badge, fill=(255, 210, 60), font=font)
            tiles.append(thumb)
            t += interval_sec
        cap.release()

        sheets: list[Path] = []
        for s_idx in range(0, len(tiles), 20):
            batch = tiles[s_idx : s_idx + 20]
            sheet = Image.new("RGB", (1920, 1350), (10, 15, 28))
            for idx, tile in enumerate(batch):
                r, c = divmod(idx, 4)
                sheet.paste(tile, (c * 480, r * 270))
            out_path = sb_root / f"{label}_sheet_{s_idx // 20 + 1:02d}.jpg"
            sheet.save(out_path, quality=85)
            sheets.append(out_path)
        result[label] = sheets
        pct = 28 + int(14 * p_idx / len(period_videos))
        on_progress(JobStage.STORYBOARDS, pct, f"Storyboards listos para {label} ({len(sheets)} hojas)")

    return result


def build_zoom_grid(
    video_path: Path,
    yt_offset: float,
    yt_sec: int,
    attack_direction: str,
    out_path: Path,
) -> Path:
    """Create a 3x3 2.5x-zoomed offensive rim sequence around a scoreboard change."""
    import cv2
    from PIL import Image, ImageDraw

    cap = cv2.VideoCapture(str(video_path))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or 1280
    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or 720
    font = load_cross_platform_font(22, bold=True)

    rel_end = max(1.0, yt_sec - yt_offset)
    rel_start = max(0.0, rel_end - 8.0)
    crop_w = int(width * 0.65)
    x0 = 0 if attack_direction.upper() == "LEFT" else max(0, width - crop_w)
    x1 = x0 + crop_w

    sheet = Image.new("RGB", (1920, 1080), (10, 15, 28))
    for i in range(9):
        t = rel_start + i * (8.0 / 8.0)
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(t * fps))
        ok, frame = cap.read()
        if not ok:
            continue
        cropped = frame[0:height, x0:x1]
        rgb = cv2.cvtColor(cropped, cv2.COLOR_BGR2RGB)
        tile = Image.fromarray(rgb).resize((640, 360), Image.Resampling.BICUBIC)
        draw = ImageDraw.Draw(tile)
        draw.rectangle([8, 8, 220, 38], fill=(15, 23, 42))
        draw.text((14, 11), f"YT {format_mmss(yt_offset + t)}", fill=(56, 189, 248), font=font)
        r, c = divmod(i, 3)
        sheet.paste(tile, (c * 640, r * 360))
    cap.release()
    sheet.save(out_path, quality=88)
    return out_path


def _gemini_generate_json(
    api_key: str,
    model: str,
    prompt: str,
    image_paths: list[Path],
) -> dict:
    """Call Gemini generateContent REST API with inline images and JSON schema."""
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
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }
    resp = httpx.post(
        url,
        json=payload,
        headers={"x-goog-api-key": api_key},
        timeout=180,
    )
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


SCAN_SHEETS_PER_CALL = 6
STORYBOARD_TILES_PER_SHEET = 20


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
) -> tuple[dict[int, str], list[str]]:
    """Scan every storyboard sheet of a period in batches with the scan model.

    Returns candidate YouTube seconds mapped to the rim attacked in their batch, plus
    audit notes. Each batch keeps its own attack direction, so a full-game video that
    switches rims at halftime is still zoomed on the correct side.
    """
    sheet_span = STORYBOARD_TILES_PER_SHEET * interval_sec
    batches = [
        sheets[i : i + SCAN_SHEETS_PER_CALL] for i in range(0, len(sheets), SCAN_SHEETS_PER_CALL)
    ]
    direction_by_sec: dict[int, str] = {}
    spans: list[tuple[float, float, str]] = []

    for b_idx, batch in enumerate(batches):
        start = yt_offset + b_idx * SCAN_SHEETS_PER_CALL * sheet_span
        end = start + len(batch) * sheet_span
        pct = 45 + int(15 * ((period_idx - 1) + b_idx / len(batches)) / n_periods)
        on_progress(
            JobStage.AUDITING,
            pct,
            f"Detectando dirección de aro y canastas en {label} "
            f"(YT {format_mmss(start)}–{format_mmss(end)})...",
        )
        prompt = (
            f"Analyze these basketball storyboard contact sheets for period {label}, "
            f"covering YouTube time {format_mmss(start)} to {format_mmss(end)}.\n"
            f"Team on scoreboard: {request.team_name_on_scoreboard}.\n"
            "Each tile is labeled with its YouTube timestamp (YT MM:SS).\n"
            "Return JSON with keys:\n"
            '  "attack_direction": "LEFT" or "RIGHT" (which rim the team attacks),\n'
            '  "scoreboard_increments_yt_sec": [integer YouTube seconds when team score increases],\n'
            '  "notable_hustle_yt_sec": [up to 3 integer YouTube seconds for key rebounds/steals/coachable mistakes].'
        )
        res = _gemini_generate_json(
            settings.gemini_api_key, settings.gemini_scan_model, prompt, batch
        )
        direction = str(res.get("attack_direction", "RIGHT")).upper()
        if direction not in {"LEFT", "RIGHT"}:
            direction = "RIGHT"
        spans.append((start, end, direction))
        raw = list(res.get("scoreboard_increments_yt_sec", []) or []) + list(
            res.get("notable_hustle_yt_sec", []) or []
        )
        for sec in raw:
            if isinstance(sec, (int, float)) and not isinstance(sec, bool):
                direction_by_sec.setdefault(int(sec), direction)

    if len({d for _, _, d in spans}) <= 1:
        notes = [f"{label}: equipo ataca aro {spans[0][2]}"] if spans else []
    else:
        notes = [
            f"{label} (YT {format_mmss(a)}–{format_mmss(b)}): equipo ataca aro {d}"
            for a, b, d in spans
        ]
    return direction_by_sec, notes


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
) -> tuple[list[PlayEvent], list[PlayerSummaryStats], list[str]]:
    """Run two-stage Gemini Vision audit (storyboards -> 2.5x zoomed rim verification)."""
    if not settings.gemini_api_key or settings.gemini_api_key == "your_gemini_api_key_here":
        raise RuntimeError(
            "GEMINI_API_KEY no está configurada en .env. Agrégala para ejecutar el análisis visual."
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

    for idx, pinfo in enumerate(period_videos, start=1):
        label = pinfo["label"]
        sheets = storyboards.get(label, [])
        if not sheets:
            continue

        direction_by_sec, scan_notes = _scan_period_batches(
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

        for c_idx, yt_sec in enumerate(candidate_secs, start=1):
            direction = direction_by_sec[yt_sec]
            zoom_path = zoom_dir / f"{label}_{yt_sec}.jpg"
            build_zoom_grid(pinfo["path"], pinfo["yt_offset"], yt_sec, direction, zoom_path)

            stage2_prompt = (
                "You are an expert youth basketball video scout. Inspect this 3x3 2.5x-zoomed sequence "
                f"from period {label} around YT {format_mmss(yt_sec)} (attacking {direction}).\n"
                f"Tracked players:\n{roster_desc}\n\n"
                "NEVER confuse an assist/pass with a shot made by the tracked player. "
                "Verify shoes, socks, and jersey number.\n"
                "Report who released the made shot (scorer_number) and who delivered the "
                "assisting pass (assist_number), tracked or not; use null when the frames "
                "do not clearly show it.\n"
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
                '  "keyframes": [{"t_sec": 2.0, "player_number": "31", "x_px": 640, "head_y": 280, "feet_y": 420}]\n'
                '}'
            )
            res = _gemini_generate_json(
                settings.gemini_api_key, settings.gemini_audit_model, stage2_prompt, [zoom_path]
            )
            if not res.get("include_clip", False):
                continue

            rel_end = max(1.0, yt_sec - pinfo["yt_offset"])
            clip_start = max(0.0, rel_end - 9.0)
            kfs = [
                PlayerKeyframe(
                    t_sec=float(k.get("t_sec", 2.0)),
                    player_number=str(k.get("player_number", request.players[0].number)),
                    x_px=int(k.get("x_px", 640)),
                    head_y=int(k.get("head_y", 280)),
                    feet_y=int(k.get("feet_y", 420)),
                )
                for k in res.get("keyframes", [])
            ]
            roles = resolve_attribution(res, tracked_numbers)
            if roles["basket_points"] and roles["scorer_number"] is None:
                audit_notes.append(
                    f"{label} YT {format_mmss(yt_sec)}: canasta sin anotador verificado; "
                    "no suma puntos a nadie."
                )
            all_plays.append(
                PlayEvent(
                    play_id=f"{label}_{c_idx:02d}",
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
                    clip_duration_sec=12.0,
                    keyframes=kfs,
                )
            )

    stats = compute_player_stats(request.players, all_plays, len(period_videos))
    return all_plays, stats, audit_notes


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

        subprocess.run(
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
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        cap = cv2.VideoCapture(str(raw_mp4))
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or 1280
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or 720
        writer = cv2.VideoWriter(
            str(tmp_silent), cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h)
        )

        kfs_by_player: dict[str, list[PlayerKeyframe]] = {}
        for kf in play.keyframes:
            kfs_by_player.setdefault(kf.player_number, []).append(kf)

        f_idx = 0
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            t_rel = f_idx / fps

            # Pulsing tracking arrows and floor rings for each player in the play
            for p_num, kfs in kfs_by_player.items():
                pos = _interpolate_keyframe(kfs, t_rel)
                if not pos:
                    continue
                x_px, head_y, feet_y = pos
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

        subprocess.run(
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
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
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
    subprocess.run(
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
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return master_name


def run_full_pipeline(
    job_id: str,
    request: AnalyzeGameRequest,
    settings: Settings,
    on_progress: ProgressCallback,
) -> GameSummary:
    """Execute the end-to-end basketball scouting pipeline for one game."""
    job_dir = settings.data_dir / "jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    period_videos = prepare_period_videos(request, job_dir, settings.ffmpeg_bin, on_progress)
    storyboards = build_storyboards(period_videos, job_dir, on_progress)
    plays, stats, notes = _audit_with_gemini(
        settings, request, period_videos, storyboards, job_dir, on_progress
    )
    master_name = render_annotated_clips(
        period_videos, request.players, plays, job_dir, settings.ffmpeg_bin, on_progress
    )

    return GameSummary(
        game_id=job_id,
        title=request.title,
        source=request.source,
        youtube_id=extract_youtube_id(request.source),
        periods_analyzed=[p["label"] for p in period_videos],
        player_stats=stats,
        plays=plays,
        scoring_audit_notes=notes,
        master_video_filename=master_name,
    )
