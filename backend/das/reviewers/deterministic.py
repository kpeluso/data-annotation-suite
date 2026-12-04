"""Deterministic validators exposed as a machine reviewer (schema, timestamps, coordinates,
trajectory, synchronization and task-specific rules). No model involved."""
import time

from .. import anno
from .base import Finding, ReviewContext, ReviewResult

RUBRIC_VERSION = "deterministic-rules/1"
SEV = {"error": "major", "warning": "minor"}
CRITICAL_CODES = {"schema.malformed", "timestamp.order", "trajectory.non_finite"}


class DeterministicReviewer:
    name = "deterministic"

    def available(self):
        return True, ""

    def review(self, ctx: ReviewContext) -> ReviewResult:
        t0 = time.monotonic()
        issues = anno.validate_payload(ctx.schema, ctx.payload, ctx.duration_s, [s["camera"] for s in ctx.streams])
        issues += anno.validate_telemetry(ctx.sensor_streams, ctx.duration_s)
        issues += anno.validate_sync(ctx.streams)
        findings = []
        for i in issues:
            sev = "critical" if i["code"] in CRITICAL_CODES else SEV[i["severity"]]
            findings.append(Finding(
                kind="reject" if i["severity"] == "error" else "flag", severity=sev, category=i["category"],
                target_type=i["target_type"], target_ref=i["target_ref"], start_s=i["start"], end_s=i["end"],
                rationale=i["message"], confidence=1.0, evidence={"rule": i["code"]}))
        errors = [i for i in issues if i["severity"] == "error"]
        return ReviewResult(
            reviewer_type="deterministic", provider="das", model="deterministic-validators", model_version=RUBRIC_VERSION,
            rubric_version=RUBRIC_VERSION, verdict="reject" if errors else "approve", confidence=1.0,
            summary=f"{len(errors)} error(s), {len(issues) - len(errors)} warning(s) from deterministic checks",
            findings=findings,
            inputs={"revision_id": ctx.revision_id, "payload_sha256": ctx.payload_sha256,
                    "checks": ["schema", "timestamp", "coordinate", "trajectory", "synchronization", "task"]},
            raw_output={"issues": issues}, duration_ms=int((time.monotonic() - t0) * 1000))
