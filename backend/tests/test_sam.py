"""SAM 3.1 integration without the network: response grammar, IoU, and the box-checking reviewer with a stubbed API."""
from das.integrations import sam
from das.reviewers.base import ReviewContext
from das.reviewers.sam import SamReviewer

LINE = ("<0f>0<|box;x1=389;y1=200;x2=479;y2=250;w=640;h=360;c=0.85|><|mask;x=0;y=0;c=0.85;data=51,91,!abc|>,"
        "3<|box;x1=0;y1=0;x2=63;y2=35;w=640;h=360;c=0.5|><|mask;x=0;y=0;data=36,64,!x|>\n<2f>0<|box;x1=389;y1=200;x2=479;y2=249;w=640;h=360|><|mask;x=0;y=0;data=1,1,~z|>\n")


def test_parse_response_grammar():
    f = sam.parse(LINE)
    assert sorted(f) == [0, 2] and [d["object_id"] for d in f[0]] == [0, 3]
    d = f[0][0]
    assert abs(d["x"] - 389 / 640) < 1e-4 and abs(d["w"] - 91 / 640) < 1e-4 and abs(d["h"] - 51 / 360) < 1e-4 and d["confidence"] == 0.85
    assert f[2][0]["confidence"] is None
    assert sam.parse("") == {}


def test_iou():
    a = {"x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2}
    assert abs(sam.iou(a, a) - 1.0) < 1e-9 and sam.iou(a, {"x": 0.5, "y": 0.5, "w": 0.1, "h": 0.1}) == 0.0
    assert abs(sam.iou(a, {"x": 0.2, "y": 0.1, "w": 0.2, "h": 0.2}) - 1 / 3) < 1e-6


def _ctx(items, settings=None):
    c = ReviewContext(episode_id="e", revision_id="r", task_instruction="", schema={}, payload={"items": items}, payload_sha256="x", duration_s=10.0)
    c.video_provider = lambda cam: ("/nonexistent/v.mp4", 0.0)
    c.project_settings = settings or {}
    return c


def _box(i, t, x, y, w, h, label="container"):
    return {"id": i, "track": "objects", "type": "bbox", "label": label, "t": t, "stream": "front", "geometry": {"kind": "bbox", "x": x, "y": y, "w": w, "h": h}}


def test_reviewer_compares_boxes(monkeypatch):
    prompts = []
    monkeypatch.setattr(sam, "configured", lambda: True)
    monkeypatch.setattr(sam, "make_proxy", lambda src, out: {"path": out, "fps": 2.0, "frames": 20, "duration_s": 10.0})

    def fake(proxy, concept, purpose="", ref=""):
        prompts.append(concept)
        det = {"object_id": 0, "x": 0.6, "y": 0.5, "w": 0.2, "h": 0.2, "confidence": 0.9}
        return {"frames": {i: [det] for i in range(0, 10)}, "billed_frames": 50, "usd": 0.01, "response_id": "resp_x"}
    monkeypatch.setattr(sam, "segment_video", fake)
    items = [_box("good", 1.0, 0.6, 0.5, 0.2, 0.2), _box("loose", 2.0, 0.6, 0.5, 0.35, 0.3), _box("wrong", 3.0, 0.05, 0.05, 0.1, 0.1),
             _box("late", 8.0, 0.6, 0.5, 0.2, 0.2)]
    res = SamReviewer().review(_ctx(items, {"sam": {"concepts": {"container": "bowl"}}}))
    by = {f.target_ref: f for f in res.findings}
    assert prompts == ["bowl"] and res.reviewer_type == "sam" and res.provider == "meta"
    assert "good" not in by
    assert by["loose"].kind == "correction" and by["loose"].severity == "minor" and by["loose"].correction["geometry"]["w"] == 0.2
    assert by["wrong"].kind == "reject" and by["wrong"].severity == "critical"
    assert by["late"].category == "sam.not_visible"
    assert res.verdict == "reject" and res.inputs["usd"] == 0.01


def test_reviewer_without_boxes_costs_nothing(monkeypatch):
    monkeypatch.setattr(sam, "segment_video", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not be called")))
    res = SamReviewer().review(_ctx([{"id": "s", "track": "actions", "type": "segment", "label": "grasp", "start": 0, "end": 1}]))
    assert res.verdict == "approve" and res.findings == [] and res.inputs["calls"] == []
