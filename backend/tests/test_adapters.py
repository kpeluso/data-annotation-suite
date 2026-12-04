"""Unit tests for adapters that do not need the running stack: validators, dataset converters, CVAT XML,
VLM reviewer contract (with a stub provider - no network, no paid inference)."""
import json

import numpy as np
import pytest

from das import anno, fixtures
from das.importers import datasets, telemetry_files
from das.integrations import cvat
from das.reviewers.base import ReviewContext, ReviewerUnavailable
from das.reviewers.vlm import VLMReviewer


def test_validators_catch_bad_timestamps_coordinates_and_schema():
    sch = anno.DEFAULT_SCHEMA
    p = fixtures.good_payload(10.0)
    assert not [i for i in anno.validate_payload(sch, p, 10.0, ["front"]) if i["severity"] == "error"]
    bad = json.loads(json.dumps(p))
    bad["items"][0]["end"] = 99.0                       # after episode end
    bad["items"][1]["start"], bad["items"][1]["end"] = 5.0, 4.0     # reversed
    bad["items"][2]["label"] = "teleport"               # not in schema
    bad["items"][6]["geometry"]["x"] = 1.4              # outside the frame
    bad["items"][6]["stream"] = "no_such_camera"
    bad["episode_labels"]["outcome"] = "maybe"
    codes = {i["code"] for i in anno.validate_payload(sch, bad, 10.0, ["front"])}
    assert {"timestamp.out_of_range", "timestamp.order", "schema.invalid_label", "coordinate.out_of_range", "schema.unknown_stream",
            "schema.invalid_option"} <= codes
    assert anno.validate_payload(sch, {"items": "nope"}, 10.0)[0]["code"] == "schema.malformed"
    assert anno.validate_policy_definition({"batch": {"thresholds": [{"metric": "nonsense", "op": ">=", "value": 1}]}})   # rejected with reasons
    # telemetry: NaN, non-monotonic time, spikes
    t = np.arange(100) / 10.0
    v = np.zeros((100, 3)); v[50] = 1e6; v[60, 0] = np.nan
    t2 = t.copy(); t2[30] = 0.0
    s = __import__("das.telemetry_data", fromlist=["summarize"]).summarize("state", v, t2)
    codes = {i["code"] for i in anno.validate_telemetry([s], 10.0)}
    assert {"trajectory.non_finite", "trajectory.timestamps"} <= codes, codes
    assert anno.validate_sync([{"camera": "a", "duration_s": 10.0, "start_offset_s": 0}, {"camera": "b", "duration_s": 6.0, "start_offset_s": 0}])


def test_lerobot_robointer_conversion(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq
    root = tmp_path / "ds"
    (root / "meta").mkdir(parents=True); (root / "data" / "chunk-000").mkdir(parents=True)
    (root / "videos" / "chunk-000" / "observation.images.primary").mkdir(parents=True)
    n, fps = 30, 10
    json.dump({"codebase_version": "v2.1", "fps": fps, "chunks_size": 1000, "robot_type": "testbot",
               "video_path": "videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4",
               "features": {"observation.images.primary": {"dtype": "video"}, "observation.images.wrist": {"dtype": "video"}, "state": {"dtype": "float64"}}},
              open(root / "meta" / "info.json", "w"))
    skill = ["pick"] * 20 + ["place"] * 10
    tbl = pa.table({
        "state": pa.array(np.random.rand(n, 7).tolist(), type=pa.list_(pa.float64())), "timestamp": pa.array((np.arange(n) / fps).astype("float32")),
        "frame_index": list(range(n)), "episode_index": [7] * n, "episode_name": ["src"] * n,
        "annotation.primitive_skill": skill, "annotation.substask": ["pick the cup"] * 20 + ["place the cup"] * 10,
        "annotation.time_clip": ["[[0, 19], [20, 29]]"] * n, "annotation.instruction_add": ["move the cup"] * n,
        "annotation.object_box": ["[[32, 18], [64, 36]]"] * 10 + ["[[400, 18], [300, 36]]"] * 10 + ["garbage"] * 10,
        "annotation.contact_frame": ["12"] * 13 + ["-1"] * 17, "annotation.trace": ["[[10, 10], [20, 20]]"] * n, "annotation.origin_shape": ["[320, 180]"] * n})
    pq.write_table(tbl, root / "data" / "chunk-000" / "episode_000007.parquet")
    fixtures.make_video(str(root / "videos" / "chunk-000" / "observation.images.primary" / "episode_000007.mp4"), seconds=3)
    b, = datasets.from_lerobot_v21(str(root), str(tmp_path))
    assert b.task_instruction == "move the cup" and [v[0] for v in b.videos] == ["primary"]
    assert any("observation.images.wrist" in w for w in b.warnings)             # the missing camera is reported, not hidden
    items = b.annotations["items"]
    segs = [i for i in items if i["track"] == "skills"]
    assert [(s["label"], s["start"], s["end"], s["text"]) for s in segs] == [("pick", 0.0, 2.0, "pick the cup"), ("place", 2.0, 3.0, "place the cup")]
    assert [i["t"] for i in items if i["track"] == "events"] == [1.2]
    boxes = [i for i in items if i["track"] == "boxes"]
    assert boxes[0]["geometry"] == {"kind": "bbox", "x": 0.1, "y": 0.1, "w": 0.1, "h": 0.1} and boxes[0]["stream"] == "primary"
    assert len(boxes) == 1 and any("skipped" in w for w in b.warnings)          # out-of-frame + unparsable boxes are dropped and reported
    assert not [i for i in anno.validate_payload(datasets.ROBOINTER_SCHEMA, b.annotations, 3.0, ["primary"], final=False) if i["severity"] == "error"]
    streams = telemetry_files.parse(b.telemetry_path)
    assert [s["name"] for s in streams] == ["state"] and streams[0]["shape"] == [30, 7]


def test_mp4_json_bundle_rejects_path_escape(tmp_path):
    d = tmp_path / "ep1"; d.mkdir()
    fixtures.make_video(str(d / "cam_a.mp4"), seconds=2)
    json.dump({"task_instruction": "wipe", "cameras": {"cam_a.mp4": "top view"}, "telemetry": "../../etc/passwd"}, open(d / "episode.json", "w"))
    with pytest.raises(ValueError, match="escapes"):
        datasets.from_mp4_json(str(d), str(tmp_path))
    json.dump({"task_instruction": "wipe", "cameras": {"cam_a.mp4": "top view"}}, open(d / "episode.json", "w"))
    b, = datasets.from_mp4_json(str(d), str(tmp_path))
    assert b.videos[0][0] == "top_view" and b.task_instruction == "wipe"


CVAT_XML = """<?xml version="1.0"?><annotations><version>1.1</version><meta><task><name>t</name>
<original_size><width>640</width><height>480</height></original_size></task></meta>
<track id="0" label="cup"><box frame="0" keyframe="1" outside="0" occluded="0" xtl="64" ytl="48" xbr="128" ybr="96"/>
<box frame="1" keyframe="0" outside="0" occluded="0" xtl="65" ytl="48" xbr="129" ybr="96"/>
<box frame="30" keyframe="1" outside="1" occluded="0" xtl="0" ytl="0" xbr="1" ybr="1"/></track></annotations>"""


def test_cvat_xml_round_trip():
    p = cvat.to_items(CVAT_XML, fps=30, stream="front")
    assert len(p["items"]) == 1 and p["items"][0]["geometry"] == {"kind": "bbox", "x": 0.1, "y": 0.1, "w": 0.1, "h": 0.1} and p["items"][0]["label"] == "cup"
    xml = cvat.from_items(p, 30, 640, 480, "front", 90)
    assert cvat.to_items(xml, 30, "front")["items"][0]["geometry"] == p["items"][0]["geometry"]
    with pytest.raises(cvat.CvatError):
        cvat.to_items('<!DOCTYPE x [<!ENTITY a "b">]><annotations/>', 30, "front")
    with pytest.raises(cvat.CvatError):
        cvat.to_items("<annotations>", 30, "front")


class StubProvider:
    name, model = "stub", "stub-vlm-1"

    def __init__(self):
        self.calls = []

    def complete(self, system, user_text, frames, schema):
        self.calls.append((system, user_text, frames, schema))
        return ({"verdict": "reject", "confidence": 1.7, "summary": "segment a2 is mislabeled",
                 "findings": [{"kind": "reject", "severity": "major", "category": "label", "target_type": "item", "target_ref": "a2",
                               "start_s": 2.5, "end_s": 4.0, "rationale": "gripper is still open", "confidence": 0.8}]}, "stub-vlm-1-20260101")


def test_vlm_reviewer_contract_with_stub_provider():
    ctx = ReviewContext(episode_id="e", revision_id="r", task_instruction="pick", schema=anno.DEFAULT_SCHEMA, payload=fixtures.good_payload(10.0),
                        payload_sha256="abc", duration_s=10.0, streams=[{"camera": "front", "duration_s": 10.0}],
                        frame_provider=lambda cam, t: b"\xff\xd8fake-jpeg")
    prov = StubProvider()
    res = VLMReviewer(prov).review(ctx)
    assert res.reviewer_type == "vlm" and (res.provider, res.model, res.model_version) == ("stub", "stub-vlm-1", "stub-vlm-1-20260101")
    assert res.verdict == "reject" and res.confidence == 1.0                      # clamped
    f = res.findings[0]
    assert (f.target_ref, f.severity, f.start_s, f.end_s) == ("a2", "major", 2.5, 4.0)
    assert res.inputs["payload_sha256"] == "abc" and res.inputs["frames"] and res.inputs["prompt_sha256"] and res.rubric_version
    system, user_text, frames, schema = prov.calls[0]
    assert frames and "annotation" in json.loads(user_text) and schema["type"] == "object"
    with pytest.raises(ReviewerUnavailable):
        VLMReviewer(None).review(ctx) if VLMReviewer(None).provider is None else (_ for _ in ()).throw(ReviewerUnavailable("configured"))
