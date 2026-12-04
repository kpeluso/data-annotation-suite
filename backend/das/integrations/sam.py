"""Meta SAM 3.1 (Segment Anything) through the Meta Model API: text-prompted detection + tracking in video.

API facts this client relies on (dev.meta.ai/docs/sam, checked with a live call on 2026-12-04):
  POST {base}/responses  {"model": "sam-3.1", "input": [{"role": "user", "content": [
        {"type": "input_text", "text": "<one concept, a short noun phrase>"},
        {"type": "input_video", "video_url": "data:video/mp4;base64,..."}]}]}
  The answer is text, one line per frame:  <12f>0<|box;x1=..;y1=..;x2=..;y2=..;w=..;h=..;c=..|><|mask;...|>,1<|box...
  (pixel corners, inclusive; w/h = frame size; object ids are stable across frames). usage.video_frames_processed is
  what is billed: $0.20 per 1,000 frames, at least 50 frames per request.

Cost control: the original video is never sent. A small proxy (default 2 frames per second, 640 px wide, capped at
SAM_MAX_FRAMES) is made with ffmpeg, so a 40 s clip costs about 80 frames = $0.016 per concept. Every call is written
to a local ledger and refused once SAM_MAX_SPEND_USD would be exceeded. Masks are ignored (boxes only).
"""
import base64
import fcntl
import json
import os
import re
import subprocess
import time

import httpx

from ..config import get_settings

USD_PER_FRAME = 0.20 / 1000
MIN_BILLED_FRAMES = 50
_FRAME = re.compile(r"<(\d+)f>")
_BOX = re.compile(r"(\d+)<\|box;x1=(-?[\d.]+);y1=(-?[\d.]+);x2=(-?[\d.]+);y2=(-?[\d.]+);w=(\d+);h=(\d+)(?:;c=([\d.eE+-]+))?\|>")


class SamUnavailable(RuntimeError):
    """Not configured, over budget, or the request was refused. Callers skip SAM and carry on."""


def configured() -> bool:
    return bool(get_settings().meta_api_key)


# ----------------------------------------------------------------------------- spend ledger
def _ledger_path() -> str:
    s = get_settings()
    return s.sam_ledger_path or os.path.join(s.work_dir, "sam-usage.jsonl")


def spent_usd() -> float:
    try:
        with open(_ledger_path()) as f:
            return round(sum(json.loads(line).get("usd", 0) for line in f if line.strip()), 6)
    except FileNotFoundError:
        return 0.0


def _record(entry: dict) -> None:
    p = _ledger_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.write(json.dumps(entry, sort_keys=True) + "\n")


def _check_budget(frames: int) -> None:
    s = get_settings()
    cost = max(frames, MIN_BILLED_FRAMES) * USD_PER_FRAME
    if spent_usd() + cost > s.sam_max_spend_usd:
        raise SamUnavailable(f"SAM spending limit reached (${spent_usd():.2f} of ${s.sam_max_spend_usd:.2f} used; raise SAM_MAX_SPEND_USD to continue)")


# ----------------------------------------------------------------------------- proxy clip
def make_proxy(src: str, out: str) -> dict:
    """Low-frame-rate, small H.264 copy of `src`. Returns {"path", "fps", "frames", "duration_s"}."""
    s = get_settings()
    dur = float(subprocess.run([s.ffprobe_bin, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", src],
                               capture_output=True, text=True, timeout=60).stdout.strip() or 0)
    if dur <= 0:
        raise SamUnavailable("could not read the video duration")
    fps = min(float(s.sam_proxy_fps), s.sam_max_frames / dur)
    r = subprocess.run([s.ffmpeg_bin, "-nostdin", "-v", "error", "-y", "-i", src, "-vf", f"fps={fps:.5f},scale={s.sam_proxy_width}:-2", "-an",
                        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-threads", "1", out], capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        raise SamUnavailable(f"ffmpeg could not make the proxy clip: {r.stderr[-200:]}")
    n = subprocess.run([s.ffprobe_bin, "-v", "error", "-select_streams", "v:0", "-count_packets", "-show_entries", "stream=nb_read_packets",
                        "-of", "csv=p=0", out], capture_output=True, text=True, timeout=60).stdout.strip()
    return {"path": out, "fps": fps, "frames": int(n or 0), "duration_s": dur}


# ----------------------------------------------------------------------------- API
def parse(text: str) -> dict[int, list[dict]]:
    """{frame index: [{"object_id", "x", "y", "w", "h" (normalized 0..1), "confidence"}]}"""
    out: dict[int, list[dict]] = {}
    for line in text.splitlines():
        m = _FRAME.match(line.strip())
        if not m:
            continue
        dets = []
        for b in _BOX.finditer(line):
            oid, x1, y1, x2, y2, w, h = int(b.group(1)), *(float(b.group(i)) for i in range(2, 6)), int(b.group(6)), int(b.group(7))
            if w <= 0 or h <= 0:
                continue
            x, y = max(0.0, x1 / w), max(0.0, y1 / h)
            bw, bh = min(1.0 - x, (x2 - x1 + 1) / w), min(1.0 - y, (y2 - y1 + 1) / h)
            if bw > 0 and bh > 0:
                dets.append({"object_id": oid, "x": round(x, 5), "y": round(y, 5), "w": round(bw, 5), "h": round(bh, 5),
                             "confidence": float(b.group(8)) if b.group(8) else None})
        out[int(m.group(1))] = dets
    return out


def segment_video(proxy: dict, concept: str, purpose: str = "", ref: str = "") -> dict:
    """One concept on one proxy clip. Returns {"frames": parse(...), "billed_frames", "usd", "response_id"}."""
    s = get_settings()
    if not s.meta_api_key:
        raise SamUnavailable("META_API_KEY not configured")
    concept = re.sub(r"[,;+]", " ", concept).strip()[:80]    # one noun phrase; list separators return nothing
    _check_budget(proxy["frames"])
    with open(proxy["path"], "rb") as f:
        video = base64.b64encode(f.read()).decode()
    body = {"model": s.sam_model, "store": False, "metadata": {"include_confidence": "true", "mask_encoding": "one_bit"},
            "input": [{"role": "user", "content": [{"type": "input_text", "text": concept},
                                                   {"type": "input_video", "video_url": "data:video/mp4;base64," + video}]}]}
    t0 = time.monotonic()
    r = httpx.post(s.sam_base_url.rstrip("/") + "/responses", headers={"Authorization": f"Bearer {s.meta_api_key}"}, json=body, timeout=300)
    if r.status_code >= 500 or r.status_code == 429:
        raise RuntimeError(f"SAM API error {r.status_code}")          # retryable
    if r.status_code >= 400:
        raise SamUnavailable(f"SAM request rejected ({r.status_code}): {r.text[:200]}")
    j = r.json()
    text = "".join(c.get("text", "") for o in j.get("output", []) if o.get("type") == "message"
                   for c in o.get("content", []) if c.get("type") == "output_text")
    billed = int((j.get("usage") or {}).get("video_frames_processed") or max(proxy["frames"], MIN_BILLED_FRAMES))
    usd = round(billed * USD_PER_FRAME, 6)
    _record({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "model": s.sam_model, "concept": concept, "frames": billed, "usd": usd,
             "purpose": purpose, "ref": ref, "response_id": j.get("id"), "seconds": round(time.monotonic() - t0, 1)})
    return {"frames": parse(text), "billed_frames": billed, "usd": usd, "response_id": j.get("id")}


def iou(a: dict, b: dict) -> float:
    ix = max(0.0, min(a["x"] + a["w"], b["x"] + b["w"]) - max(a["x"], b["x"]))
    iy = max(0.0, min(a["y"] + a["h"], b["y"] + b["h"]) - max(a["y"], b["y"]))
    inter = ix * iy
    union = a["w"] * a["h"] + b["w"] * b["h"] - inter
    return inter / union if union > 0 else 0.0


def suggest_items(src: str, camera: str, offset_s: float, concepts: dict[str, str], track: str, workdir: str, ref: str = "") -> tuple[list[dict], dict]:
    """Box items (das.annotation/v1) for every tracked object of every concept, one keyframe per SAM_ITEM_INTERVAL_S."""
    s = get_settings()
    proxy = make_proxy(src, os.path.join(workdir, f"sam-proxy-{camera}.mp4"))
    step = max(1, round(s.sam_item_interval_s * proxy["fps"]))
    items, calls = [], []
    for label, prompt in concepts.items():
        res = segment_video(proxy, prompt, "preannotate", ref)
        calls.append({"label": label, "prompt": prompt, "billed_frames": res["billed_frames"], "usd": res["usd"], "response_id": res["response_id"]})
        for fi in sorted(res["frames"]):
            if fi % step:
                continue
            for d in res["frames"][fi]:
                items.append({"id": f"sam-{camera}-{label}-{d['object_id']}-{fi}", "track": track, "type": "bbox", "label": label,
                              "t": round(fi / proxy["fps"] + offset_s, 3), "stream": camera, "confidence": d["confidence"],
                              "geometry": {"kind": "bbox", "x": d["x"], "y": d["y"], "w": d["w"], "h": d["h"]},
                              "attrs": {"source": s.sam_model, "object_id": d["object_id"], "prompt": prompt}})
    return items, {"camera": camera, "proxy_fps": round(proxy["fps"], 4), "proxy_frames": proxy["frames"], "calls": calls}
