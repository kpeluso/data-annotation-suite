"""Batch gate: a failing batch -> rework -> passing batch; override rules; blockers; policy versions."""
import copy

from tests.conftest import wait_for
from tests.helpers import annotate, blind, final, make_episode, new_batch, wait_state


def run_gate(owner, bid):
    before = {r["id"] for r in owner.get(f"/api/batches/{bid}/dashboard")["history"]}
    owner.post(f"/api/batches/{bid}/qa/run")
    return wait_for(lambda: (lambda d: d["pending_result"] if d["pending_result"] and d["pending_result"]["id"] not in before else None)(
        owner.get(f"/api/batches/{bid}/dashboard")), what="QA result")


def test_failing_batch_is_reworked_then_accepted(world):
    w = world
    owner, adjud = w["owner"], w["adjudicator"]
    # a stricter policy version for this test: at most 0% indeterminate episodes
    pol = copy.deepcopy(w["policy"]["versions"][0]["definition"])
    for t in pol["batch"]["thresholds"]:
        if t["metric"] == "indeterminate_rate":
            t["value"] = 0.0
    newpol = owner.post(f"/api/projects/{w['project_id']}/policies", {"name": "Strict", "definition": pol})
    bid = owner.post(f"/api/projects/{w['project_id']}/batches", {"name": "Gate batch", "task_definition_id": w["task"]["id"], "qa_policy_id": newpol["id"]})["id"]
    eps = [make_episode(w, bid, f"gate-{i}", cameras=("front",), telemetry=False) for i in range(2)]
    owner.post(f"/api/batches/{bid}/assign", {"annotator_ids": [w["annotator"].user["id"]], "reviewer_ids": [w["reviewer"].user["id"]]})

    # blocked while work is unresolved
    r = owner.c.post(f"/api/batches/{bid}/qa/run")
    assert r.status_code == 409 and r.json()["code"] == "qa_blocked" and r.json()["details"]["blockers"][0]["state"] == "assigned"

    annotate(w, eps[0]); blind(w, eps[0]); final(w, eps[0])
    wait_state(owner, eps[0], "episode_approved")
    annotate(w, eps[1]); blind(w, eps[1]); final(w, eps[1], "uncertain")           # uncertain -> adjudication
    wait_state(owner, eps[1], "adjudication")
    w["adjudicator"].post(f"/api/episodes/{eps[1]}/adjudication/resolve", {"decision": "indeterminate", "rationale": "Camera occluded for the whole grasp."})

    res = run_gate(owner, bid)
    failing = [c for c in res["checks"] if not c["passed"]]
    assert res["recommended_outcome"] == "rework"
    assert {c["metric"] for c in failing} == {"episode_pass_rate", "indeterminate_rate"}      # 1 of 2 passed; 50% indeterminate
    assert res["metrics"]["episode_pass_rate"] == 0.5 and res["metrics"]["indeterminate_rate"] == 0.5
    assert res["policy"]["batch"]["thresholds"] == pol["batch"]["thresholds"] and res["policy_version_id"] == newpol["versions"][0]["id"]
    assert owner.get(f"/api/batches/{bid}")["status"] == "batch_qa"
    # accepting against the recommendation requires a rationale and is recorded as an override
    assert owner.c.post(f"/api/batches/{bid}/qa/decide", json={"outcome": "accept"}).json()["code"] == "override_rationale_required"
    # rework: nothing failed deterministically, so the admin must pick the episodes
    assert owner.c.post(f"/api/batches/{bid}/qa/decide", json={"outcome": "rework"}).json()["code"] == "rework_targets_required"
    dec = owner.post(f"/api/batches/{bid}/qa/decide", {"outcome": "rework", "rationale": "Re-annotate the first episode with tighter boundaries.",
                                                       "rework_episode_ids": [eps[0]]})
    assert dec["batch_status"] == "rework" and dec["result"]["outcome"] == "rework" and dec["result"]["is_override"] is False
    assert owner.get(f"/api/episodes/{eps[0]}")["state"] == "rework" and owner.get(f"/api/episodes/{eps[0]}")["approved_revision_id"] is None

    # policy can be relaxed with a NEW version (old result keeps its snapshot)
    pol2 = copy.deepcopy(pol)
    pol2["batch"]["thresholds"] = [t for t in pol2["batch"]["thresholds"] if t["metric"] not in ("indeterminate_rate", "episode_pass_rate")]
    owner.post(f"/api/policies/{newpol['id']}/versions", {"name": "Strict", "definition": pol2})
    annotate(w, eps[0]); final(w, eps[0])
    wait_state(owner, eps[0], "episode_approved")
    res2 = run_gate(owner, bid)
    assert res2["recommended_outcome"] == "accept" and res2["policy_version_id"] != res["policy_version_id"]
    assert owner.get(f"/api/qa/results/{res['id']}/verify")["reproduced"] is True          # the old, failing result still reproduces
    dec = owner.post(f"/api/batches/{bid}/qa/decide", {"outcome": "reject", "rationale": "Customer withdrew this batch entirely."})
    assert dec["batch_status"] == "rejected" and dec["result"]["is_override"] is True
    assert owner.get(f"/api/episodes/{eps[0]}")["state"] == "rejected" and owner.get(f"/api/episodes/{eps[1]}")["state"] == "indeterminate"
    hist = owner.get(f"/api/batches/{bid}/dashboard")["history"]
    assert [h["outcome"] for h in hist] == ["reject", "rework"]
    acts = [a["action"] for a in owner.get(f"/api/projects/{w['project_id']}/audit", params={"batch_id": bid, "action": "batch.qa"})]
    assert acts.count("batch.qa_decided") == 2 and acts.count("batch.qa_computed") == 2
    # exports of a non-accepted batch are refused unless explicitly provisional
    assert owner.c.post(f"/api/batches/{bid}/exports", json={}).json()["code"] == "batch_not_accepted"
    assert adjud.c.post(f"/api/batches/{bid}/exports", json={"allow_provisional": True}).status_code == 403


def test_machine_reviewers_route_conflicts_and_bad_media_fails_cleanly(world):
    w = world
    owner = w["owner"]
    bid = new_batch(w, "Machine batch")["id"]
    ep = make_episode(w, bid, "machine-ep", cameras=("front",), telemetry=False)
    owner.post(f"/api/batches/{bid}/assign", {"annotator_ids": [w["annotator"].user["id"]], "reviewer_ids": [w["reviewer"].user["id"]]})
    from das import fixtures
    payload = fixtures.good_payload(owner.get(f"/api/episodes/{ep}")["duration_s"])
    payload["items"][5]["text"] = "The arm grasps the block. [mock:critical]"
    annotate(w, ep, payload)
    blind(w, ep); final(w, ep, "approve")            # human approves, mock VLM reports a critical defect
    wait_state(owner, ep, "adjudication")
    adj = w["adjudicator"].get(f"/api/episodes/{ep}/adjudication")["open"]
    assert adj["reasons"] == ["human_machine_conflict"] and adj["disagreement"]["machine_critical"][0]["reviewer_type"] == "vlm"
    mock = next(r for r in adj["reviews"] if r["provenance"]["provider"] == "mock")
    assert mock["verdict"] == "reject" and mock["findings"][0]["target_ref"] == "c1" and mock["findings"][0]["evidence"] == {"marker": "[mock:critical]"}
    # machine output never replaced the human work: the annotator revision is untouched and the human review is still there
    assert adj["annotator_revision"]["payload"]["items"][5]["text"].endswith("[mock:critical]")
    assert sum(1 for r in adj["reviews"] if r["reviewer_type"] == "human") == 2
    acts = [a for a in owner.get(f"/api/projects/{w['project_id']}/audit", params={"episode_id": ep, "action": "review.machine_skipped"})]
    assert acts[0]["data"] == {"reviewer": "vlm", "reason": "VLM_PROVIDER / VLM_API_KEY not configured"}

    # a corrupt "video" produces an actionable ingest error instead of a stuck episode; retry works after a good upload
    import os
    from tests.helpers import upload
    bad = owner.post(f"/api/batches/{bid}/episodes", {"name": "bad-media", "task_instruction": "", "meta": {}})["id"]
    p = os.path.join(fixtures.workdir("tests"), "broken.mp4")
    open(p, "wb").write(b"this is not a video" * 50)
    upload(owner, bad, p, "video", "front")
    owner.post(f"/api/episodes/{bad}/ingest")
    wait_state(owner, bad, "ingest_failed")
    err = owner.get(f"/api/episodes/{bad}")["ingest_errors"][0]
    assert err["code"] == "transcode_failed" and "not a readable video" in err["message"] and "retry" in err["message"]
    assert owner.get(f"/api/batches/{bid}/dashboard")["blockers"][-1]["code"] == "ingest_failed"
    assert owner.c.post(f"/api/episodes/{bad}/uploads", json={"filename": "x.exe", "kind": "video", "size_bytes": 10, "camera": "side"}).status_code == 422
    good = fixtures.make_video(os.path.join(fixtures.workdir("tests"), "good.mp4"), seconds=3)
    upload(owner, bad, good, "video", "side")
    owner.post(f"/api/episodes/{bad}/ingest")
    wait_state(owner, bad, "ingest_failed")          # the broken original is still attached, so it still fails
    owner.post(f"/api/uploads/{err['asset_id']}/discard")   # detach it (the stored original is kept, marked invalid)
    owner.post(f"/api/episodes/{bad}/ingest")
    wait_state(owner, bad, "ready")
    d = owner.get(f"/api/episodes/{bad}")
    assert [s["camera"] for s in d["streams"]] == ["side"] and {a["status"] for a in d["assets"]} == {"invalid", "uploaded"}
