"""Dataset adapters: convert a small on-disk sample of an external robotics dataset into normalized
`Bundle`s (videos + one normalized telemetry Parquet + metadata + optional imported annotations) and load
them into a batch through the same ingestion path as browser uploads.

Supported `--format` values (see ADAPTERS):
  mp4_json      a directory with *.mp4 and an optional episode.json side-car (the platform's own simple format)
  lerobot_v21   LeRobot v2.1 tree (meta/info.json, data/chunk-*/episode_*.parquet, videos/chunk-*/<key>/episode_*.mp4),
                including RoboInter-style per-frame `annotation.*` columns
  robomimic     robomimic HDF5 (data/demo_N/{actions,obs/*,...}); low-dim files have no images, so a clearly
                labelled PROXY video is rendered from the end-effector trajectory
  droid_raw     one raw DROID episode directory (metadata_*.json, trajectory.h5, recordings/MP4/*.mp4)
  bridge_raw    one raw BridgeData V2 trajectory directory (images0/im_N.jpg, lang.txt) - frames are assembled into MP4

Safety: sources are opened read-only and never modified; nothing is unpickled or executed (HDF5/Parquet/JSON/
JPEG/MP4 only - LMDB/pickle annotation stores are deliberately NOT supported, see docs/dataset-validation-report.md).
"""
import glob
import hashlib
import json
import os
import re
import subprocess
import uuid
from dataclasses import dataclass, field

import numpy as np

from .. import anno, media
from ..config import get_settings


@dataclass
class Bundle:
    name: str
    task_instruction: str = ""
    meta: dict = field(default_factory=dict)
    videos: list[tuple[str, str, float]] = field(default_factory=list)   # (camera, path, start_offset_s)
    telemetry_path: str | None = None
    annotations: dict | None = None            # das.annotation/v1 payload imported from the source
    provenance: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    temp_files: list[str] = field(default_factory=list)


class ImportError_(ValueError):
    pass


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _camera_name(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", s).strip("_")[:60] or "camera"


def write_telemetry(path: str, t, columns: dict) -> str:
    """Normalized telemetry: Parquet with a float `timestamp` column (seconds from episode start) and one
    list<double> (or double) column per stream."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    t = np.asarray(t, dtype=np.float64)
    arrays, names = [pa.array(t)], ["timestamp"]
    for name, v in columns.items():
        v = np.asarray(v, dtype=np.float64)
        if v.shape[0] != t.shape[0]:
            continue
        v = v.reshape(v.shape[0], -1)
        arrays.append(pa.array(v[:, 0]) if v.shape[1] == 1 else pa.array(v.tolist(), type=pa.list_(pa.float64())))
        names.append(name)
    pq.write_table(pa.table(arrays, names=names), path, compression="zstd")
    return path


def _frames_to_mp4(frame_iter, w: int, h: int, fps: float, out: str) -> str:
    """Encode raw RGB frames to H.264 MP4 via ffmpeg stdin."""
    s = get_settings()
    p = subprocess.Popen([s.ffmpeg_bin, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(fps), "-i", "-",
                          "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-threads", "1", out],
                         stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for fr in frame_iter:
            p.stdin.write(np.ascontiguousarray(fr, dtype=np.uint8).tobytes())
        p.stdin.close()
        err = p.stderr.read().decode(errors="replace")
        if p.wait(timeout=300) != 0:
            raise ImportError_(f"ffmpeg failed to encode frames: {err[-300:]}")
    finally:
        if p.poll() is None:
            p.kill()
    return out


# ----------------------------------------------------------------------------- mp4 + json
def from_mp4_json(path: str, work: str, limit: int = 3, **_) -> list[Bundle]:
    """<dir>/episode.json (optional): {"name", "task_instruction", "meta", "cameras": {"file.mp4": "front"},
    "offsets": {"front": 0.0}, "telemetry": "telemetry.json", "annotations": <das.annotation/v1>}"""
    dirs = [path] if glob.glob(os.path.join(path, "*.mp4")) else sorted(d for d in glob.glob(os.path.join(path, "*")) if os.path.isdir(d))
    out = []
    for d in dirs[:limit]:
        side = {}
        sp = os.path.join(d, "episode.json")
        if os.path.exists(sp):
            side = json.load(open(sp))
        b = Bundle(name=side.get("name") or os.path.basename(os.path.normpath(d)), task_instruction=side.get("task_instruction", ""),
                   meta=dict(side.get("meta") or {}), annotations=side.get("annotations"))
        cams = side.get("cameras") or {}
        for v in sorted(glob.glob(os.path.join(d, "*.mp4"))):
            cam = _camera_name(cams.get(os.path.basename(v), os.path.splitext(os.path.basename(v))[0]))
            b.videos.append((cam, v, float((side.get("offsets") or {}).get(cam, 0.0))))
        if side.get("telemetry"):
            tp = os.path.realpath(os.path.join(d, side["telemetry"]))
            if not tp.startswith(os.path.realpath(d) + os.sep):
                raise ImportError_("telemetry path escapes the episode directory")
            b.telemetry_path = tp
        b.provenance = {"format": "mp4_json", "source": os.path.basename(os.path.normpath(d))}
        out.append(b)
    return out


# ----------------------------------------------------------------------------- LeRobot v2.1 (+ RoboInter annotations)
ROBOINTER_SCHEMA = {
    "format": "das.schema/v1",
    "episode_fields": anno.DEFAULT_SCHEMA["episode_fields"],
    "tracks": [
        {"key": "skills", "label": "Primitive skills", "type": "segment", "required": True, "allow_overlap": False, "color": "#2f6fed", "labels": []},
        {"key": "events", "label": "Events", "type": "event", "required": False, "color": "#b7791f", "labels": ["contact", "other"]},
        {"key": "boxes", "label": "Boxes", "type": "bbox", "required": False, "color": "#e8590c",
         "labels": ["object", "gripper", "placement_proposal", "affordance"]},
        {"key": "traces", "label": "Gripper traces", "type": "trajectory", "required": False, "color": "#7a5af8", "labels": []},
    ],
    "rules": [],
}


def _j(s, default=None):
    if s in (None, "", "[]"):
        return default
    try:
        return json.loads(s)
    except (ValueError, TypeError):
        return default


def robointer_annotations(tbl, fps: float, camera: str, keyframe_every: int = 10) -> tuple[dict | None, list[str]]:
    """Convert RoboInter per-frame `annotation.*` columns to das.annotation/v1 items.
    Segments come from run-lengths of (primitive_skill, substask); boxes/traces are sampled every N frames."""
    names = set(tbl.column_names)
    if "annotation.primitive_skill" not in names:
        return None, []
    warn = []
    col = lambda c: tbl[c].to_pylist() if c in names else None  # noqa: E731
    skill, sub = col("annotation.primitive_skill"), col("annotation.substask") or col("annotation.subtask")
    n = len(skill)
    shape = _j((col("annotation.origin_shape") or [None])[0], [320, 180])
    W, H = float(shape[0]), float(shape[1])
    items, k = [], 0

    def nid(p):
        nonlocal k
        k += 1
        return f"{p}{k}"

    i = 0
    while i < n:
        j = i
        while j + 1 < n and skill[j + 1] == skill[i] and (sub is None or sub[j + 1] == sub[i]):
            j += 1
        if skill[i]:
            items.append({"id": nid("s"), "track": "skills", "type": "segment", "label": str(skill[i]), "start": round(i / fps, 3),
                          "end": round((j + 1) / fps, 3), "text": (sub[i] if sub else "") or "", "attrs": {"source_frames": [i, j]}})
        i = j + 1
    clips = _j((col("annotation.time_clip") or [None])[0])
    if clips and [it["attrs"]["source_frames"] for it in items] != clips:
        warn.append(f"segments derived from per-frame skills {[it['attrs']['source_frames'] for it in items]} differ from annotation.time_clip {clips}")
    cf = col("annotation.contact_frame")
    if cf:
        for f in sorted({int(x) for x in cf if x not in (None, "", "-1") and str(x).lstrip("-").isdigit() and int(x) >= 0}):
            if f < n:
                items.append({"id": nid("e"), "track": "events", "type": "event", "label": "contact", "t": round(f / fps, 3), "attrs": {"source_frame": f}})
    bad_boxes = 0
    for cname, label in (("annotation.object_box", "object"), ("annotation.gripper_box", "gripper"),
                         ("annotation.placement_proposal", "placement_proposal"), ("annotation.affordance_box", "affordance")):
        vals = col(cname)
        if not vals:
            continue
        for f in range(0, n, keyframe_every):
            bx = _j(vals[f])
            if not bx:
                bad_boxes += vals[f] not in (None, "", "[]")   # present but unparsable
                continue
            try:
                (x1, y1), (x2, y2) = bx
                x, y, w, h = min(x1, x2) / W, min(y1, y2) / H, abs(x2 - x1) / W, abs(y2 - y1) / H
            except (ValueError, TypeError):
                bad_boxes += 1
                continue
            if w <= 0 or h <= 0 or x < -1e-6 or y < -1e-6 or x + w > 1 + 1e-6 or y + h > 1 + 1e-6:
                bad_boxes += 1      # degenerate or outside the declared frame: never silently "fixed"
                continue
            x, y = max(0.0, x), max(0.0, y)
            w, h = min(w, 1.0 - x), min(h, 1.0 - y)
            items.append({"id": nid("b"), "track": "boxes", "type": "bbox", "label": label, "t": round(f / fps, 3), "stream": camera,
                          "geometry": {"kind": "bbox", "x": round(x, 5), "y": round(y, 5), "w": round(w, 5), "h": round(h, 5)},
                          "attrs": {"source_frame": f, "source_column": cname}})
    if bad_boxes:
        warn.append(f"{bad_boxes} malformed, degenerate or out-of-frame source boxes were skipped (sampled keyframes only)")
    tr = col("annotation.trace")
    if tr:
        for f in range(0, n, keyframe_every * 3):
            pts = _j(tr[f])
            if pts:
                items.append({"id": nid("t"), "track": "traces", "type": "trajectory", "stream": camera,
                              "geometry": {"kind": "trace2d", "points": [[round(p[0] / W, 5), round(p[1] / H, 5)] for p in pts]},
                              "attrs": {"t": round(f / fps, 3), "source_frame": f, "meaning": "future gripper waypoints (image plane)"}})
    return {"format": anno.ANNOTATION_FORMAT, "episode_labels": {}, "items": items}, warn


def from_lerobot_v21(path: str, work: str, limit: int = 3, episodes: list[int] | None = None, **_) -> list[Bundle]:
    import pyarrow.parquet as pq
    info = json.load(open(os.path.join(path, "meta", "info.json")))
    if not str(info.get("codebase_version", "")).startswith("v2"):
        raise ImportError_(f"unsupported LeRobot codebase_version {info.get('codebase_version')} (supported: v2.x)")
    fps = float(info.get("fps") or 30)
    vkeys = [k for k, v in info.get("features", {}).items() if v.get("dtype") == "video"]
    pqs = sorted(glob.glob(os.path.join(path, "data", "chunk-*", "episode_*.parquet")))
    if episodes:
        pqs = [p for p in pqs if int(re.search(r"episode_(\d+)", p).group(1)) in episodes]
    tasks = {}
    tp = os.path.join(path, "meta", "tasks.jsonl")
    if os.path.exists(tp):
        for line in open(tp):
            d = json.loads(line)
            tasks[d.get("task_index")] = d.get("task")
    out = []
    for p in pqs[:limit]:
        idx = int(re.search(r"episode_(\d+)", p).group(1))
        chunk = idx // int(info.get("chunks_size") or 1000)
        tbl = pq.read_table(p)
        names = tbl.column_names
        first = lambda c: tbl[c][0].as_py() if c in names and tbl.num_rows else None  # noqa: E731
        instr = first("annotation.instruction_add") or first("other_information.language_instruction_2") or tasks.get(first("task_index")) or ""
        b = Bundle(name=f"episode_{idx:06d}", task_instruction=instr,
                   meta={"source_format": "lerobot_v2.1", "robot": info.get("robot_type"), "fps": fps, "frames": tbl.num_rows, "episode_index": idx,
                         "source_episode_name": first("episode_name"), "camera_view": first("camera_view")})
        for vk in vkeys:
            vp = os.path.join(path, info["video_path"].format(episode_chunk=chunk, video_key=vk, episode_index=idx))
            if os.path.exists(vp):
                b.videos.append((_camera_name(vk.replace("observation.images.", "")), vp, 0.0))
            else:
                b.warnings.append(f"video for '{vk}' not found at {os.path.relpath(vp, path)}")
        # telemetry: keep numeric columns only (string/JSON annotation columns are handled separately)
        cols = {}
        for c in names:
            typ = str(tbl.schema.field(c).type)
            if c in ("timestamp", "frame_index", "episode_index", "index", "task_index") or "string" in typ or "bool" in typ:
                continue
            try:
                cols[c.replace("other_information.", "")] = np.asarray(tbl[c].to_pylist(), dtype=np.float64)
            except (ValueError, TypeError):
                b.warnings.append(f"column '{c}' is not a regular numeric array and was skipped")
        t = np.arange(tbl.num_rows) / fps
        if "timestamp" in names:
            ts = np.asarray(tbl["timestamp"].to_pylist(), dtype=np.float64)
            if tbl.num_rows > 1 and abs((ts[-1] - ts[0]) - (tbl.num_rows - 1) / fps) > 2.0 / fps:
                b.warnings.append(f"source 'timestamp' column spans {ts[-1] - ts[0]:.2f}s but {tbl.num_rows} frames at {fps:g} fps span "
                                  f"{(tbl.num_rows - 1) / fps:.2f}s; using frame_index / fps as the time base")
            else:
                t = ts - ts[0]
        b.telemetry_path = write_telemetry(os.path.join(work, f"lerobot-{idx}-{uuid.uuid4().hex[:6]}.parquet"), t, cols)
        b.temp_files.append(b.telemetry_path)
        cam = b.videos[0][0] if b.videos else "primary"
        b.annotations, w = robointer_annotations(tbl, fps, cam)
        b.warnings += w
        b.provenance = {"format": "lerobot_v21", "source": os.path.relpath(p, path), "source_sha256": _sha256(p)}
        out.append(b)
    return out


# ----------------------------------------------------------------------------- robomimic
def _proxy_video(eef: np.ndarray, grip: np.ndarray | None, fps: float, out: str) -> str:
    """Render a top-down (x,y) + side (x,z) trace of the end effector. This is NOT camera footage."""
    W, H = 320, 240
    lo, hi = eef.min(0), eef.max(0)
    span = np.maximum(hi - lo, 1e-6)
    nrm = (eef - lo) / span

    def frames():
        base = np.full((H, W, 3), 24, np.uint8)
        base[:, W // 2 - 1:W // 2 + 1] = 70
        for i in range(len(eef)):
            fr = base.copy()
            for j in range(i + 1):
                c = (90, 160, 255) if j < i else (255, 255, 255)
                r = 1 if j < i else 4
                for (u, v, x0) in ((nrm[j, 0], nrm[j, 1], 0), (nrm[j, 0], nrm[j, 2], W // 2)):
                    px, py = int(x0 + 12 + u * (W // 2 - 24)), int(H - 12 - v * (H - 24))
                    fr[max(0, py - r):py + r + 1, max(0, px - r):px + r + 1] = c
            if grip is not None:   # gripper opening bar along the top edge
                g = (grip[i] - grip.min()) / max(grip.max() - grip.min(), 1e-9)
                fr[2:8, 4:4 + int(g * (W - 8))] = (80, 220, 120)
            fr[H - 4:H - 1, 0:int((i + 1) / len(eef) * W)] = (200, 200, 60)   # progress bar
            yield fr
    return _frames_to_mp4(frames(), W, H, fps, out)


def from_robomimic(path: str, work: str, limit: int = 3, **_) -> list[Bundle]:
    import h5py
    out = []
    with h5py.File(path, "r") as f:
        if "data" not in f:
            raise ImportError_("not a robomimic file: missing /data group")
        env = {}
        try:
            env = json.loads(f["data"].attrs.get("env_args", "{}"))
        except ValueError:
            pass
        fps = float((env.get("env_kwargs") or {}).get("control_freq") or 20)
        demos = sorted(f["data"].keys(), key=lambda k: int(k.split("_")[-1]) if k.split("_")[-1].isdigit() else 0)
        sha = _sha256(path)
        for name in demos[:limit]:
            g = f["data"][name]
            n = int(g.attrs.get("num_samples", g["actions"].shape[0]))
            cols = {"action": g["actions"][()]}
            for k in g.get("obs", {}):
                d = g["obs"][k]
                if d.ndim <= 2 and d.dtype.kind in "fiu":
                    cols[f"obs.{k}"] = d[()]
            for k in ("rewards", "dones"):
                if k in g:
                    cols[k] = g[k][()]
            b = Bundle(name=f"{os.path.splitext(os.path.basename(path))[0]}-{name}",
                       task_instruction=f"{env.get('env_name', 'robomimic task')} (simulated)",
                       meta={"source_format": "robomimic_hdf5", "env": env.get("env_name"), "env_version": env.get("env_version"),
                             "robot": ",".join((env.get("env_kwargs") or {}).get("robots") or []), "simulated": True, "frames": n, "fps": fps,
                             "final_reward": float(g["rewards"][-1]) if "rewards" in g else None})
            b.telemetry_path = write_telemetry(os.path.join(work, f"robomimic-{name}-{uuid.uuid4().hex[:6]}.parquet"), np.arange(n) / fps, cols)
            b.temp_files.append(b.telemetry_path)
            has_img = [k for k in g.get("obs", {}) if g["obs"][k].ndim == 4]
            vp = os.path.join(work, f"robomimic-{name}-{uuid.uuid4().hex[:6]}.mp4")
            if has_img:
                for k in has_img[:4]:
                    d = g["obs"][k]
                    p = vp.replace(".mp4", f"-{k}.mp4")
                    _frames_to_mp4((d[i] for i in range(d.shape[0])), d.shape[2] - d.shape[2] % 2, d.shape[1] - d.shape[1] % 2, fps, p)
                    b.videos.append((_camera_name(k), p, 0.0))
                    b.temp_files.append(p)
            elif "obs" in g and "robot0_eef_pos" in g["obs"]:
                grip = g["obs"]["robot0_gripper_qpos"][()][:, 0] if "robot0_gripper_qpos" in g["obs"] else None
                _proxy_video(g["obs"]["robot0_eef_pos"][()], grip, fps, vp)
                b.videos.append(("proxy_eef_trace", vp, 0.0))
                b.temp_files.append(vp)
                b.meta["video_is_proxy"] = True
                b.warnings.append("source has no camera images (low-dim dataset): the video is a rendered end-effector trace, not camera footage")
            else:
                b.warnings.append("no images and no end-effector positions: nothing to show; episode cannot be ingested")
            b.provenance = {"format": "robomimic", "source": f"{os.path.basename(path)}#/data/{name}", "source_sha256": sha}
            out.append(b)
    return out


# ----------------------------------------------------------------------------- DROID raw
DROID_SERIES = ["action/cartesian_position", "action/gripper_position", "action/joint_position", "action/cartesian_velocity",
                "observation/robot_state/cartesian_position", "observation/robot_state/gripper_position",
                "observation/robot_state/joint_positions", "observation/robot_state/joint_velocities",
                "observation/robot_state/joint_torques_computed", "observation/robot_state/motor_torques_measured"]


def from_droid_raw(path: str, work: str, limit: int = 3, **_) -> list[Bundle]:
    import h5py
    dirs = [path] if os.path.exists(os.path.join(path, "trajectory.h5")) else sorted(os.path.dirname(p) for p in glob.glob(os.path.join(path, "*", "trajectory.h5")))
    out = []
    for d in dirs[:limit]:
        mfiles = glob.glob(os.path.join(d, "metadata_*.json"))
        md = json.load(open(mfiles[0])) if mfiles else {}
        b = Bundle(name=md.get("uuid") or os.path.basename(os.path.normpath(d)))
        with h5py.File(os.path.join(d, "trajectory.h5"), "r") as f:
            n = f["action/cartesian_position"].shape[0]
            ts = f.get("observation/timestamp/robot_state/robot_timestamp_seconds")
            if ts is not None:
                t = ts[()].astype(np.float64) + f["observation/timestamp/robot_state/robot_timestamp_nanos"][()].astype(np.float64) / 1e9
                t = t - t[0]
            else:
                t = np.arange(n) / 15.0
            dt = np.diff(t)
            rate = 1.0 / float(np.median(dt)) if n > 1 and np.median(dt) > 0 else 15.0
            cols = {s.replace("/", "."): f[s][()] for s in DROID_SERIES if s in f}
            b.task_instruction = str(f.attrs.get("current_task", "") or md.get("current_task", ""))
            cams = {str(md.get(k)): k.replace("_cam_serial", "") for k in ("wrist_cam_serial", "ext1_cam_serial", "ext2_cam_serial") if md.get(k)}
            # camera-vs-robot clock offsets (camera capture timestamps are epoch milliseconds, like control step_start)
            offs = {}
            ctl = f.get("observation/timestamp/control/step_start")
            for serial in cams:
                cap = f.get(f"observation/timestamp/cameras/{serial}_estimated_capture")
                if cap is not None and ctl is not None:
                    offs[serial] = round(float(cap[0] - ctl[0]) / 1000.0, 4)
            succ = bool(f.attrs.get("success", md.get("success", False)))
        vids = sorted(glob.glob(os.path.join(d, "recordings", "MP4", "*.mp4")))
        vids = [v for v in vids if "stereo" not in os.path.basename(v)]
        for v in vids:
            serial = os.path.splitext(os.path.basename(v))[0]
            b.videos.append((_camera_name(cams.get(serial, f"cam_{serial}")), v, 0.0))
        # video is recorded per control step: frame count should equal step count; the nominal fps in the file is not the control rate
        b.meta = {"source_format": "droid_raw_1.0.1", "robot": "franka_panda/fr3 + robotiq", "platform": "DROID",
                  "lab": md.get("lab"), "collector_id": md.get("user_id"), "date": md.get("date"), "scene_id": md.get("scene_id"),
                  "building": md.get("building"), "source_success_flag": succ, "steps": int(n), "control_rate_hz": round(rate, 3),
                  "robot_clock_duration_s": round(float(t[-1]), 3), "camera_serials": cams, "camera_clock_offsets_s": offs,
                  "pii_note": "the collector's personal name present in the source metadata was not imported"}
        b.telemetry_path = write_telemetry(os.path.join(work, f"droid-{uuid.uuid4().hex[:6]}.parquet"), t, cols)
        b.temp_files.append(b.telemetry_path)
        b.provenance = {"format": "droid_raw", "source": b.name, "source_sha256": _sha256(os.path.join(d, "trajectory.h5"))}
        out.append(b)
    return out


def check_time_bases(b: Bundle) -> None:
    """Flag videos whose playback duration disagrees with the telemetry clock (e.g. DROID MP4s are written at a
    nominal 60 fps although frames were captured at the ~15 Hz control rate)."""
    dur = b.meta.get("robot_clock_duration_s")
    steps = b.meta.get("steps")
    if not dur:
        return
    for cam, path, _ in b.videos:
        try:
            info = media.probe(path)
        except media.MediaError:
            continue
        vd, nf = info.get("duration_s") or 0, info.get("frame_count")
        if abs(vd - dur) > max(0.5, 0.05 * dur):
            b.warnings.append(f"camera '{cam}': video plays for {vd:.2f}s but the robot clock spans {dur:.2f}s"
                              + (f" ({nf} frames for {steps} control steps)" if nf else "")
                              + f"; telemetry was rescaled to the video time base (factor {vd / dur:.4f})")
            b.meta.setdefault("time_base_rescale", round(vd / dur, 6))


# ----------------------------------------------------------------------------- BridgeData V2 raw
def from_bridge_raw(path: str, work: str, limit: int = 3, fps: float = 5.0, **_) -> list[Bundle]:
    trajs = sorted({os.path.dirname(os.path.dirname(p)) for p in glob.glob(os.path.join(path, "**", "images0", "im_0.jpg"), recursive=True)})
    s = get_settings()
    out = []
    for tdir in trajs[:limit]:
        rel = os.path.relpath(tdir, path)
        b = Bundle(name="bridge-" + _camera_name(rel.replace(os.sep, "-")))
        lang = os.path.join(tdir, "lang.txt")
        if os.path.exists(lang):
            lines = [x.strip() for x in open(lang, errors="replace").read().splitlines() if x.strip()]
            b.task_instruction = lines[0] if lines else ""
            conf = next((x for x in lines[1:] if x.lower().startswith("confidence")), None)
            if conf:
                b.meta["language_confidence"] = conf.split(":", 1)[-1].strip()
        for cam_dir in sorted(glob.glob(os.path.join(tdir, "images[0-9]*"))):
            n = len(glob.glob(os.path.join(cam_dir, "im_*.jpg")))
            missing = [i for i in range(n) if not os.path.exists(os.path.join(cam_dir, f"im_{i}.jpg"))]
            if missing:
                b.warnings.append(f"{os.path.basename(cam_dir)}: frame numbering has gaps ({missing[:5]}...)")
                continue
            outp = os.path.join(work, f"bridge-{uuid.uuid4().hex[:6]}-{os.path.basename(cam_dir)}.mp4")
            r = subprocess.run([s.ffmpeg_bin, "-v", "error", "-y", "-framerate", str(fps), "-start_number", "0", "-i", os.path.join(cam_dir, "im_%d.jpg"),
                                "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                                "-threads", "1", outp], capture_output=True, text=True, timeout=300)
            if r.returncode != 0:
                b.warnings.append(f"{os.path.basename(cam_dir)}: could not assemble frames: {r.stderr[-200:]}")
                continue
            b.videos.append((os.path.basename(cam_dir), outp, 0.0))
            b.temp_files.append(outp)
            b.meta.setdefault("frames", n)
        b.meta.update({"source_format": "bridge_v2_raw", "platform": "BridgeData V2", "assembled_fps": fps, "video_assembled_from_frames": True})
        for name in ("collection_metadata.json", "config.json"):
            for up in (tdir, *[os.path.join(tdir, *[".."] * k) for k in range(1, 4)]):
                mp = os.path.join(up, name)
                if os.path.exists(mp):
                    try:
                        md = json.load(open(mp))
                        if name == "collection_metadata.json":
                            b.meta.update({k: md[k] for k in ("robot", "environment", "camera_type", "policy_desc", "camera_configuration") if k in md})
                    except ValueError:
                        b.warnings.append(f"{name} is not valid JSON")
                    break
        if not glob.glob(os.path.join(tdir, "obs_dict.pkl")) and not glob.glob(os.path.join(tdir, "policy_out.pkl")):
            b.warnings.append("no action/proprioception files in this sample (images + language only)")
        else:
            b.warnings.append("action/proprioception are Python pickles in this dataset; they are not read (unsafe to deserialize untrusted pickles)")
        b.warnings.append(f"the dataset stores frames, not video: an MP4 was assembled at an assumed {fps:g} fps (BridgeData V2 was collected at 5 Hz)")
        b.provenance = {"format": "bridge_raw", "source": rel}
        out.append(b)
    return out


ADAPTERS = {"mp4_json": from_mp4_json, "lerobot_v21": from_lerobot_v21, "robomimic": from_robomimic, "droid_raw": from_droid_raw,
            "bridge_raw": from_bridge_raw}
SCHEMAS = {"lerobot_v21": ROBOINTER_SCHEMA}


def rescale_telemetry(b: Bundle, work: str) -> None:
    f = b.meta.get("time_base_rescale")
    if not f or not b.telemetry_path:
        return
    import pyarrow as pa
    import pyarrow.parquet as pq
    tbl = pq.read_table(b.telemetry_path)
    t = np.asarray(tbl["timestamp"].to_pylist(), dtype=np.float64) * f
    tbl = tbl.set_column(tbl.column_names.index("timestamp"), "timestamp", pa.array(t))
    pq.write_table(tbl, b.telemetry_path, compression="zstd")


def load(db, batch, bundles: list[Bundle], user_id, license_note: str = "") -> list[dict]:
    """Create episodes for the bundles and hand them to the normal ingestion workflow."""
    from .. import svc_annotation, svc_media
    from ..audit import Actor, audit, emit
    from ..models import AnnotationSchema, Episode
    schema = db.get(AnnotationSchema, batch.schema_id).definition
    report = []
    for b in bundles:
        rec = {"name": b.name, "warnings": list(b.warnings), "videos": [c for c, _, _ in b.videos], "imported_items": 0, "status": "queued"}
        report.append(rec)
        if not b.videos:
            rec["status"] = "skipped: no video could be provided for this episode"
            continue
        ep = Episode(id=uuid.uuid4(), project_id=batch.project_id, batch_id=batch.id, name=b.name[:200], correlation_id=uuid.uuid4().hex,
                     task_instruction=b.task_instruction or "", created_by=user_id,
                     meta={**b.meta, "import": {**b.provenance, "license": license_note, "warnings": b.warnings}})
        db.add(ep)
        db.flush()
        rec["episode_id"] = str(ep.id)
        for cam, path, off in b.videos:
            svc_media.register_object(db, ep, path, "video", f"{cam}.mp4", camera=cam, content_type="video/mp4", user_id=user_id, start_offset_s=off)
        if b.telemetry_path:
            ext = os.path.splitext(b.telemetry_path)[1]
            svc_media.register_object(db, ep, b.telemetry_path, "telemetry", f"telemetry{ext}", content_type="application/octet-stream", user_id=user_id)
        if b.annotations and b.annotations.get("items"):
            # structural check only (duration is unknown until transcode); the annotator's submit runs the full validation
            issues = [i for i in anno.validate_payload(schema, b.annotations, None, [c for c, _, _ in b.videos], final=False) if i["severity"] == "error"]
            if issues:
                rec["warnings"].append(f"imported annotations were NOT loaded: {len(issues)} schema errors, e.g. {issues[0]['message']}")
            else:
                svc_annotation.create_system_revision(db, ep, b.annotations, "import", None, None,
                                                      provenance={"imported_from": b.provenance, "license": license_note}, submitted=False)
                rec["imported_items"] = len(b.annotations["items"])
        emit(db, "episode.ingested", {"episode_id": str(ep.id)}, ep.correlation_id)
        audit(db, Actor("user", user_id), "episode.imported", "episode", ep.id, episode=ep,
              data={"format": b.provenance.get("format"), "source": b.provenance.get("source"), "warnings": len(rec["warnings"]), "imported_items": rec["imported_items"]})
    return report


def cleanup(bundles: list[Bundle]) -> None:
    for b in bundles:
        for p in b.temp_files:
            try:
                os.remove(p)
            except OSError:
                pass
