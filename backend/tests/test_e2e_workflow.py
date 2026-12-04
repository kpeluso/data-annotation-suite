"""End-to-end: ingest -> HLS transcode -> annotate -> blind independent review -> forced disagreement ->
adjudication -> rework loop -> batch quality gate (reproducible) -> export. Everything goes through the
public HTTP API, NATS JetStream and the DBOS workflows - nothing is mocked except the VLM/Argus models."""
import io
import json
import tarfile

import pyarrow.parquet as pq

from das import fixtures
from tests.conftest import wait_for
from tests.helpers import annotate, blind, final, make_episode, new_batch, wait_state


def test_full_lifecycle(world):
    w = world
    owner, annot, reviewer, adjud, customer = w["owner"], w["annotator"], w["reviewer"], w["adjudicator"], w["customer"]
    batch = new_batch(w, "E2E batch")
    bid = batch["id"]

    # ---------------- ingestion + transcoding
    eps = [make_episode(w, bid, f"ep-{i}") for i in range(3)]
    detail = owner.get(f"/api/episodes/{eps[0]}")
    assert [s["camera"] for s in detail["streams"]] == ["front", "wrist"]
    assert all(s["transcode_status"] == "done" and s["fps"] == 15 and s["width"] == 320 for s in detail["streams"])
    assert detail["duration_s"] and abs(detail["duration_s"] - 6.0) < 0.3
    assert {s["name"] for s in detail["sensor_streams"]} == {"observation.state", "gripper"}
    st = detail["streams"][0]
    master = owner.c.get(st["hls_url"])
    assert master.status_code == 200 and "#EXT-X-STREAM-INF" in master.text and "240p/index.m3u8" in master.text
    media_pl = owner.c.get(st["hls_url"].replace("master.m3u8", "240p/index.m3u8")).text
    assert "#EXT-X-ENDLIST" in media_pl and "seg_00000.ts" in media_pl
    seg = owner.c.get(st["hls_url"].replace("master.m3u8", "240p/seg_00000.ts"), headers={"Range": "bytes=0-187"})
    assert seg.status_code == 206 and seg.content[0] == 0x47  # MPEG-TS sync byte
    assert owner.c.get(st["poster_url"]).headers["content-type"] == "image/jpeg"
    tele = owner.get(f"/api/episodes/{eps[0]}/telemetry")
    assert tele[1]["shape"] == [120, 7] and len(tele[1]["preview"]["t"]) == 120

    # ---------------- assignment (independence enforced)
    r = owner.c.post(f"/api/episodes/{eps[0]}/assign", json={"annotator_id": annot.user["id"], "reviewer_id": annot.user["id"]})
    assert r.status_code == 422
    res = owner.post(f"/api/batches/{bid}/assign", {"annotator_ids": [annot.user["id"]], "reviewer_ids": [reviewer.user["id"]]})
    assert res["assigned"] == 3
    q = annot.get("/api/me/queue")
    assert {e["id"] for e in q["annotate"]} >= set(eps)

    # ---------------- episode 0: clean pass
    annotate(w, eps[0])
    # blind review is enforced by the API: no annotation content before the independent pass
    assert reviewer.get(f"/api/episodes/{eps[0]}/annotation").get("blinded") is True
    ws = reviewer.get(f"/api/episodes/{eps[0]}/review")
    assert ws["phase"] == "blind" and ws["annotation"] is None and ws["machine_reviews"] == []
    assert reviewer.c.post(f"/api/episodes/{eps[0]}/review/final", json={"verdict": "approve", "findings": []}).status_code == 409
    assert reviewer.c.get(f"/api/episodes/{eps[0]}/revisions").status_code == 403
    blind(w, eps[0])
    ws = reviewer.get(f"/api/episodes/{eps[0]}/review")
    assert ws["phase"] == "final" and ws["annotation"]["payload"]["episode_labels"]["outcome"] == "success"
    types = {(m["reviewer_type"], m["provenance"]["provider"]) for m in ws["machine_reviews"]}
    assert types == {("deterministic", "das"), ("vlm", "mock"), ("argus", "argus")}   # real VLM skipped: no credentials
    prov = next(m for m in ws["machine_reviews"] if m["provenance"]["provider"] == "mock")["provenance"]
    assert prov["model"] == "mock-vlm" and prov["rubric_version"] and prov["executed_at"] and prov["inputs"]["payload_sha256"]
    final(w, eps[0])
    wait_state(owner, eps[0], "episode_approved")

    # ---------------- episode 1: forced disagreement -> adjudication
    annotate(w, eps[1])
    blind(w, eps[1], labels={"outcome": "failure", "usable": True})        # reviewer independently says "failure"
    final(w, eps[1], "approve")                                              # ...even with an approving verdict
    wait_state(owner, eps[1], "adjudication")
    assert annot.c.get(f"/api/episodes/{eps[1]}/adjudication").status_code == 403
    aw = adjud.get(f"/api/episodes/{eps[1]}/adjudication")
    assert aw["open"]["reasons"] == ["label_disagreement"]
    assert aw["open"]["disagreement"]["label_diffs"] == [{"field": "outcome", "annotator": "success", "reviewer": "failure"}]
    assert aw["open"]["reviewer_proposal"]["episode_labels"]["outcome"] == "failure"
    assert adjud.c.post(f"/api/episodes/{eps[1]}/adjudication/resolve", json={"decision": "accept_reviewer", "rationale": ""}).status_code == 422
    out = adjud.post(f"/api/episodes/{eps[1]}/adjudication/resolve",
                     {"decision": "accept_reviewer", "rationale": "Frame at 5.2s shows the block outside the bowl: failure."})
    assert out["state"] == "episode_approved"
    revs = owner.get(f"/api/episodes/{eps[1]}/revisions")
    assert [r["origin"] for r in revs] == ["annotator", "adjudicator"] and revs[0]["payload"]["episode_labels"]["outcome"] == "success"
    assert revs[1]["payload"]["episode_labels"]["outcome"] == "failure" and revs[1]["parent_revision_id"] == revs[0]["id"]

    # ---------------- episode 2: reject -> rework -> approve
    annotate(w, eps[2])
    blind(w, eps[2])
    final(w, eps[2], "reject", [{"kind": "reject", "severity": "major", "category": "boundary", "target_type": "item", "target_ref": "a2",
                                 "start_s": 1.5, "end_s": 2.4, "stream": "front", "rationale": "Grasp ends too late.", "confidence": 0.8}])
    wait_state(owner, eps[2], "rework")
    ann = annot.get(f"/api/episodes/{eps[2]}/annotation")
    assert ann["feedback"]["reviews"][0]["findings"][0]["rationale"] == "Grasp ends too late."
    assert ann["feedback"]["reviews"][0]["provenance"]["reviewer"] is None       # reviewer identity not shown to the annotator
    dur = owner.get(f"/api/episodes/{eps[2]}")["duration_s"]
    fixed = fixtures.good_payload(dur)
    fixed["items"][1]["end"] = round(0.38 * dur, 3)
    fixed["items"][2]["start"] = round(0.38 * dur, 3)
    annotate(w, eps[2], fixed)
    assert reviewer.get(f"/api/episodes/{eps[2]}/review")["phase"] == "final"    # re-review skips the blind pass
    final(w, eps[2])
    wait_state(owner, eps[2], "episode_approved")

    # ---------------- batch quality gate
    dash = owner.get(f"/api/batches/{bid}/dashboard")
    assert dash["blockers"] == [] and dash["live"]["would_recommend"] == "accept"
    owner.post(f"/api/batches/{bid}/qa/run")
    pending = wait_for(lambda: owner.get(f"/api/batches/{bid}/dashboard")["pending_result"], what="QA result")
    m = pending["metrics"]
    assert m["episodes_total"] == 3 and m["episode_pass_rate"] == 1.0 and m["schema_completeness"] == 1.0
    assert round(m["adjudication_rate"], 3) == 0.333 and round(m["rework_rate"], 3) == 0.333 and round(m["first_pass_rate"], 3) == 0.333
    assert round(m["reviewer_agreement_rate"], 3) == 0.667 and round(m["found_major_defect_rate"], 3) == 0.667
    assert m["strata"]["defects_by_category"] == {"adjudicated_disagreement": 1, "boundary": 1}
    assert m["strata"]["defects_by_camera"] == {"front": 1} and m["strata"]["defects_by_annotation_class"] == {"grasp": 1}
    pm = m["per_model"]["vlm:mock:mock-vlm"]
    assert pm["reviews"] == 4 and pm["fn"] == 2 and pm["recall"] == 0.0 and pm["precision"] is None
    assert pending["recommended_outcome"] == "accept" and all(c["passed"] for c in pending["checks"])
    assert owner.get(f"/api/qa/results/{pending['id']}/verify") == {
        "reproduced": True, "metric_differences": [], "recomputed_outcome": "accept", "recorded_outcome": "accept", "inputs_sha256_matches": True}
    assert owner.c.post(f"/api/batches/{bid}/qa/decide", json={"outcome": "reject"}).status_code == 422     # override needs rationale
    assert annot.c.post(f"/api/batches/{bid}/qa/decide", json={"outcome": "accept"}).status_code == 403
    dec = owner.post(f"/api/batches/{bid}/qa/decide", {"outcome": "accept", "rationale": "meets policy"})
    assert dec["batch_status"] == "accepted" and dec["result"]["is_override"] is False
    assert owner.get(f"/api/episodes/{eps[1]}")["state"] == "accepted"
    assert owner.get(f"/api/qa/results/{pending['id']}/verify")["reproduced"] is True     # still reproducible after the decision

    # ---------------- export
    job = owner.post(f"/api/batches/{bid}/exports", {"lerobot": True})
    done = wait_for(lambda: next((j for j in owner.get(f"/api/batches/{bid}/exports") if j["id"] == job["id"] and j["status"] == "done"), None), what="export")
    blob = owner.c.get(done["artifacts"][0]["download_url"]).content
    tar = tarfile.open(fileobj=io.BytesIO(blob))
    names = set(tar.getnames())
    assert {"manifest.json", "episodes.jsonl", "annotations/items.parquet", "audit.jsonl", "lerobot/annotations/frame_labels.parquet"} <= names
    manifest = json.load(tar.extractfile("manifest.json"))
    assert manifest["format"] == "das.export/v1" and manifest["provisional"] is False and manifest["quality_result"]["outcome"] == "accept"
    lines = [json.loads(x) for x in tar.extractfile("episodes.jsonl").read().decode().splitlines()]
    e1 = next(x for x in lines if x["episode_id"] == eps[1])
    assert e1["annotation"]["payload"]["episode_labels"]["outcome"] == "failure" and e1["annotation"]["origin"] == "adjudicator"
    assert e1["lineage"]["adjudications"][0]["decision"] == "accept_reviewer" and len(e1["streams"]) == 2 and e1["streams"][0]["original"]["sha256"]
    assert {r["reviewer_type"] for r in e1["lineage"]["reviews"]} == {"human", "deterministic", "vlm", "argus"}
    items = pq.read_table(io.BytesIO(tar.extractfile("annotations/items.parquet").read())).to_pylist()
    assert len(items) == 21 and {i["type"] for i in items} == {"segment", "event", "caption", "bbox"}
    frames = pq.read_table(io.BytesIO(tar.extractfile("lerobot/annotations/frame_labels.parquet").read()))
    assert frames.num_rows > 100
    audit_actions = [json.loads(x)["action"] for x in tar.extractfile("audit.jsonl").read().decode().splitlines()]
    for needed in ("episode.transition", "annotation.submitted", "review.final_recorded", "adjudication.resolved", "batch.qa_decided"):
        assert needed in audit_actions
    wait_state(owner, eps[0], "exported")
    assert owner.get(f"/api/batches/{bid}")["status"] == "exported"

    # ---------------- audit trail reconstructs the episode's history
    tr = [(t["from"], t["to"]) for t in owner.get(f"/api/episodes/{eps[1]}")["transitions"]]
    assert tr == [("ingested", "validating"), ("validating", "ready"), ("ready", "assigned"), ("assigned", "annotating"),
                  ("annotating", "submitted"), ("submitted", "independent_review"), ("independent_review", "adjudication"),
                  ("adjudication", "episode_approved"), ("episode_approved", "batch_qa"), ("batch_qa", "accepted"), ("accepted", "exported")]
    au = owner.get(f"/api/projects/{w['project_id']}/audit", params={"episode_id": eps[1], "action": "adjudication"})
    assert au[0]["rationale"].startswith("Frame at 5.2s") and au[0]["actor"]["email"] == "adjudicator@acme.test"

    # ---------------- customer: only explicitly shared, accepted results
    assert customer.c.get(f"/api/batches/{bid}/dashboard").status_code == 404
    owner.patch(f"/api/batches/{bid}", {"shared_with_customers": True})
    cd = customer.get(f"/api/batches/{bid}/dashboard")
    assert cd["result"]["outcome"] == "accept" and "per_annotator" not in cd["result"]["metrics"] and cd["exports_allowed"] is False
    assert customer.c.get(done["artifacts"][0]["download_url"]).status_code == 404
    owner.patch(f"/api/batches/{bid}", {"customer_exports_allowed": True})
    assert customer.c.get(done["artifacts"][0]["download_url"]).status_code == 200
    assert customer.get(f"/api/episodes/{eps[1]}/annotation")["approved"]["payload"]["episode_labels"]["outcome"] == "failure"
    assert customer.c.post(f"/api/batches/{bid}/exports", json={}).status_code == 403
    assert [r["batch"]["id"] for r in customer.get("/api/reports/batches")] == [bid]
