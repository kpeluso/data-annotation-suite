"""Provider-neutral VLM review adapter.

A provider implements `complete(system, user_text, jpeg_frames, json_schema) -> (dict, model_version)`.
Shipped providers:
  - anthropic          : official `anthropic` SDK (install the `vlm` extra). Default model claude-opus-5-5.
  - openai_compatible  : any endpoint speaking the OpenAI chat-completions dialect (VLM_BASE_URL).
Neither has been exercised against a live endpoint in this repository's test-suite (no credentials, and
paid inference is disallowed by the project budget); the request/response mapping is covered by a unit
test with a stub provider. Without VLM_PROVIDER + VLM_API_KEY the reviewer reports itself unavailable
and the pipeline continues with the remaining reviewers.
"""
import base64
import json
import time
from typing import Protocol

from ..config import get_settings
from .base import Finding, ReviewContext, ReviewerUnavailable, ReviewResult

RUBRIC_VERSION = "vlm-rubric/1"

SYSTEM_PROMPT = """You are a quality reviewer for robot-demonstration annotations. You are shown sampled \
video frames (each preceded by its camera name and timestamp), the task instruction, the annotation schema \
and a human annotator's annotation. Judge whether the annotation is correct and complete given what the \
frames show. Report only problems you can ground in a frame or in an inconsistency of the annotation \
itself; give the time range and the id of the affected item. If the frames do not let you decide, return \
verdict "uncertain" rather than guessing. Severity: critical = the episode label or a key segment is wrong \
in a way that would corrupt training data; major = a clearly wrong boundary, label or missing segment; \
minor = imprecision that does not change meaning."""

RESULT_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["approve", "reject", "uncertain"]},
        "confidence": {"type": "number"},
        "summary": {"type": "string"},
        "findings": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["reject", "flag", "correction", "uncertain"]},
                "severity": {"type": "string", "enum": ["critical", "major", "minor", "info"]},
                "category": {"type": "string"},
                "target_type": {"type": "string", "enum": ["episode", "field", "item"]},
                "target_ref": {"type": ["string", "null"]},
                "start_s": {"type": ["number", "null"]},
                "end_s": {"type": ["number", "null"]},
                "stream": {"type": ["string", "null"]},
                "rationale": {"type": "string"},
                "confidence": {"type": "number"},
            },
            "required": ["kind", "severity", "category", "target_type", "target_ref", "start_s", "end_s",
                         "stream", "rationale", "confidence"],
            "additionalProperties": False}},
    },
    "required": ["verdict", "confidence", "summary", "findings"],
    "additionalProperties": False,
}


class VLMProvider(Protocol):
    name: str
    model: str

    def complete(self, system: str, user_text: str, frames: list[tuple[str, bytes]], schema: dict) -> tuple[dict, str]:
        """frames: [(caption, jpeg bytes)]. Returns (parsed JSON, model version reported by the provider)."""


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, api_key: str, model: str):
        self.api_key, self.model = api_key, model or "claude-opus-5-5"

    def complete(self, system, user_text, frames, schema):
        try:
            import anthropic
        except ImportError as e:  # pragma: no cover
            raise ReviewerUnavailable("install the 'vlm' extra (pip install 'das[vlm]') to use the Anthropic provider") from e
        client = anthropic.Anthropic(api_key=self.api_key, timeout=120.0, max_retries=2)
        content: list[dict] = []
        for caption, jpeg in frames:
            content.append({"type": "text", "text": caption})
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                        "data": base64.standard_b64encode(jpeg).decode()}})
        content.append({"type": "text", "text": user_text})
        try:
            # server-side refusal fallback is enabled by default for current models
            resp = client.beta.messages.create(
                model=self.model, max_tokens=16000, system=system,
                betas=["server-side-fallback-2026-07-01"], fallbacks="default",
                output_config={"effort": "medium", "format": {"type": "json_schema", "schema": schema}},
                messages=[{"role": "user", "content": content}])
        except anthropic.RateLimitError as e:
            raise RuntimeError("VLM provider rate limited") from e
        except anthropic.APIStatusError as e:
            if e.status_code >= 500:
                raise RuntimeError(f"VLM provider error {e.status_code}") from e
            raise ReviewerUnavailable(f"VLM request rejected ({e.status_code})") from e
        except anthropic.APIConnectionError as e:
            raise RuntimeError("VLM provider unreachable") from e
        if resp.stop_reason == "refusal":
            return ({"verdict": "uncertain", "confidence": 0.0, "summary": "The model declined to review this content.",
                     "findings": []}, resp.model)
        if resp.stop_reason == "max_tokens":
            raise RuntimeError("VLM response truncated")
        text = next(b.text for b in resp.content if b.type == "text")
        return json.loads(text), resp.model


class OpenAICompatibleProvider:
    name = "openai_compatible"

    def __init__(self, api_key: str, model: str, base_url: str):
        self.api_key, self.model, self.base_url = api_key, model, base_url.rstrip("/")

    def complete(self, system, user_text, frames, schema):
        import httpx
        content: list[dict] = []
        for caption, jpeg in frames:
            content.append({"type": "text", "text": caption})
            content.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()}})
        content.append({"type": "text", "text": user_text})
        r = httpx.post(f"{self.base_url}/chat/completions", timeout=120,
                       headers={"Authorization": f"Bearer {self.api_key}"},
                       json={"model": self.model,
                             "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
                             "response_format": {"type": "json_schema", "json_schema": {"name": "review", "schema": schema, "strict": True}}})
        if r.status_code >= 500 or r.status_code == 429:
            raise RuntimeError(f"VLM provider error {r.status_code}")
        if r.status_code >= 400:
            raise ReviewerUnavailable(f"VLM request rejected ({r.status_code})")
        body = r.json()
        return json.loads(body["choices"][0]["message"]["content"]), body.get("model", self.model)


def provider_from_settings() -> VLMProvider | None:
    s = get_settings()
    if not s.vlm_provider or not s.vlm_api_key:
        return None
    if s.vlm_provider == "anthropic":
        return AnthropicProvider(s.vlm_api_key, s.vlm_model)
    if s.vlm_provider == "openai_compatible" and s.vlm_base_url and s.vlm_model:
        return OpenAICompatibleProvider(s.vlm_api_key, s.vlm_model, s.vlm_base_url)
    return None


def sample_times(ctx: ReviewContext, max_frames: int) -> list[float]:
    """Frame times: segment boundaries/midpoints first, then uniform fill."""
    d = ctx.duration_s or 0
    if d <= 0:
        return []
    ts: list[float] = []
    for it in ctx.payload.get("items", []):
        if isinstance(it.get("start"), (int, float)) and isinstance(it.get("end"), (int, float)):
            ts.append((it["start"] + it["end"]) / 2)
        elif isinstance(it.get("t"), (int, float)):
            ts.append(it["t"])
    ts = sorted({round(min(max(t, 0), max(d - 0.05, 0)), 2) for t in ts})
    if len(ts) > max_frames:
        step = len(ts) / max_frames
        ts = [ts[int(i * step)] for i in range(max_frames)]
    i = 0
    while len(ts) < min(max_frames, 4):
        ts.append(round(d * (i + 0.5) / 4, 2))
        i += 1
    return sorted(set(ts))


class VLMReviewer:
    name = "vlm"

    def __init__(self, provider: VLMProvider | None = None):
        self._provider = provider

    @property
    def provider(self):
        return self._provider or provider_from_settings()

    def available(self):
        if self.provider is None:
            return False, "VLM_PROVIDER / VLM_API_KEY not configured"
        return True, ""

    def review(self, ctx: ReviewContext) -> ReviewResult:
        p = self.provider
        if p is None:
            raise ReviewerUnavailable("VLM provider not configured")
        t0 = time.monotonic()
        frames, frame_refs = [], []
        if ctx.frame_provider and ctx.streams:
            cam = ctx.streams[0]["camera"]
            for t in sample_times(ctx, get_settings().vlm_max_frames):
                try:
                    jpeg = ctx.frame_provider(cam, t)
                except Exception:
                    continue
                if jpeg:
                    frames.append((f"camera={cam} t={t:.2f}s", jpeg))
                    frame_refs.append({"stream": cam, "t": t})
        user_text = json.dumps({"task_instruction": ctx.task_instruction, "duration_s": ctx.duration_s,
                                "schema": ctx.schema, "annotation": ctx.payload}, sort_keys=True)
        data, model_version = p.complete(SYSTEM_PROMPT, user_text, frames, RESULT_SCHEMA)
        findings = [Finding(**{**f, "confidence": min(max(float(f.get("confidence", 0.5)), 0), 1)}) for f in data.get("findings", [])]
        return ReviewResult(
            reviewer_type="vlm", provider=p.name, model=p.model, model_version=model_version, rubric_version=RUBRIC_VERSION,
            verdict=data["verdict"], confidence=min(max(float(data.get("confidence", 0.5)), 0), 1), summary=data.get("summary", ""),
            findings=findings,
            inputs={"revision_id": ctx.revision_id, "payload_sha256": ctx.payload_sha256, "frames": frame_refs,
                    "task_instruction": ctx.task_instruction, "prompt_sha256": __import__("hashlib").sha256(SYSTEM_PROMPT.encode()).hexdigest()},
            raw_output=data, duration_ms=int((time.monotonic() - t0) * 1000))
