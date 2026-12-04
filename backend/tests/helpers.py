import os

import httpx

from das import fixtures
from tests.conftest import wait_for


def new_batch(w, name):
    return w["owner"].post(f"/api/projects/{w['project_id']}/batches",
                           {"name": name, "task_definition_id": w["task"]["id"], "qa_policy_id": w["policy"]["id"]})


def upload(owner, ep_id, path, kind, camera=None, content_type="video/mp4"):
    size = os.path.getsize(path)
    up = owner.post(f"/api/episodes/{ep_id}/uploads", {"filename": os.path.basename(path), "kind": kind, "content_type": content_type,
                                                       "size_bytes": size, "camera": camera})
    assert up["mode"] == "single"
    with open(path, "rb") as f:   # the browser talks to object storage directly with the presigned URL
        r = httpx.put(up["url"], content=f.read(), headers=up["headers"])
    assert r.status_code == 200, r.text
    owner.post(f"/api/uploads/{up['asset_id']}/complete")
    return up["asset_id"]


def make_episode(w, batch_id, name, cameras=("front", "wrist"), seconds=6.0, telemetry=True, wait=True):
    owner = w["owner"]
    ep = owner.post(f"/api/batches/{batch_id}/episodes", {"name": name, "task_instruction": "Pick up the block.", "meta": {"robot": "test-arm"}})
    d = fixtures.workdir("tests")
    for i, cam in enumerate(cameras):
        p = fixtures.make_video(os.path.join(d, f"{cam}.mp4"), seconds=seconds, variant=i)
        upload(owner, ep["id"], p, "video", cam)
    if telemetry:
        p = fixtures.make_telemetry(os.path.join(d, "telemetry.json"), seconds=seconds)
        upload(owner, ep["id"], p, "telemetry", content_type="application/json")
    owner.post(f"/api/episodes/{ep['id']}/ingest")
    if wait:
        wait_state(owner, ep["id"], "ready")
    return ep["id"]


def state(s, ep_id):
    return s.get(f"/api/episodes/{ep_id}")["state"]


def wait_state(s, ep_id, want, timeout=120):
    want = (want,) if isinstance(want, str) else want
    return wait_for(lambda: (lambda st: st if st in want else None)(state(s, ep_id)), timeout=timeout, what=f"episode state {want}")


def annotate(w, ep_id, payload=None, who="annotator"):
    a = w[who]
    d = a.post(f"/api/episodes/{ep_id}/annotation/start")["draft"]
    dur = w["owner"].get(f"/api/episodes/{ep_id}")["duration_s"]
    payload = payload or fixtures.good_payload(dur)
    r = a.put(f"/api/episodes/{ep_id}/annotation/draft", {"payload": payload, "base_seq": d["autosave_seq"]})
    assert not [i for i in r["issues"] if i["severity"] == "error"], r["issues"]
    a.post(f"/api/episodes/{ep_id}/annotation/submit")
    wait_state(w["owner"], ep_id, "independent_review")
    return payload


def blind(w, ep_id, labels=None, items=None, who="reviewer"):
    w[who].post(f"/api/episodes/{ep_id}/review/blind", {"payload": {"episode_labels": labels or {"outcome": "success", "usable": True}, "items": items or []}})


def final(w, ep_id, verdict="approve", findings=None, who="reviewer"):
    w[who].post(f"/api/episodes/{ep_id}/review/final", {"verdict": verdict, "summary": "test review", "confidence": 0.9, "findings": findings or []})
