"""Annotated game media and its dashboard contact sheet."""

from __future__ import annotations

import math
import re
from pathlib import Path

from app.models import JobState, PlayEvent


PREVIEW_FILENAME = "preview_clips_annotated.jpg"
WEB_JOB_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_PANEL = (640, 360)


def annotated_media_path(data_dir: Path, job_id: str, filename: str) -> Path | None:
    if not WEB_JOB_ID.fullmatch(job_id):
        return None
    if filename != PREVIEW_FILENAME and not re.fullmatch(
        r"[\w -][\w .-]{0,200}\.mp4", filename, re.IGNORECASE
    ):
        return None
    path = data_dir.resolve() / "jobs" / job_id / "clips_annotated" / filename
    try:
        if path.resolve(strict=True) == path and path.is_file():
            return path
    except (OSError, RuntimeError):  # missing/inaccessible path or a symlink loop
        return None
    return None


def preview_url_path(data_dir: Path, job: JobState) -> str | None:
    if (job.summary and job.summary.preview_filename == PREVIEW_FILENAME
            and annotated_media_path(data_dir, job.job_id, PREVIEW_FILENAME)):
        return f"/media/{job.job_id}/{PREVIEW_FILENAME}"
    return None


def evidence_media_path(data_dir: Path, job: JobState, filename: str) -> Path | None:
    if (not WEB_JOB_ID.fullmatch(job.job_id)
            or not re.fullmatch(r"[\w -][\w .-]{0,200}\.jpg", filename)
            or not job.summary
            or not any(filename in c.evidence_filenames for c in job.summary.candidate_audit)):
        return None
    path = data_dir.resolve() / "jobs" / job.job_id / "scoring_plays" / filename
    try:
        if path.resolve(strict=True) == path and path.is_file():
            return path
    except (OSError, RuntimeError):
        return None
    return None


def build_clip_preview(directory: Path, plays: list[PlayEvent]) -> str | None:
    """Sample up to four distinct rendered clips in summary order; never replace a failed read with a blank tile."""
    import cv2
    from PIL import Image, ImageOps

    clips: dict[str, PlayEvent] = {}
    for play in plays:
        if play.clip_filename:
            clips.setdefault(play.clip_filename, play)
    if not clips:
        return None

    items = list(clips.items())
    if len(items) > 4:
        items = [items[round(i * (len(items) - 1) / 3)] for i in range(4)]
    width, height = _PANEL
    sheet = Image.new("RGB", (width * 2, height * 2))
    for panel, (filename, play) in enumerate(items):
        cap = cv2.VideoCapture(str(directory / filename))
        try:
            fps = cap.get(cv2.CAP_PROP_FPS)
            count = cap.get(cv2.CAP_PROP_FRAME_COUNT)
            if not (cap.isOpened() and math.isfinite(fps) and fps > 0
                    and math.isfinite(count) and count >= 1):
                raise RuntimeError(f"No se pudo leer el clip anotado: {filename}")
            middle = int(count) // 2
            indices = (min(int(count) - 1, round(k.t_sec * fps)) for k in play.keyframes
                       if 0 <= k.t_sec < count / fps)
            index = min(indices, key=lambda n: abs(n - middle), default=middle)
            if index and not cap.set(cv2.CAP_PROP_POS_FRAMES, index):
                raise RuntimeError(f"No se pudo seleccionar el fotograma {index}: {filename}")
            ok, frame = cap.read()
            if not ok:
                raise RuntimeError(f"No se pudo leer el fotograma {index}: {filename}")
        finally:
            cap.release()
        tile = ImageOps.contain(Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)), _PANEL)
        x = (panel % 2) * width + (width - tile.width) // 2
        y = (panel // 2) * height + (height - tile.height) // 2
        sheet.paste(tile, (x, y))

    path = directory / PREVIEW_FILENAME
    pending = path.with_suffix(".tmp")
    try:
        sheet.save(pending, format="JPEG", quality=90)
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)
    return PREVIEW_FILENAME
