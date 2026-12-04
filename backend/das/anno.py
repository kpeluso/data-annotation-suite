"""Annotation payloads, task schemas and deterministic validation.

Payload format `das.annotation/v1`:
  {"format": "das.annotation/v1",
   "episode_labels": {<field key>: value},
   "items": [{"id": str, "track": str, "type": <ITEM_TYPES>, "label": str?, "start": s?, "end": s?,
              "t": s?, "text": str?, "confidence": 0..1?, "stream": camera?, "geometry": {...}?,
              "attrs": {...}?}]}

Schema format `das.schema/v1` (stored in annotation_schemas.definition):
  {"format": "das.schema/v1",
   "episode_fields": [{"key","label","type": enum|text|bool|number,"options":[..],"required":bool}],
   "tracks": [{"key","label","type": <ITEM_TYPES>,"labels":[..],"required":bool,"min_items":int,
               "allow_overlap":bool,"text_required":bool,"color":str}],
   "rules": [{"kind": "require_label_if", "field": k, "equals": v, "track": t, "label": l, "severity": ..}]}
"""
import hashlib
import json
import math

ANNOTATION_FORMAT = "das.annotation/v1"
SCHEMA_FORMAT = "das.schema/v1"

# Implementation status of each item type. "editor": full UI editing; "stored": validated, stored,
# imported/exported and shown read-only, no dedicated editor yet.
ITEM_TYPES = {
    "segment": "editor",        # temporal segment (start/end/label/description)
    "event": "editor",          # point event at time t
    "caption": "editor",        # natural-language text grounded to [start, end]
    "frame_label": "editor",    # label at time t
    "bbox": "editor",           # normalized box at time t on a stream
    "polygon": "stored",        # normalized polygon at time t
    "keypoints": "stored",      # named 2D keypoints at time t (hands, skeleton)
    "mask": "stored",           # reference to an RLE/PNG mask artifact
    "object_track": "stored",   # object identity with bbox keyframes
    "gripper_state": "stored",  # open/closed/value over [start, end]
    "trajectory": "stored",     # 2D trace / waypoints or reference to a sensor stream range
    "pose": "stored",           # end-effector / body pose sample(s)
    "point_cloud_ref": "stored",
    "sensor_range": "stored",   # force/torque, tactile, gaze: label over a sensor-stream time range
}
TIME_RANGE_TYPES = {"segment", "caption", "gripper_state", "sensor_range"}
POINT_TYPES = {"event", "frame_label", "bbox", "polygon", "keypoints", "mask", "pose"}
EPS = 0.05  # seconds of tolerance at episode bounds


def empty_payload() -> dict:
    return {"format": ANNOTATION_FORMAT, "episode_labels": {}, "items": []}


def canonical_sha256(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def issue(code, message, severity="error", target_type="episode", target_ref=None, start=None, end=None, category=None):
    return {"code": code, "message": message, "severity": severity, "target_type": target_type,
            "target_ref": target_ref, "start": start, "end": end, "category": category or code.split(".")[0]}


def validate_schema_definition(d: dict) -> list[str]:
    """Validate a task schema definition itself (admin input)."""
    errs = []
    if not isinstance(d, dict):
        return ["schema must be an object"]
    keys = set()
    for f in d.get("episode_fields", []):
        if not f.get("key"):
            errs.append("episode field without key")
        if f.get("type") not in ("enum", "text", "bool", "number"):
            errs.append(f"field {f.get('key')}: unknown type {f.get('type')}")
        if f.get("type") == "enum" and not f.get("options"):
            errs.append(f"field {f.get('key')}: enum needs options")
        if f.get("key") in keys:
            errs.append(f"duplicate field key {f.get('key')}")
        keys.add(f.get("key"))
    tkeys = set()
    for t in d.get("tracks", []):
        if not t.get("key"):
            errs.append("track without key")
        if t.get("type") not in ITEM_TYPES:
            errs.append(f"track {t.get('key')}: unknown type {t.get('type')}")
        if t.get("key") in tkeys:
            errs.append(f"duplicate track key {t.get('key')}")
        tkeys.add(t.get("key"))
    for r in d.get("rules", []):
        if r.get("kind") not in ("require_label_if", "max_gap", "min_coverage"):
            errs.append(f"unknown rule kind {r.get('kind')}")
    return errs


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _coords_ok(pts) -> bool:
    return all(_num(c) and -1e-6 <= c <= 1 + 1e-6 for c in pts)


def validate_payload(schema: dict, payload: dict, duration_s: float | None, streams: list[str] | None = None,
                     final: bool = True) -> list[dict]:
    """Deterministic schema / timestamp / coordinate validation.
    final=False (draft autosave) downgrades 'missing required' problems to warnings."""
    out: list[dict] = []
    miss = "error" if final else "warning"
    if not isinstance(payload, dict) or not isinstance(payload.get("items", []), list):
        return [issue("schema.malformed", "annotation payload is malformed")]
    labels = payload.get("episode_labels") or {}
    fields = {f["key"]: f for f in schema.get("episode_fields", [])}
    for key, f in fields.items():
        v = labels.get(key)
        if v in (None, "", []):
            if f.get("required"):
                out.append(issue("completeness.required_field", f"required field '{f.get('label', key)}' is empty",
                                 miss, "field", key))
            continue
        t = f.get("type")
        if t == "enum" and v not in f.get("options", []):
            out.append(issue("schema.invalid_option", f"'{v}' is not an allowed value for '{key}'", "error", "field", key))
        elif t == "bool" and not isinstance(v, bool):
            out.append(issue("schema.invalid_type", f"'{key}' must be true/false", "error", "field", key))
        elif t == "number" and not _num(v):
            out.append(issue("schema.invalid_type", f"'{key}' must be a number", "error", "field", key))
    for key in labels:
        if key not in fields:
            out.append(issue("schema.unknown_field", f"field '{key}' is not defined by the task schema", "warning", "field", key))

    tracks = {t["key"]: t for t in schema.get("tracks", [])}
    by_track: dict[str, list[dict]] = {k: [] for k in tracks}
    seen_ids = set()
    for it in payload.get("items", []):
        iid = it.get("id")
        if not iid or iid in seen_ids:
            out.append(issue("schema.item_id", "item is missing an id or the id is duplicated", "error", "item", iid))
            continue
        seen_ids.add(iid)
        tr = tracks.get(it.get("track"))
        if tr is None:
            out.append(issue("schema.unknown_track", f"track '{it.get('track')}' is not defined by the task schema", "error", "item", iid))
            continue
        typ = it.get("type")
        if typ != tr["type"]:
            out.append(issue("schema.type_mismatch", f"item type '{typ}' does not match track type '{tr['type']}'", "error", "item", iid))
            continue
        by_track[tr["key"]].append(it)
        if tr.get("labels") and it.get("label") not in tr["labels"]:
            out.append(issue("schema.invalid_label", f"label '{it.get('label')}' is not allowed on track '{tr['key']}'",
                             "error", "item", iid, it.get("start", it.get("t")), it.get("end")))
        if (tr.get("text_required") or typ == "caption") and not (it.get("text") or "").strip():
            out.append(issue("completeness.text", "description text is required", miss, "item", iid, it.get("start"), it.get("end")))
        c = it.get("confidence")
        if c is not None and not (_num(c) and 0 <= c <= 1):
            out.append(issue("schema.confidence", "confidence must be between 0 and 1", "error", "item", iid))
        if streams is not None and it.get("stream") and it["stream"] not in streams:
            out.append(issue("schema.unknown_stream", f"camera '{it['stream']}' does not exist on this episode", "error", "item", iid))
        # ---- timestamps
        if typ in TIME_RANGE_TYPES:
            s, e = it.get("start"), it.get("end")
            if not (_num(s) and _num(e)):
                out.append(issue("timestamp.missing", "start and end times are required", "error", "item", iid))
            else:
                if s < -1e-9 or e <= s:
                    out.append(issue("timestamp.order", f"segment must have 0 <= start < end (got {s:.3f}..{e:.3f})", "error", "item", iid, s, e))
                if duration_s is not None and e > duration_s + EPS:
                    out.append(issue("timestamp.out_of_range", f"segment ends at {e:.3f}s, after the episode end ({duration_s:.3f}s)", "error", "item", iid, s, e))
        elif typ in POINT_TYPES:
            t = it.get("t")
            if not _num(t):
                out.append(issue("timestamp.missing", "time t is required", "error", "item", iid))
            elif t < -1e-9 or (duration_s is not None and t > duration_s + EPS):
                out.append(issue("timestamp.out_of_range", f"time {t:.3f}s is outside the episode", "error", "item", iid, t, t))
        # ---- coordinates (normalized 0..1 image coordinates)
        g = it.get("geometry") or {}
        if typ == "bbox":
            vals = [g.get(k) for k in ("x", "y", "w", "h")]
            if not all(_num(v) for v in vals):
                out.append(issue("coordinate.missing", "bounding box needs x, y, w, h", "error", "item", iid))
            else:
                x, y, w, h = vals
                if w <= 0 or h <= 0 or not _coords_ok([x, y, x + w, y + h]):
                    out.append(issue("coordinate.out_of_range", "bounding box must lie inside the frame (normalized 0..1) with positive size", "error", "item", iid, it.get("t"), it.get("t")))
        elif typ == "polygon":
            pts = g.get("points") or []
            if len(pts) < 3 or not all(isinstance(p, (list, tuple)) and len(p) == 2 and _coords_ok(p) for p in pts):
                out.append(issue("coordinate.out_of_range", "polygon needs >= 3 points with normalized coordinates", "error", "item", iid))
        elif typ == "keypoints":
            pts = g.get("points") or []
            if not pts or not all(isinstance(p, dict) and _coords_ok([p.get("x"), p.get("y")]) for p in pts):
                out.append(issue("coordinate.out_of_range", "keypoints need normalized x/y", "error", "item", iid))
        elif typ == "object_track":
            for kf in g.get("keyframes") or []:
                if not _coords_ok([kf.get("x", -1), kf.get("y", -1)]) or not _num(kf.get("t")):
                    out.append(issue("coordinate.out_of_range", "object track keyframes need t and normalized x/y/w/h", "error", "item", iid))
                    break
        elif typ == "trajectory":
            pts = g.get("points") or []
            if pts and not all(isinstance(p, (list, tuple)) and all(_num(c) for c in p) for p in pts):
                out.append(issue("trajectory.malformed", "trajectory points must be numeric", "error", "item", iid))

    for key, tr in tracks.items():
        items = by_track[key]
        need = max(int(tr.get("min_items") or 0), 1 if tr.get("required") else 0)
        if len(items) < need:
            out.append(issue("completeness.required_track", f"track '{tr.get('label', key)}' needs at least {need} item(s)", miss, "field", f"track:{key}"))
        if tr["type"] == "segment" and not tr.get("allow_overlap", False):
            segs = sorted([i for i in items if _num(i.get("start")) and _num(i.get("end"))], key=lambda i: i["start"])
            for a, b in zip(segs, segs[1:]):
                if b["start"] < a["end"] - 1e-6:
                    out.append(issue("timestamp.overlap", f"segments overlap on track '{key}' ({a['end']:.3f}s > {b['start']:.3f}s)",
                                     "error", "item", b["id"], b["start"], min(a["end"], b["end"])))
    # ---- task-specific rules
    for r in schema.get("rules", []):
        kind = r.get("kind")
        sev = r.get("severity", "error")
        if kind == "require_label_if":
            if labels.get(r.get("field")) == r.get("equals"):
                if not any(i.get("label") == r.get("label") for i in by_track.get(r.get("track"), [])):
                    out.append(issue("task.require_label_if",
                                     f"when {r['field']} is '{r['equals']}', track '{r['track']}' must contain a '{r['label']}' item",
                                     sev if final else "warning", "field", f"track:{r.get('track')}", category="task"))
        elif kind in ("max_gap", "min_coverage") and duration_s:
            segs = sorted([i for i in by_track.get(r.get("track"), []) if _num(i.get("start")) and _num(i.get("end"))], key=lambda i: i["start"])
            if kind == "min_coverage":
                cov = sum(max(0.0, min(i["end"], duration_s) - max(i["start"], 0.0)) for i in segs) / duration_s
                if cov + 1e-9 < float(r.get("value", 0)):
                    out.append(issue("task.min_coverage", f"track '{r['track']}' covers {cov:.0%} of the episode; at least {float(r['value']):.0%} required",
                                     sev if final else "warning", "field", f"track:{r['track']}", category="task"))
            else:
                prev = 0.0
                for i in segs + [{"start": duration_s, "end": duration_s}]:
                    if i["start"] - prev > float(r.get("value", 1e9)) + 1e-6:
                        out.append(issue("task.max_gap", f"unlabelled gap of {i['start'] - prev:.2f}s on track '{r['track']}'",
                                         sev if final else "warning", "field", f"track:{r['track']}", prev, i["start"], category="task"))
                    prev = max(prev, i["end"])
    return out


def completeness(schema: dict, payload: dict) -> float:
    """Fraction of required fields/tracks that are filled in (1.0 when nothing is required)."""
    labels = (payload or {}).get("episode_labels") or {}
    items = (payload or {}).get("items") or []
    total = done = 0
    for f in schema.get("episode_fields", []):
        if f.get("required"):
            total += 1
            done += labels.get(f["key"]) not in (None, "", [])
    for t in schema.get("tracks", []):
        need = max(int(t.get("min_items") or 0), 1 if t.get("required") else 0)
        if need:
            total += 1
            done += sum(1 for i in items if i.get("track") == t["key"]) >= need
    return 1.0 if total == 0 else done / total


def validate_telemetry(sensor_streams: list[dict], duration_s: float | None) -> list[dict]:
    """Trajectory / robot-state checks on the stored stats of each sensor stream."""
    out = []
    for s in sensor_streams:
        st = s.get("stats") or {}
        name = s.get("name")
        if st.get("nan_count") or st.get("inf_count"):
            out.append(issue("trajectory.non_finite", f"sensor stream '{name}' contains NaN/Inf values", "error", "episode", f"sensor:{name}"))
        if st.get("non_monotonic_timestamps"):
            out.append(issue("trajectory.timestamps", f"sensor stream '{name}' has non-monotonic timestamps", "error", "episode", f"sensor:{name}"))
        if st.get("max_step_z") is not None and st["max_step_z"] > 12:
            out.append(issue("trajectory.discontinuity", f"sensor stream '{name}' has a sample-to-sample jump of {st['max_step_z']:.1f} sigma",
                             "warning", "episode", f"sensor:{name}"))
        if duration_s and st.get("duration_s") and abs(st["duration_s"] - duration_s) > max(1.0, 0.1 * duration_s):
            out.append(issue("synchronization.telemetry_duration", f"sensor stream '{name}' spans {st['duration_s']:.2f}s but the video is {duration_s:.2f}s",
                             "warning", "episode", f"sensor:{name}"))
    return out


def validate_sync(streams: list[dict]) -> list[dict]:
    """Multi-camera synchronization checks from probed stream metadata."""
    out = []
    durs = [(s["camera"], s["duration_s"] + (s.get("start_offset_s") or 0)) for s in streams if s.get("duration_s")]
    if len(durs) > 1:
        lo, hi = min(d for _, d in durs), max(d for _, d in durs)
        if hi - lo > max(0.5, 0.05 * hi):
            out.append(issue("synchronization.duration_mismatch",
                             "camera streams differ in length: " + ", ".join(f"{c}={d:.2f}s" for c, d in durs), "warning"))
    return out


DEFAULT_SCHEMA = {
    "format": SCHEMA_FORMAT,
    "episode_fields": [
        {"key": "outcome", "label": "Task outcome", "type": "enum", "options": ["success", "partial", "failure"], "required": True},
        {"key": "usable", "label": "Usable for training", "type": "bool", "required": True},
        {"key": "notes", "label": "Notes", "type": "text", "required": False},
    ],
    "tracks": [
        {"key": "actions", "label": "Actions", "type": "segment", "required": True, "allow_overlap": False, "color": "#2f6fed",
         "labels": ["reach", "grasp", "lift", "move", "place", "release", "retract", "push", "idle", "other"]},
        {"key": "subgoals", "label": "Subgoals", "type": "segment", "required": False, "allow_overlap": False, "color": "#0e9f8e", "labels": []},
        {"key": "events", "label": "Events", "type": "event", "required": False, "color": "#b7791f",
         "labels": ["contact", "grasp_closed", "release_open", "object_dropped", "collision"]},
        {"key": "errors", "label": "Errors / mistakes", "type": "segment", "required": False, "allow_overlap": True, "color": "#d64545",
         "labels": ["missed_grasp", "slip", "collision", "wrong_object", "hesitation", "other"]},
        {"key": "captions", "label": "Captions", "type": "caption", "required": False, "allow_overlap": True, "color": "#7a5af8", "labels": []},
        {"key": "objects", "label": "Objects (boxes)", "type": "bbox", "required": False, "color": "#e8590c",
         "labels": ["target_object", "gripper", "container", "obstacle"]},
    ],
    "rules": [
        {"kind": "require_label_if", "field": "outcome", "equals": "success", "track": "actions", "label": "grasp", "severity": "warning"},
        {"kind": "min_coverage", "track": "actions", "value": 0.5, "severity": "warning"},
    ],
}

# Example policy. These numbers are STARTING DEFAULTS for a demo project, not a universal quality standard.
DEFAULT_POLICY = {
    "format": "das.policy/v1",
    "note": "Example defaults - tune per project. Agreement alone is not proof of correctness.",
    "routing": {
        "blind_review": True,                    # reviewer records an independent pass before seeing the annotation
        "segment_iou_threshold": 0.5,            # segments below this overlap count as a temporal disagreement
        "compare_tracks": ["actions"],           # tracks compared between annotator and blind reviewer pass
        "adjudicate_on_critical_finding": True,
        "adjudicate_on_uncertain": True,
        "adjudicate_on_flag": True,
        "adjudicate_on_label_disagreement": True,
        "adjudicate_on_segment_disagreement": True,
        "adjudicate_on_human_machine_conflict": True,   # human approves but a machine reviewer reports a critical defect
        "machine_critical_min_confidence": 0.8,
        "reject_action": "rework",               # rework | adjudication
        "max_rework_rounds": 2,                  # after this many rounds a reject goes to adjudication
        "require_machine_review": True,
    },
    "batch": {
        "require_all_resolved": True,            # every episode must be approved or indeterminate before the gate runs
        "thresholds": [
            {"metric": "schema_completeness", "op": ">=", "value": 1.0, "on_fail": "rework"},
            {"metric": "episode_pass_rate", "op": ">=", "value": 0.90, "on_fail": "rework"},
            {"metric": "residual_critical_defect_rate", "op": "<=", "value": 0.0, "on_fail": "reject"},
            {"metric": "residual_major_defect_rate", "op": "<=", "value": 0.05, "on_fail": "rework"},
            {"metric": "indeterminate_rate", "op": "<=", "value": 0.10, "on_fail": "rework"},
            {"metric": "human_review_coverage", "op": ">=", "value": 1.0, "on_fail": "rework"},
        ],
    },
}


def validate_policy_definition(d: dict) -> list[str]:
    errs = []
    if not isinstance(d, dict) or "routing" not in d or "batch" not in d:
        return ["policy needs 'routing' and 'batch' sections"]
    if d["routing"].get("reject_action", "rework") not in ("rework", "adjudication"):
        errs.append("routing.reject_action must be rework or adjudication")
    for t in d["batch"].get("thresholds", []):
        if t.get("op") not in (">=", "<=", ">", "<", "=="):
            errs.append(f"threshold {t.get('metric')}: bad operator")
        if not _num(t.get("value")):
            errs.append(f"threshold {t.get('metric')}: value must be numeric")
        if t.get("on_fail", "rework") not in ("rework", "reject"):
            errs.append(f"threshold {t.get('metric')}: on_fail must be rework or reject")
    return errs
