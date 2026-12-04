"""Telemetry (robot state / actions) summarisation: bounded previews + stats for the timeline and for
the deterministic trajectory validators. The full-resolution data stays in the original uploaded asset."""
import math

import numpy as np

MAX_PREVIEW_POINTS = 400
MAX_PREVIEW_CHANNELS = 16


def summarize(name: str, values, timestamps=None, rate_hz: float | None = None, kind: str = "vector", channels: list[str] | None = None) -> dict:
    """values: array-like [T] or [T, D]. Returns kwargs for a SensorStream row."""
    arr = np.asarray(values, dtype=np.float64)
    if arr.ndim == 1:
        arr = arr[:, None]
    arr = arr.reshape(arr.shape[0], -1)
    T, D = arr.shape
    finite = np.isfinite(arr)
    ts = np.asarray(timestamps, dtype=np.float64) if timestamps is not None else None
    if ts is None and rate_hz:
        ts = np.arange(T) / rate_hz
    if ts is None:
        ts = np.arange(T, dtype=np.float64)  # sample index when no clock is known
    non_mono = bool(T > 1 and np.any(np.diff(ts) < 0))
    clean = np.where(finite, arr, 0.0)
    max_step_z = None
    if T > 2:
        d = np.abs(np.diff(clean, axis=0))
        sd = d.std(axis=0)
        z = np.where(sd > 1e-12, d.max(axis=0) / np.where(sd > 1e-12, sd, 1), 0.0)
        max_step_z = float(z.max()) if z.size else None
    idx = np.unique(np.linspace(0, T - 1, min(T, MAX_PREVIEW_POINTS)).astype(int)) if T else np.array([], dtype=int)
    dshow = min(D, MAX_PREVIEW_CHANNELS)
    span = float(ts[-1] - ts[0]) if T > 1 else 0.0
    est_rate = rate_hz or ((T - 1) / span if span > 0 and timestamps is not None else None)
    def r(x):
        x = float(x)
        return round(x, 6) if math.isfinite(x) else None
    return {
        "name": name, "kind": kind, "shape": [int(T), int(D)], "sample_count": int(T), "rate_hz": r(est_rate) if est_rate else None,
        "channels": (channels or [f"{name}[{i}]" for i in range(D)])[:D],
        "preview": {"t": [r(x - ts[0]) for x in ts[idx]], "values": [[r(v) for v in clean[idx, j]] for j in range(dshow)],
                    "truncated_channels": D > dshow, "time_base": "seconds" if (timestamps is not None or rate_hz) else "sample_index"},
        "stats": {"min": [r(x) for x in clean.min(axis=0)[:dshow]] if T else [], "max": [r(x) for x in clean.max(axis=0)[:dshow]] if T else [],
                  "mean": [r(x) for x in clean.mean(axis=0)[:dshow]] if T else [],
                  "nan_count": int(np.isnan(arr).sum()), "inf_count": int(np.isinf(arr).sum()),
                  "non_monotonic_timestamps": non_mono, "max_step_z": max_step_z,
                  "duration_s": r(span) if (timestamps is not None or rate_hz) else None},
    }
