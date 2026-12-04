"""FFprobe / FFmpeg helpers. Only ever executed by worker processes, never by the API process.
All subprocesses are bounded: thread count, wall-clock timeout, niceness; output goes to a per-job
temp dir that is always removed."""
import json
import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .config import get_settings

log = logging.getLogger("das.media")


class MediaError(Exception):
    """Actionable, user-presentable media problem."""


def _run(cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout, preexec_fn=lambda: os.nice(10))
    except subprocess.TimeoutExpired as e:
        raise MediaError(f"media processing timed out after {timeout}s") from e
    except FileNotFoundError as e:
        raise MediaError(f"{cmd[0]} is not installed on the worker") from e


def probe(path: str) -> dict:
    s = get_settings()
    r = _run([s.ffprobe_bin, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path], 60)
    if r.returncode != 0:
        raise MediaError("the file is not a readable video: " + (r.stderr.decode(errors="replace").strip().splitlines() or ["unknown error"])[-1][:300])
    info = json.loads(r.stdout or b"{}")
    v = next((st for st in info.get("streams", []) if st.get("codec_type") == "video"), None)
    if v is None:
        raise MediaError("the file contains no video stream")
    def frac(x):
        try:
            a, b = x.split("/")
            return float(a) / float(b) if float(b) else None
        except Exception:
            return None
    duration = float(v.get("duration") or info.get("format", {}).get("duration") or 0)
    if duration <= 0:
        raise MediaError("the video has no measurable duration")
    fps = frac(v.get("avg_frame_rate", "")) or frac(v.get("r_frame_rate", ""))
    nb = v.get("nb_frames")
    return {"duration_s": round(duration, 6), "fps": round(fps, 6) if fps else None, "width": int(v["width"]), "height": int(v["height"]),
            "codec": v.get("codec_name"), "pix_fmt": v.get("pix_fmt"), "frame_count": int(nb) if nb and str(nb).isdigit() else (round(duration * fps) if fps else None),
            "has_audio": any(st.get("codec_type") == "audio" for st in info.get("streams", [])),
            "container": info.get("format", {}).get("format_name"), "bit_rate": int(info.get("format", {}).get("bit_rate") or 0) or None,
            "creation_time": info.get("format", {}).get("tags", {}).get("creation_time")}


def renditions_for(height: int) -> list[int]:
    wanted = sorted({int(x) for x in get_settings().transcode_renditions.split(",") if x.strip()})
    out = [h for h in wanted if h <= height]
    return out or [min(height, wanted[0]) if wanted else height]  # never upscale


def transcode_hls(src: str, out_dir: str, info: dict) -> dict:
    """Produce master.m3u8 + one media playlist/segments per rendition + poster + thumbnails in out_dir.
    Keyframes are forced on segment boundaries so seeking is accurate."""
    s = get_settings()
    out = Path(out_dir)
    seg = s.hls_segment_seconds
    rends = []
    for h in renditions_for(info["height"]):
        w = int(round(info["width"] * h / info["height"] / 2) * 2)
        h2 = int(h // 2 * 2)
        name = f"{h2}p"
        (out / name).mkdir(parents=True, exist_ok=True)
        bitrate = max(300, int(w * h2 * 0.0025))  # kbit/s, rough ladder
        cmd = [s.ffmpeg_bin, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-threads", str(s.transcode_threads), "-i", src,
               "-map", "0:v:0", "-an", "-vf", f"scale={w}:{h2}", "-c:v", "libx264", "-preset", "veryfast", "-profile:v", "main",
               "-pix_fmt", "yuv420p", "-b:v", f"{bitrate}k", "-maxrate", f"{int(bitrate * 1.3)}k", "-bufsize", f"{bitrate * 2}k",
               "-force_key_frames", f"expr:gte(t,n_forced*{seg})", "-sc_threshold", "0",
               "-f", "hls", "-hls_time", str(seg), "-hls_playlist_type", "vod", "-hls_flags", "independent_segments",
               "-hls_segment_filename", str(out / name / "seg_%05d.ts"), str(out / name / "index.m3u8")]
        r = _run(cmd, s.transcode_timeout_seconds)
        if r.returncode != 0:
            raise MediaError("transcoding failed: " + (r.stderr.decode(errors="replace").strip().splitlines() or ["unknown"])[-1][:300])
        rends.append({"name": name, "width": w, "height": h2, "bandwidth": int(bitrate * 1000 * 1.3)})
    master = "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-INDEPENDENT-SEGMENTS\n" + "".join(
        f"#EXT-X-STREAM-INF:BANDWIDTH={r['bandwidth']},RESOLUTION={r['width']}x{r['height']}\n{r['name']}/index.m3u8\n" for r in rends)
    (out / "master.m3u8").write_text(master)
    # poster + periodic thumbnails
    (out / "thumbs").mkdir(exist_ok=True)
    _run([s.ffmpeg_bin, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-threads", "1", "-ss", str(min(1.0, info["duration_s"] / 2)),
          "-i", src, "-frames:v", "1", "-vf", "scale=480:-2", str(out / "poster.jpg")], 120)
    r = _run([s.ffmpeg_bin, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-threads", "1", "-i", src,
              "-vf", f"fps=1/{s.thumbnail_interval_seconds},scale=240:-2", "-q:v", "5", str(out / "thumbs" / "t_%05d.jpg")], s.transcode_timeout_seconds)
    thumbs = sorted(p.name for p in (out / "thumbs").glob("*.jpg")) if r.returncode == 0 else []
    return {"renditions": rends, "segment_seconds": seg, "thumbnails": len(thumbs), "thumbnail_interval_s": s.thumbnail_interval_seconds,
            "poster": (out / "poster.jpg").exists()}


def extract_frame(src: str, t: float, max_width: int = 768) -> bytes:
    s = get_settings()
    with tempfile.TemporaryDirectory(dir=_workdir()) as d:
        outp = os.path.join(d, "f.jpg")
        r = _run([s.ffmpeg_bin, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-threads", "1", "-ss", f"{max(t, 0):.3f}", "-i", src,
                  "-frames:v", "1", "-vf", f"scale='min({max_width},iw)':-2", "-q:v", "4", outp], 60)
        if r.returncode != 0 or not os.path.exists(outp):
            raise MediaError("could not extract frame")
        return Path(outp).read_bytes()


def _workdir() -> str:
    d = get_settings().work_dir
    os.makedirs(d, exist_ok=True)
    return d


def job_dir(prefix: str) -> str:
    return tempfile.mkdtemp(prefix=prefix, dir=_workdir())


def cleanup(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)


CONTENT_TYPES = {".m3u8": "application/vnd.apple.mpegurl", ".ts": "video/mp2t", ".jpg": "image/jpeg", ".mp4": "video/mp4"}
