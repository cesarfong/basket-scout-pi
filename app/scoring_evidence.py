"""Source-frame bounds and consecutive JPEG evidence for a basketball scoring audit."""

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

BURST_SEC = 1.8  # Locator times come from ~1.09s-spaced tiles: ±0.9 s covers rounding error cleanly.
BURST_TILE_W, BURST_TILE_H = 640, 540
BURST_HEADER_H = 24
BURST_CROP_FRACTION = 0.65


@dataclass(frozen=True)
class FramePeriod:
    path: Path
    offset: float
    fps: float
    start: float  # Absolute source times; the end is exclusive.
    end: float
    count: int

    @classmethod
    def open(cls, path, offset, requested):
        import cv2

        cap = cv2.VideoCapture(str(path))
        try:
            fps = cap.get(cv2.CAP_PROP_FPS)
            count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            if not cap.isOpened() or not math.isfinite(fps) or fps <= 0 or count <= 0:
                raise RuntimeError(f"No se pueden leer el FPS y los fotogramas de {path.name}.")
        finally:
            cap.release()
        start, end = offset, offset + count / fps
        if requested is not None:
            start, end = max(start, requested.start_sec), min(end, requested.end_sec)
        return cls(path, offset, fps, start, end, count)

    def time(self, index: int) -> float:
        return self.offset + index / self.fps

    def indices(self, window: tuple[float, float]) -> tuple[int, int]:
        # Epsilon avoids losing a frame exactly on a boundary at fractional FPS/offset.
        def ceil_index(t):
            return math.ceil((t - self.offset) * self.fps - 1e-8)

        return max(0, ceil_index(max(self.start, window[0]))), min(
            self.count, ceil_index(min(self.end, window[1]))
        )


@dataclass(frozen=True)
class FrameSheet:
    path: Path
    first: int
    stop: int


def build_bursts(
    video: FramePeriod, window: tuple[float, float], centers: list[float],
    prefix: Path, check: Callable[[], None], font,
    direction: str | None = None,
) -> list[FrameSheet]:
    """Seek once per burst, crop to the offensive court when known, and read consecutive frames."""
    import cv2
    from PIL import Image, ImageDraw

    first, stop = video.indices(window)
    if stop <= first:
        raise ValueError("Ventana de verificación sin fotogramas.")
    # Cover a fixed duration around each moment, whatever the FPS; sheets still hold 12 tiles.
    length = min(max(12, math.ceil(BURST_SEC * video.fps)), stop - first)
    indices = set()
    for t in centers:
        center = round((max(window[0], min(window[1], t)) - video.offset) * video.fps)
        begin = max(first, min(stop - length, center - length // 2))
        indices.update(range(begin, begin + length))

    groups: list[list[int]] = []
    for index in sorted(indices):
        if not groups or index != groups[-1][-1] + 1 or len(groups[-1]) == 12:
            groups.append([])
        groups[-1].append(index)
    row_h = BURST_TILE_H + BURST_HEADER_H
    cap = cv2.VideoCapture(str(video.path))
    result = []
    try:
        for group in groups:
            if not cap.set(cv2.CAP_PROP_POS_FRAMES, group[0]):
                raise RuntimeError(f"No se pudo localizar el fotograma F{group[0]}.")
            sheet = Image.new("RGB", (4 * BURST_TILE_W, math.ceil(len(group) / 4) * row_h), (10, 15, 28))
            draw = ImageDraw.Draw(sheet)
            for position, index in enumerate(group):
                check()
                ok, frame = cap.read()
                if not ok or round(cap.get(cv2.CAP_PROP_POS_FRAMES)) != index + 1:
                    raise RuntimeError(f"No se pudo decodificar el fotograma F{index}.")
                if direction in ("LEFT", "RIGHT"):
                    width = frame.shape[1]
                    crop_w = max(1, int(width * BURST_CROP_FRACTION))
                    x0 = 0 if direction == "LEFT" else width - crop_w
                    frame = frame[:, x0:x0 + crop_w]
                rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                tile = Image.fromarray(rgb).resize((BURST_TILE_W, BURST_TILE_H), Image.Resampling.BICUBIC)
                x, y = (position % 4) * BURST_TILE_W, (position // 4) * row_h
                draw.text((x + 4, y + 1), f"F{index} | YT {video.time(index):.3f}s", font=font)
                sheet.paste(tile, (x, y + BURST_HEADER_H))
            path = prefix.with_name(f"{prefix.stem}_F{group[0]}-{group[-1]}.jpg")
            sheet.save(path, quality=90)
            result.append(FrameSheet(path, group[0], group[-1] + 1))
    finally:
        cap.release()
    return result
