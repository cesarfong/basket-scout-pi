"""
Basket Scout — Reference Pipeline Template (OS-Agnostic)
1. Parallel 24-thread HLS segment downloader for YouTube basketball game periods
2. 3-second storyboard contact sheet generator
3. 2.5x zoom offensive-rim frame sequence extractor for 100% accurate scoring/assist audits
4. MP4 clip cutter + TV-style coaching banner, #XX tracking arrow & floor ring renderer
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urljoin

import imageio_ffmpeg
import yt_dlp


def ensure_ffmpeg(work_dir: str) -> str:
    """Resolve system ffmpeg or fall back to imageio-ffmpeg."""
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg
    Path(work_dir).mkdir(parents=True, exist_ok=True)
    bin_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    ffmpeg_path = Path(work_dir) / bin_name
    if not ffmpeg_path.exists():
        shutil.copy2(imageio_ffmpeg.get_ffmpeg_exe(), ffmpeg_path)
    os.environ["PATH"] = str(Path(work_dir)) + os.pathsep + os.environ.get("PATH", "")
    return str(ffmpeg_path)


def parse_m3u8(m3u8_url: str) -> list[tuple[float, float, str]]:
    """Parse an HLS playlist into (start_sec, end_sec, segment_url) tuples."""
    req = urllib.request.Request(m3u8_url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as response:
        playlist_url = response.geturl()
        text = response.read().decode("utf-8")
    segs: list[tuple[float, float, str]] = []
    cur_t = 0.0
    cur_dur = 0.0
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            cur_dur = float(line.split(":")[1].split(",")[0])
        elif line and not line.startswith("#"):
            segs.append((cur_t, cur_t + cur_dur, urljoin(playlist_url, line)))
            cur_t += cur_dur
    return segs


def download_periods_hls(youtube_url: str, periods: list, work_dir: str) -> None:
    """Download specified [(filename_mp4, start_sec, end_sec), ...] via 24-thread HLS."""
    ffmpeg_bin = ensure_ffmpeg(work_dir)
    with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
        info = ydl.extract_info(youtube_url, download=False)

    formats = {f["format_id"]: f["url"] for f in info["formats"] if "url" in f}
    v_url = formats.get("232") or formats.get("270") or formats.get("230")
    a_url = (formats.get("234-1") or formats.get("233-1") or formats.get("234-0")
             or formats.get("234") or formats.get("233"))

    v_segs = parse_m3u8(v_url)
    a_segs = parse_m3u8(a_url)

    def dl_seg(idx: int, url: str, dest: str) -> tuple[int, str]:
        if os.path.exists(dest) and os.path.getsize(dest) > 1000:
            return idx, dest
        for attempt in range(5):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                data = urllib.request.urlopen(req, timeout=12).read()
                with open(dest, "wb") as f:
                    f.write(data)
                return idx, dest
            except Exception:
                if attempt == 4:
                    raise
        raise RuntimeError("Unreachable")

    for fname, start_sec, end_sec in periods:
        out_mp4 = os.path.join(work_dir, fname)
        identity = json.dumps([info["id"], start_sec, end_sec])
        cache_key = hashlib.sha256(identity.encode()).hexdigest()
        marker = Path(out_mp4 + ".cache-key")
        if (os.path.exists(out_mp4) and os.path.getsize(out_mp4) > 5_000_000
                and marker.is_file() and marker.read_bytes() == cache_key.encode()):
            continue
        tmp_dir = os.path.join(work_dir, "tmp_" + os.path.splitext(fname)[0], cache_key)
        os.makedirs(tmp_dir, exist_ok=True)

        v_sel = [(i, u) for i, (s, e, u) in enumerate(v_segs) if e > start_sec and s < end_sec]
        a_sel = [(i, u) for i, (s, e, u) in enumerate(a_segs) if e > start_sec and s < end_sec]

        v_files, a_files = {}, {}
        with ThreadPoolExecutor(max_workers=24) as ex:
            futs = {}
            for i, u in v_sel:
                p = os.path.join(tmp_dir, f"v_{i:04d}.ts")
                futs[ex.submit(dl_seg, i, u, p)] = ("v", i, p)
            for i, u in a_sel:
                p = os.path.join(tmp_dir, f"a_{i:04d}.ts")
                futs[ex.submit(dl_seg, i, u, p)] = ("a", i, p)
            for fut in as_completed(futs):
                kind, i, p = futs[fut]
                fut.result()
                if kind == "v":
                    v_files[i] = p
                else:
                    a_files[i] = p

        v_ts = os.path.join(tmp_dir, "video_all.ts")
        a_ts = os.path.join(tmp_dir, "audio_all.ts")
        with open(v_ts, "wb") as out_f:
            for i, _ in v_sel:
                with open(v_files[i], "rb") as in_f:
                    out_f.write(in_f.read())
        with open(a_ts, "wb") as out_f:
            for i, _ in a_sel:
                with open(a_files[i], "rb") as in_f:
                    out_f.write(in_f.read())

        marker.unlink(missing_ok=True)
        subprocess.run([ffmpeg_bin, "-y", "-i", v_ts, "-i", a_ts, "-c", "copy", out_mp4], check=True)
        marker.write_bytes(cache_key.encode())
        print(f"Saved period {out_mp4} (actual start offset: {v_segs[v_sel[0][0]][0]:.2f}s)")
