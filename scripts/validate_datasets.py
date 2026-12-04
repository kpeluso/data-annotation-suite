#!/usr/bin/env python3
"""Drive every episode of the "Dataset validation: ..." projects through the complete workflow over the LIVE
HTTP API (the same calls the browser makes): assignment -> annotation (seeded from imported annotations when
present) -> blind review -> final review (one forced disagreement per batch -> adjudication) -> batch gate ->
decision -> reproducibility check -> export -> download. Also fetches HLS manifests/segments/posters/telemetry.
Writes a machine-readable report (default dataset-samples/validation-run.json).
Dev only: needs EMAIL_MODE=dev_mailbox and the demo users from `das.cli seed-demo`.
"""
import io
import json
import re
import sys
import tarfile
import time

import httpx

API = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
OUT = sys.argv[2] if len(sys.argv) > 2 else "dataset-samples/validation-run.json"


class S:
    def __init__(self, email):
        self.c = httpx.Client(base_url=API, timeout=120)
        for attempt in range(4):   # another session may request/consume a link for the same demo user concurrently
            self.c.post("/api/auth/request-link", json={"email": email}).raise_for_status()
            box = self.c.get("/api/dev/mailbox", params={"email": email}).json()
            tok = re.search(r"#token=([\w-]+)", box[0]["text"]).group(1)
            r = self.c.post("/api/auth/verify", json={"token": tok})
            if r.status_code == 200:
                break
            time.sleep(1 + attempt)
        r.raise_for_status()
        self.user = r.json()["user"]

    def req(self, m, url, body=None, ok=(200, 201, 202, 204)):
        r = self.c.request(m, url, json=body)
        if r.status_code not in ok:
            raise RuntimeError(f"{m} {url} -> {r.status_code} {r.text[:500]}")
        return r.json() if r.content and r.headers.get("content-type", "").startswith("application/json") else r

    def get(self, u): return self.req("GET", u)
    def post(self, u, b=None): return self.req("POST", u, b)
    def put(self, u, b=None): return self.req("PUT", u, b)


def wait(fn, what, timeout=600):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(1)
    raise RuntimeError("timeout waiting for " + what)


def default_items(schema, dur, cam):
    """Plausible human-style annotation for schemas without imported annotations (default example schema)."""
    tr = {t["key"]: t for t in schema["tracks"]}
    items = []
    if "actions" in tr:
        labs = tr["actions"].get("labels") or ["reach", "grasp", "move", "place"]
        cuts = [0.0, 0.3, 0.5, 0.8, 0.97]
        for i in range(4):
            items.append({"id": f"a{i}", "track": "actions", "type": "segment", "label": labs[i % len(labs)], "start": round(cuts[i] * dur, 3), "end": round(cuts[i + 1] * dur, 3)})
    if "captions" in tr:
        items.append({"id": "c0", "track": "captions", "type": "caption", "start": 0.0, "end": round(0.5 * dur, 3), "text": "The arm approaches and grasps the object."})
    if "objects" in tr:
        items.append({"id": "b0", "track": "objects", "type": "bbox", "label": (tr["objects"].get("labels") or ["object"])[0], "t": round(0.4 * dur, 3), "stream": cam,
                      "geometry": {"kind": "bbox", "x": 0.4, "y": 0.4, "w": 0.2, "h": 0.2}})
    return items


def main():
    owner, annot, rev, adj = S("owner@demo.test"), S("annotator@demo.test"), S("reviewer@demo.test"), S("adjudicator@demo.test")
    report = {"api": API, "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "projects": []}
    for pr in owner.get("/api/auth/me")["projects"]:
        if not pr["name"].startswith("Dataset validation"):
            continue
        prep = {"project": pr["name"], "batches": []}
        report["projects"].append(prep)
        for b in owner.get(f"/api/projects/{pr['id']}/batches"):
            if b["status"] in ("accepted", "rejected", "exported"):
                continue
            bid = b["id"]
            brep = {"batch": b["name"], "episodes": [], "problems": []}
            prep["batches"].append(brep)
            eps = owner.get(f"/api/batches/{bid}/episodes")
            eps = eps["episodes"] if isinstance(eps, dict) else eps
            owner.post(f"/api/batches/{bid}/assign", {"annotator_ids": [annot.user["id"]], "reviewer_ids": [rev.user["id"]]})
            for n, e in enumerate(eps):
                eid = e["id"]
                d = owner.get(f"/api/episodes/{eid}")
                er = {"name": d["name"], "duration_s": d["duration_s"], "streams": [], "telemetry_streams": 0, "path": []}
                brep["episodes"].append(er)
                # ---- media evidence
                for st in d["streams"]:
                    m = owner.c.get(st["hls_url"])
                    variants = re.findall(r"^(?!#)(\S+)$", m.text, re.M)
                    pl = owner.c.get(st["hls_url"].replace("master.m3u8", variants[0]))
                    segs = re.findall(r"^(?!#)(\S+)$", pl.text, re.M)
                    seg = owner.c.get(st["hls_url"].replace("master.m3u8", variants[0].rsplit("/", 1)[0] + "/" + segs[0]))
                    poster = owner.c.get(st["poster_url"])
                    er["streams"].append({"camera": st["camera"], "width": st.get("width"), "height": st.get("height"), "fps": st.get("fps"),
                                          "duration_s": st.get("duration_s"), "renditions": variants, "segments_first_rendition": len(segs),
                                          "first_segment_bytes": len(seg.content), "first_segment_is_mpegts": seg.content[:1] == b"G",
                                          "master_status": m.status_code, "poster_bytes": len(poster.content)})
                tele = owner.get(f"/api/episodes/{eid}/telemetry")
                tl = tele["streams"] if isinstance(tele, dict) else tele
                er["telemetry_streams"] = len(tl)
                er["telemetry_names"] = [t["name"] for t in tl][:20]
                # ---- annotate
                state = owner.get(f"/api/episodes/{eid}")["state"]
                if state in ("assigned", "annotating", "rework"):   # resumable: skip when a previous run already submitted
                    ws = annot.post(f"/api/episodes/{eid}/annotation/start")
                    draft, schema = ws["draft"], annot.get(f"/api/episodes/{eid}/annotation")["schema"]
                    payload = draft["payload"]
                    er["imported_items"] = len(payload.get("items", []))
                    if not payload.get("items"):
                        payload["items"] = default_items(schema, d["duration_s"], d["streams"][0]["camera"])
                    payload["episode_labels"] = {"outcome": "success", "usable": True, "notes": "dataset validation run"}
                    r = annot.put(f"/api/episodes/{eid}/annotation/draft", {"payload": payload, "base_seq": draft["autosave_seq"]})
                    errs = [i for i in r["issues"] if i["severity"] == "error"]
                    er["draft_issues"] = {"errors": len(errs), "warnings": len(r["issues"]) - len(errs), "examples": [i["message"] for i in r["issues"][:4]]}
                    if errs:   # clamp items to the transcoded duration and drop anything still invalid, as a human would fix them
                        bad = {i.get("target_ref") for i in errs}
                        payload["items"] = [it for it in payload["items"] if it["id"] not in bad]
                        r = annot.put(f"/api/episodes/{eid}/annotation/draft", {"payload": payload, "base_seq": r["autosave_seq"]})
                        er["draft_issues"]["removed_invalid_items"] = len(bad)
                    annot.post(f"/api/episodes/{eid}/annotation/submit")
                    er["submitted_items"] = len(payload["items"])
                    er["path"].append("submitted")
                    wait(lambda: owner.get(f"/api/episodes/{eid}")["state"] == "independent_review", "independent_review")
                # ---- blind + final review; the first episode of each batch gets a deliberate disagreement
                disagree = n == 0
                phase = rev.get(f"/api/episodes/{eid}/review")["phase"]
                if phase == "blind":
                    rev.post(f"/api/episodes/{eid}/review/blind", {"payload": {"episode_labels": {"outcome": "partial" if disagree else "success", "usable": True}, "items": []}})
                rw = rev.get(f"/api/episodes/{eid}/review")
                er["path"].append("blind_review_done")
                er["machine_reviews"] = [{"type": m["reviewer_type"], "provider": m["provenance"].get("provider"), "verdict": m["verdict"], "findings": len(m["findings"])}
                                         for m in rw.get("machine_reviews", [])]
                rev.post(f"/api/episodes/{eid}/review/final", {"verdict": "approve", "summary": "validation run", "confidence": 0.8, "findings": []})
                st = wait(lambda: (lambda s: s if s in ("episode_approved", "adjudication", "rework") else None)(owner.get(f"/api/episodes/{eid}")["state"]), "routing")
                er["path"].append(st)
                if st == "adjudication":
                    o = adj.get(f"/api/episodes/{eid}/adjudication")["open"]
                    er["adjudication_reasons"] = o["reasons"]
                    adj.post(f"/api/episodes/{eid}/adjudication/resolve", {"decision": "accept_annotator", "rationale": "Outcome is success: the object ends in the target location."})
                    st = wait(lambda: (lambda s: s if s in ("episode_approved",) else None)(owner.get(f"/api/episodes/{eid}")["state"]), "approved after adjudication")
                    er["path"].append(st)
                elif st == "rework":
                    brep["problems"].append(f"{d['name']}: routed to rework by machine review")
            # ---- batch gate
            dash = owner.get(f"/api/batches/{bid}/dashboard")
            if dash["blockers"]:
                brep["problems"].append("gate blocked: " + json.dumps(dash["blockers"])[:300])
                continue
            owner.post(f"/api/batches/{bid}/qa/run")
            res = wait(lambda: owner.get(f"/api/batches/{bid}/dashboard")["pending_result"], "qa result")
            brep["gate"] = {"recommended": res["recommended_outcome"], "failed_checks": [c["metric"] for c in res["checks"] if not c["passed"]],
                            "metrics": {k: v for k, v in res["metrics"].items() if not isinstance(v, (dict, list))}}
            dec = owner.post(f"/api/batches/{bid}/qa/decide", {"outcome": "accept", "rationale": "Validation run: accepted to exercise the export path."})
            brep["gate"]["decision"] = dec["result"]["outcome"]
            brep["gate"]["override"] = dec["result"]["is_override"]
            brep["gate"]["reproduced"] = owner.get(f"/api/qa/results/{res['id']}/verify")["reproduced"]
            job = owner.post(f"/api/batches/{bid}/exports", {"lerobot": True})
            done = wait(lambda: next((j for j in owner.get(f"/api/batches/{bid}/exports") if j["id"] == job["id"] and j["status"] in ("done", "failed")), None), "export")
            brep["export"] = {"status": done["status"]}
            if done["status"] == "done":
                blob = owner.c.get(f"/api/exports/{job['id']}/download").content
                with tarfile.open(fileobj=io.BytesIO(blob)) as tf:
                    members = {m.name: m.size for m in tf.getmembers() if m.isfile()}
                    man = json.load(tf.extractfile(next(n for n in members if n.endswith("manifest.json"))))
                brep["export"].update({"bytes": len(blob), "files": members, "episodes": man.get("episode_count"), "format": man.get("format")})
    report["finished"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    json.dump(report, open(OUT, "w"), indent=1)
    print(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
