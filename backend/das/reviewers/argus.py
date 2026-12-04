"""Argus adapter (optional robotics pre-annotation / data-QA service).

IMPORTANT - status: the real Argus API was not available while this was built, so the HTTP contract
below is an ASSUMED, documented contract (see docs/integrations.md) behind a narrow interface. Point
ARGUS_BASE_URL at a service that implements it, or adapt `ArgusHTTPClient` to the vendor's real API.
`ArgusMockClient` implements the same interface offline and is what the tests use.

Argus output is never canonical: proposals become a `preannotation` draft revision with provenance, and
QA results become machine ReviewSubmissions. Humans must still review before acceptance.
"""
import time
from typing import Protocol

import httpx

from ..config import get_settings
from .base import Finding, ReviewContext, ReviewerUnavailable, ReviewResult


class ArgusClient(Protocol):
    def qa(self, request: dict) -> dict: ...
    def preannotate(self, request: dict) -> dict: ...


class ArgusHTTPClient:
    def __init__(self, base_url: str, api_key: str):
        self.base_url, self.api_key = base_url.rstrip("/"), api_key

    def _post(self, path: str, body: dict) -> dict:
        r = httpx.post(self.base_url + path, json=body, timeout=60,
                       headers={"Authorization": f"Bearer {self.api_key}"} if self.api_key else {})
        if r.status_code >= 500:
            raise RuntimeError(f"argus error {r.status_code}")
        if r.status_code >= 400:
            raise ReviewerUnavailable(f"argus rejected the request ({r.status_code})")
        return r.json()

    def qa(self, request):
        return self._post("/v1/qa", request)

    def preannotate(self, request):
        return self._post("/v1/preannotate", request)


class ArgusMockClient:
    """Deterministic stand-in: flags segments longer than 80% of the episode; proposes one 'idle' segment."""

    def qa(self, request):
        d = request.get("duration_s") or 0
        issues = []
        for it in request["annotation"].get("items", []):
            if it.get("type") == "segment" and d and (it.get("end", 0) - it.get("start", 0)) > 0.8 * d:
                issues.append({"item_id": it["id"], "severity": "minor", "category": "segmentation_granularity",
                               "message": "Single segment spans most of the episode; segmentation may be too coarse.",
                               "start_s": it["start"], "end_s": it["end"], "score": 0.55})
        return {"model": "argus-mock", "version": "0", "ok": not issues, "score": 0.9 if not issues else 0.6, "issues": issues}

    def preannotate(self, request):
        d = request.get("duration_s") or 1.0
        return {"model": "argus-mock", "version": "0",
                "items": [{"id": "argus-1", "track": "actions", "type": "segment", "label": "idle", "start": 0.0,
                           "end": round(d, 3), "confidence": 0.3}]}


def client_from_settings() -> ArgusClient | None:
    s = get_settings()
    if s.argus_base_url == "mock":
        return ArgusMockClient()
    if s.argus_base_url:
        return ArgusHTTPClient(s.argus_base_url, s.argus_api_key)
    return None


class ArgusReviewer:
    name = "argus"

    def __init__(self, client: ArgusClient | None = None):
        self._client = client

    @property
    def client(self):
        return self._client or client_from_settings()

    def available(self):
        return (True, "") if self.client else (False, "ARGUS_BASE_URL not configured")

    def review(self, ctx: ReviewContext) -> ReviewResult:
        c = self.client
        if c is None:
            raise ReviewerUnavailable("argus not configured")
        t0 = time.monotonic()
        req = {"episode_id": ctx.episode_id, "task_instruction": ctx.task_instruction, "duration_s": ctx.duration_s,
               "streams": ctx.streams, "annotation": ctx.payload}
        out = c.qa(req)
        findings = [Finding(kind="reject" if i.get("severity") in ("critical", "major") else "flag",
                            severity=i.get("severity", "minor"), category=i.get("category", "argus"),
                            target_type="item" if i.get("item_id") else "episode", target_ref=i.get("item_id"),
                            start_s=i.get("start_s"), end_s=i.get("end_s"), rationale=i.get("message", ""),
                            confidence=i.get("score")) for i in out.get("issues", [])]
        verdict = "approve" if out.get("ok") else ("reject" if any(f.kind == "reject" for f in findings) else "uncertain")
        return ReviewResult(reviewer_type="argus", provider="argus", model=out.get("model"), model_version=str(out.get("version")),
                            rubric_version="argus-qa/assumed-v1", verdict=verdict, confidence=out.get("score"),
                            summary=f"Argus QA: {len(findings)} issue(s)", findings=findings,
                            inputs={"revision_id": ctx.revision_id, "payload_sha256": ctx.payload_sha256},
                            raw_output=out, duration_ms=int((time.monotonic() - t0) * 1000))
