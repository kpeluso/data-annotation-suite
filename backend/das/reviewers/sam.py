"""Machine reviewer backed by Meta SAM 3.1: checks the annotator's bounding boxes against what the model finds.

For every (camera, label) that has boxes, SAM is asked once for that label's concept (project setting
`sam.concepts[label]`, default: the label with underscores as spaces) on a low-frame-rate proxy of the camera's video.
Each box is compared with SAM's detections on the nearest frame (intersection over union, IoU):
  IoU >= 0.5                      fine
  0.2 <= IoU < 0.5                minor flag, SAM's box offered as a correction
  IoU < 0.2                       major flag; critical "reject" when IoU < 0.1 and SAM is >= 80 % confident
  concept visible elsewhere but not at that moment      minor flag
  concept never found in the clip                       reported as unverifiable (no judgement)
No boxes -> SAM is not called and nothing is billed. Output is advice; it never edits the annotation.
"""
import os
import time

from ..config import get_settings
from ..integrations import sam
from .base import Finding, ReviewContext, ReviewerUnavailable, ReviewResult

RUBRIC_VERSION = "sam-box-iou/1"


class SamReviewer:
    name = "sam"

    def available(self):
        return (True, "") if sam.configured() else (False, "META_API_KEY not configured")

    def review(self, ctx: ReviewContext) -> ReviewResult:
        s = get_settings()
        t0 = time.monotonic()
        base = dict(reviewer_type="sam", provider="meta", model=s.sam_model, model_version=s.sam_model, rubric_version=RUBRIC_VERSION)
        boxes = [i for i in ctx.payload.get("items", []) if i.get("type") == "bbox" and i.get("label") and i.get("stream")
                 and isinstance(i.get("geometry"), dict) and all(isinstance(i["geometry"].get(k), (int, float)) for k in "xywh")]
        inputs = {"revision_id": ctx.revision_id, "payload_sha256": ctx.payload_sha256, "boxes_checked": len(boxes), "calls": []}
        if not boxes:
            return ReviewResult(**base, verdict="approve", summary="No bounding boxes in this annotation, so SAM was not called (nothing billed).",
                                inputs=inputs, duration_ms=0)
        if ctx.video_provider is None:
            raise ReviewerUnavailable("no access to the episode's video")
        concepts = ((ctx.project_settings or {}).get("sam") or {}).get("concepts") or {}
        groups: dict[tuple[str, str], list[dict]] = {}
        for b in boxes:
            groups.setdefault((b["stream"], b["label"]), []).append(b)
        proxies: dict[str, tuple[dict, float]] = {}
        findings: list[Finding] = []
        confs, checked, unverifiable = [], 0, 0
        try:
            for (camera, label), group in sorted(groups.items()):
                if camera not in proxies:
                    src, offset = ctx.video_provider(camera)
                    proxies[camera] = (sam.make_proxy(src, os.path.join(os.path.dirname(src), f"sam-proxy-{camera}.mp4")), offset)
                proxy, offset = proxies[camera]
                prompt = concepts.get(label) or label.replace("_", " ")
                res = sam.segment_video(proxy, prompt, "review", ctx.episode_id)
                inputs["calls"].append({"camera": camera, "label": label, "prompt": prompt, "billed_frames": res["billed_frames"],
                                        "usd": res["usd"], "proxy_fps": round(proxy["fps"], 4), "response_id": res["response_id"]})
                frames = res["frames"]
                if not any(frames.values()):
                    unverifiable += len(group)
                    findings.append(Finding(kind="uncertain", severity="info", category="sam.concept_not_found", target_type="episode", stream=camera,
                                            rationale=f"SAM found no \"{prompt}\" anywhere in camera {camera}; its {len(group)} \"{label}\" box(es) could not be checked.",
                                            evidence={"prompt": prompt}))
                    continue
                for b in group:
                    fi = round((float(b.get("t") or 0) - offset) * proxy["fps"])
                    dets = next((frames[k] for k in (fi, fi - 1, fi + 1) if frames.get(k)), [])
                    checked += 1
                    if not dets:
                        findings.append(Finding(kind="flag", severity="minor", category="sam.not_visible", target_type="item", target_ref=b.get("id"),
                                                start_s=b.get("t"), end_s=b.get("t"), stream=camera,
                                                rationale=f"SAM sees \"{prompt}\" elsewhere in this clip but not at this moment.", evidence={"prompt": prompt, "frame": fi}))
                        continue
                    best = max(dets, key=lambda d: sam.iou(b["geometry"], d))
                    score, c = sam.iou(b["geometry"], best), best.get("confidence") or 0.0
                    confs.append(c)
                    if score >= 0.5:
                        continue
                    fix = {"geometry": {"kind": "bbox", **{k: best[k] for k in "xywh"}}}
                    ev = {"prompt": prompt, "frame": fi, "iou": round(score, 3), "sam_box": fix["geometry"], "sam_confidence": c}
                    if score < 0.1 and c >= 0.8:
                        kind, sev, why = "reject", "critical", f"The \"{label}\" box does not cover what SAM identifies as \"{prompt}\" (overlap {score:.0%})."
                    elif score < 0.2:
                        kind, sev, why = "flag", "major", f"The \"{label}\" box barely overlaps SAM's \"{prompt}\" (overlap {score:.0%})."
                    else:
                        kind, sev, why = "correction", "minor", f"The \"{label}\" box is loose compared with SAM's \"{prompt}\" (overlap {score:.0%})."
                    findings.append(Finding(kind=kind, severity=sev, category="sam.box_mismatch", target_type="item", target_ref=b.get("id"),
                                            start_s=b.get("t"), end_s=b.get("t"), stream=camera, rationale=why, confidence=min(max(c, 0), 1),
                                            correction=fix, evidence=ev))
        except sam.SamUnavailable as e:
            raise ReviewerUnavailable(str(e))
        finally:
            for proxy, _ in proxies.values():
                try:
                    os.remove(proxy["path"])
                except OSError:
                    pass
        bad = [f for f in findings if f.category == "sam.box_mismatch"]
        verdict = "reject" if any(f.severity == "critical" for f in findings) else ("uncertain" if checked == 0 else "approve")
        usd = round(sum(c["usd"] for c in inputs["calls"]), 4)
        inputs["usd"] = usd
        return ReviewResult(**base, verdict=verdict, confidence=round(sum(confs) / len(confs), 3) if confs else None,
                            summary=f"Checked {checked} of {len(boxes)} boxes against SAM: {len(bad)} do not match, {unverifiable} could not be checked. "
                                    f"{sum(c['billed_frames'] for c in inputs['calls'])} frames billed (${usd:.3f}).",
                            findings=findings, inputs=inputs, raw_output={"groups": len(groups)}, duration_ms=int((time.monotonic() - t0) * 1000))
