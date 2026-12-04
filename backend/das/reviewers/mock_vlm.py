"""Mock VLM reviewer: deterministic, offline, free. It exercises the exact same contract and
provenance path as a real provider so the workflow can be developed and tested without credentials.

Behaviour (purely rule based - it does NOT look at pixels):
- any item whose text/label contains "[mock:critical]" / "[mock:major]" / "[mock:uncertain]" produces
  that finding (lets testers force outcomes);
- segments shorter than 0.2 s are flagged as implausibly short;
- an 'outcome' of success with an 'errors' track item labelled wrong_object is flagged as inconsistent.
"""
import time

from .base import Finding, ReviewContext, ReviewResult

RUBRIC_VERSION = "mock-rubric/1"


class MockVLMReviewer:
    name = "mock_vlm"

    def available(self):
        return True, ""

    def review(self, ctx: ReviewContext) -> ReviewResult:
        t0 = time.monotonic()
        findings: list[Finding] = []
        labels = ctx.payload.get("episode_labels") or {}
        for it in ctx.payload.get("items", []):
            blob = f"{it.get('text') or ''} {it.get('label') or ''}"
            s, e = it.get("start", it.get("t")), it.get("end", it.get("t"))
            for marker, kind, sev in (("[mock:critical]", "reject", "critical"), ("[mock:major]", "reject", "major"),
                                      ("[mock:uncertain]", "uncertain", "minor")):
                if marker in blob:
                    findings.append(Finding(kind=kind, severity=sev, category="mock_marker", target_type="item",
                                            target_ref=it.get("id"), start_s=s, end_s=e, stream=it.get("stream"),
                                            rationale=f"Mock reviewer: marker {marker} present on this item.",
                                            confidence=0.9, evidence={"marker": marker}))
            if it.get("type") == "segment" and isinstance(s, (int, float)) and isinstance(e, (int, float)) and 0 < e - s < 0.2:
                findings.append(Finding(kind="flag", severity="minor", category="temporal_plausibility", target_type="item",
                                        target_ref=it.get("id"), start_s=s, end_s=e,
                                        rationale=f"Segment lasts {e - s:.2f}s, which is implausibly short for '{it.get('label')}'.",
                                        confidence=0.6))
        if labels.get("outcome") == "success" and any(
                i.get("track") == "errors" and i.get("label") == "wrong_object" for i in ctx.payload.get("items", [])):
            findings.append(Finding(kind="reject", severity="major", category="label_consistency", target_type="field",
                                    target_ref="outcome",
                                    rationale="Outcome is 'success' but a 'wrong_object' error is annotated.", confidence=0.7))
        rejects = [f for f in findings if f.kind == "reject"]
        uncertain = [f for f in findings if f.kind == "uncertain"]
        verdict = "reject" if rejects else ("uncertain" if uncertain else "approve")
        return ReviewResult(
            reviewer_type="vlm", provider="mock", model="mock-vlm", model_version="1", rubric_version=RUBRIC_VERSION,
            verdict=verdict, confidence=0.9 if rejects else 0.75,
            summary=f"Mock VLM review: {len(findings)} finding(s). No pixels were inspected.", findings=findings,
            inputs={"revision_id": ctx.revision_id, "payload_sha256": ctx.payload_sha256, "frames": [],
                    "task_instruction": ctx.task_instruction},
            raw_output={"mock": True, "finding_count": len(findings)}, duration_ms=int((time.monotonic() - t0) * 1000))
