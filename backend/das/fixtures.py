"""Small synthetic fixtures (no third-party data): generated videos + telemetry."""
import json
import math
import os
import subprocess

from .config import get_settings


def make_video(path: str, seconds: float = 8.0, size: str = "320x240", fps: int = 15, variant: int = 0) -> str:
    """A few-hundred-KB H.264 test clip with a burned-in timestamp so seeking can be checked by eye."""
    src = ["testsrc2", "smptebars", "rgbtestsrc"][variant % 3]
    vf = "drawtext=text='%{pts\\:hms}':x=10:y=10:fontsize=20:fontcolor=white:box=1:boxcolor=black@0.6"
    cmd = [get_settings().ffmpeg_bin, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-threads", "1", "-f", "lavfi",
           "-i", f"{src}=size={size}:rate={fps}:duration={seconds}", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", path]
    r = subprocess.run(cmd[:-6] + ["-vf", vf] + cmd[-6:], capture_output=True)
    if r.returncode != 0:  # ffmpeg builds without fontconfig/drawtext: fall back to a clip without the overlay
        r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0:
        raise RuntimeError("ffmpeg could not create the synthetic clip: " + r.stderr.decode()[-300:])
    return path


def make_telemetry(path: str, seconds: float = 8.0, rate_hz: float = 20.0, bad: bool = False) -> str:
    n = int(seconds * rate_hz)
    t = [round(i / rate_hz, 4) for i in range(n)]
    joints = [[round(math.sin(0.5 * ti + j), 5) for j in range(7)] for ti in t]
    gripper = [[1.0 if 2.0 < ti < 5.5 else 0.0] for ti in t]
    if bad:
        joints[n // 2][3] = float("nan")
    with open(path, "w") as f:
        json.dump({"streams": {"observation.state": {"t": t, "values": joints, "kind": "vector",
                                                     "channels": [f"joint_{j}" for j in range(7)]},
                               "gripper": {"t": t, "values": gripper, "kind": "gripper", "channels": ["gripper_closed"]}}}, f)
    return path


def good_payload(duration: float) -> dict:
    d = duration
    seg = lambda i, lab, a, b: {"id": f"a{i}", "track": "actions", "type": "segment", "label": lab, "start": round(a * d, 3), "end": round(b * d, 3)}  # noqa: E731
    return {"episode_labels": {"outcome": "success", "usable": True, "notes": ""},
            "items": [seg(1, "reach", 0.0, 0.25), seg(2, "grasp", 0.25, 0.4), seg(3, "move", 0.4, 0.7), seg(4, "place", 0.7, 0.9),
                      {"id": "e1", "track": "events", "type": "event", "label": "contact", "t": round(0.25 * d, 3)},
                      {"id": "c1", "track": "captions", "type": "caption", "start": 0.0, "end": round(0.4 * d, 3),
                       "text": "The arm reaches for the block and closes the gripper."},
                      {"id": "b1", "track": "objects", "type": "bbox", "label": "target_object", "t": round(0.3 * d, 3), "stream": "front",
                       "geometry": {"kind": "bbox", "x": 0.4, "y": 0.45, "w": 0.15, "h": 0.2}}]}


def workdir(name: str) -> str:
    d = os.path.join(get_settings().work_dir, name)
    os.makedirs(d, exist_ok=True)
    return d
