"""Parse an uploaded telemetry file into SensorStream summaries.
Supported: .json ({"streams": {name: {"t": [...], "values": [[...]]}}} or {"t": [...], name: [...]}),
.csv (first column t/time/timestamp, numeric columns grouped as one stream per column),
.parquet (LeRobot-style: columns action / observation.state / timestamp), .h5/.hdf5 (robomimic/DROID-like)."""
import csv
import json
import os

import numpy as np

from ..telemetry_data import summarize

MAX_ROWS = 2_000_000


def parse(path: str) -> list[dict]:
    ext = os.path.splitext(path)[1].lower()
    if ext == ".json":
        return _json(path)
    if ext == ".csv":
        return _csv(path)
    if ext == ".parquet":
        return parquet_streams(path)
    if ext in (".h5", ".hdf5"):
        return hdf5_streams(path)
    raise ValueError(f"unsupported telemetry format '{ext}' (supported: .json, .csv, .parquet, .h5/.hdf5)")


def _json(path):
    d = json.load(open(path))
    out = []
    if isinstance(d.get("streams"), dict):
        for name, s in d["streams"].items():
            out.append(summarize(name, s["values"], s.get("t"), s.get("rate_hz"), s.get("kind", "vector"), s.get("channels")))
    else:
        t = d.get("t") or d.get("timestamp")
        for name, v in d.items():
            if name not in ("t", "timestamp") and isinstance(v, list) and v and isinstance(v[0], (int, float, list)):
                out.append(summarize(name, v, t))
    if not out:
        raise ValueError("no numeric streams found in JSON telemetry")
    return out


def _csv(path):
    with open(path, newline="") as f:
        rows = list(csv.reader(f))
    if len(rows) < 2:
        raise ValueError("CSV telemetry needs a header and at least one row")
    if len(rows) > MAX_ROWS:
        raise ValueError("CSV telemetry too large")
    hdr = rows[0]
    data = np.array([[float(x) if x not in ("", "nan", "NaN") else np.nan for x in r] for r in rows[1:]], dtype=np.float64)
    tcol = next((i for i, h in enumerate(hdr) if h.strip().lower() in ("t", "time", "timestamp", "timestamp_s")), None)
    t = data[:, tcol] if tcol is not None else None
    return [summarize(h, data[:, i], t) for i, h in enumerate(hdr) if i != tcol]


def parquet_streams(path, columns: list[str] | None = None, fps: float | None = None) -> list[dict]:
    import pyarrow.parquet as pq
    tbl = pq.read_table(path)
    names = tbl.column_names
    t = np.asarray(tbl["timestamp"].to_pylist(), dtype=np.float64) if "timestamp" in names else None
    out = []
    for c in names:
        if columns is not None and c not in columns:
            continue
        if c in ("timestamp", "frame_index", "episode_index", "index", "task_index"):
            continue
        typ = str(tbl.schema.field(c).type)
        if not any(k in typ for k in ("float", "double", "int", "list")) or "string" in typ or "struct" in typ or "binary" in typ:
            continue
        try:
            vals = np.asarray(tbl[c].to_pylist(), dtype=np.float64)
        except (ValueError, TypeError):
            continue  # ragged / non-numeric column
        if vals.ndim > 2:
            vals = vals.reshape(vals.shape[0], -1)
        kind = "gripper" if "gripper" in c else ("pose" if "pose" in c or "eef" in c else "vector")
        out.append(summarize(c, vals, t, None if t is not None else fps, kind))
    return out


def hdf5_streams(path, group: str | None = None, rate_hz: float | None = None) -> list[dict]:
    """Summarise every numeric dataset [T, ...] under `group` (default: root), skipping images (ndim > 2)."""
    import h5py
    out = []
    with h5py.File(path, "r") as f:
        root = f[group] if group else f

        def visit(name, obj):
            if isinstance(obj, h5py.Dataset) and obj.ndim in (1, 2) and obj.shape[0] > 1 and obj.dtype.kind in "fiu" and obj.shape[0] <= MAX_ROWS:
                kind = "gripper" if "gripper" in name else ("pose" if ("pos" in name or "quat" in name or "cartesian" in name) else
                                                            "force_torque" if ("force" in name or "torque" in name) else "vector")
                out.append(summarize(name, obj[()], None, rate_hz, kind))
        root.visititems(visit)
    if not out:
        raise ValueError("no numeric time-series datasets found in HDF5 file")
    return out
