"""One function, `complete()`, that asks a vision model for a JSON object and reports what it cost.

Providers
  openrouter / openai_compatible : HTTP chat-completions (httpx). JSON-schema structured output is requested; if the
                                   endpoint rejects it the call is repeated once without it (the schema is also in the
                                   prompt, and every answer is validated by the caller anyway).
  anthropic                      : the official `anthropic` SDK, streaming, `output_config.format` JSON schema.
  mock                           : no network; deterministic output for trying the pipeline and for tests.

Failures are raised as LLMError with a stable `code`, a plain-language `message` (shown in the activity log) and
`retryable` (provider down / rate limited: worth trying again; bad key / unknown model / refusal: not).
"""
import base64
import json
import re
import time
from dataclasses import dataclass, field

import httpx


class LLMError(Exception):
    def __init__(self, code: str, message: str, retryable: bool = False, status: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.code, self.message, self.retryable, self.status, self.retry_after = code, message, retryable, status, retry_after
        self.partial: dict | None = None   # usage of a call that was billed but whose answer was unusable


@dataclass
class LLMResult:
    data: dict
    text: str
    model_version: str | None
    input_tokens: int
    output_tokens: int
    cost_usd: float | None       # as billed by the provider, when it says so (OpenRouter); otherwise None
    duration_ms: int
    structured: bool             # False when the provider would not take a JSON schema and plain JSON was parsed instead
    notes: list[str] = field(default_factory=list)


TIMEOUT = httpx.Timeout(240.0, connect=15.0)


def parse_json(text: str) -> dict:
    """Parse a model answer that should be one JSON object (tolerates code fences and surrounding prose)."""
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    try:
        v = json.loads(t)
    except json.JSONDecodeError:
        a, b = t.find("{"), t.rfind("}")
        if a < 0 or b <= a:
            raise LLMError("invalid_json", "the model did not return JSON: " + (t[:200] or "(empty answer)"))
        try:
            v = json.loads(t[a:b + 1])
        except json.JSONDecodeError as e:
            raise LLMError("invalid_json", f"the model returned malformed JSON ({e.msg} at character {e.pos})") from e
    if not isinstance(v, dict):
        raise LLMError("invalid_json", "the model returned JSON that is not an object")
    return v


def _scrub(text: str, secret: str) -> str:
    return text.replace(secret, "[key]") if secret and len(secret) >= 8 else text


def _status_error(status: int, detail: str, retry_after: float | None = None) -> LLMError:
    detail = (detail or "").strip()[:400]
    if status in (401, 403):
        return LLMError("provider_auth_failed", f"the provider rejected the API key (HTTP {status}). {detail}".strip(), status=status)
    if status == 402:
        return LLMError("provider_out_of_credit", f"the account behind this API key has no credit left (HTTP 402). {detail}".strip(), status=status)
    if status == 404:
        return LLMError("model_not_found", f"the provider does not know this model or endpoint (HTTP 404). {detail}".strip(), status=status)
    if status == 429:
        return LLMError("rate_limited", f"the provider is rate limiting this key (HTTP 429). {detail}".strip(), True, status, retry_after)
    if status == 408 or status >= 500:
        return LLMError("provider_unavailable", f"the provider had a temporary problem (HTTP {status}). {detail}".strip(), True, status)
    return LLMError("provider_rejected", f"the provider rejected the request (HTTP {status}). {detail}".strip(), status=status)


# ----------------------------------------------------------------------------- OpenAI-style chat completions
def _chat(*, base_url, api_key, model, system, user_text, frames, schema, max_tokens, openrouter: bool) -> LLMResult:
    content: list[dict] = []
    for caption, jpeg in frames:
        content.append({"type": "text", "text": caption})
        content.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()}})
    content.append({"type": "text", "text": user_text})
    body = {"model": model, "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "result", "schema": schema, "strict": True}}}
    if openrouter:
        body["usage"] = {"include": True}   # ask OpenRouter to report the exact cost of the call
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    notes, structured, t0 = [], True, time.monotonic()
    for _ in range(3):
        try:
            r = httpx.post(base_url.rstrip("/") + "/chat/completions", json=body, headers=headers, timeout=TIMEOUT)
        except httpx.TimeoutException as e:
            raise LLMError("provider_unavailable", "the provider did not answer in time", True) from e
        except httpx.HTTPError as e:
            raise LLMError("provider_unavailable", f"the provider could not be reached ({type(e).__name__})", True) from e
        try:
            data = r.json()
        except ValueError:
            data = {}
        err = data.get("error") if isinstance(data, dict) else None
        if r.status_code < 400 and not err:
            break
        msg = _scrub((err.get("message") if isinstance(err, dict) else str(err or "")) or r.text[:400], api_key)
        status = r.status_code if r.status_code >= 400 else int((err or {}).get("code") or 502) if str((err or {}).get("code", "")).isdigit() else 502
        low = msg.lower()
        if status in (400, 404, 422) and "response_format" in body and any(w in low for w in ("response_format", "json_schema", "structured", "schema")):
            body.pop("response_format")
            structured = False
            notes.append("the endpoint does not accept a JSON schema for this model; asked for plain JSON instead")
            continue
        if status == 400 and "max_tokens" in body and "max_completion_tokens" in low:
            body["max_completion_tokens"] = body.pop("max_tokens")
            continue
        ra = r.headers.get("retry-after")
        raise _status_error(status, msg, float(ra) if ra and ra.replace(".", "", 1).isdigit() else None)
    else:
        raise LLMError("provider_rejected", "the provider kept rejecting the request format")
    choice = (data.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    text = message.get("content")
    if isinstance(text, list):
        text = "".join(p.get("text", "") for p in text if isinstance(p, dict))
    usage = data.get("usage") or {}
    res = dict(model_version=data.get("model") or model, input_tokens=int(usage.get("prompt_tokens") or 0),
               output_tokens=int(usage.get("completion_tokens") or 0),
               cost_usd=float(usage["cost"]) if openrouter and isinstance(usage.get("cost"), (int, float)) else None,
               duration_ms=int((time.monotonic() - t0) * 1000), structured=structured, notes=notes)
    finish = choice.get("finish_reason")
    if message.get("refusal") or finish == "content_filter":
        e = LLMError("model_refused", "the model declined to process this content" + (f": {str(message.get('refusal'))[:200]}" if message.get("refusal") else ""))
        e.partial = res
        raise e
    if finish == "length":
        e = LLMError("output_truncated", f"the answer was cut off at the output limit ({max_tokens} tokens); raise 'Max output tokens per call'")
        e.partial = res
        raise e
    try:
        parsed = parse_json(text or "")
    except LLMError as e:
        e.partial = res
        raise
    return LLMResult(data=parsed, text=text or "", **res)


# ----------------------------------------------------------------------------- Anthropic
def _anthropic(*, api_key, model, system, user_text, frames, schema, max_tokens) -> LLMResult:
    import anthropic
    client = anthropic.Anthropic(api_key=api_key, timeout=240.0, max_retries=1)
    content: list[dict] = []
    for caption, jpeg in frames:
        content.append({"type": "text", "text": caption})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": base64.standard_b64encode(jpeg).decode()}})
    content.append({"type": "text", "text": user_text})
    kwargs = dict(model=model, max_tokens=max_tokens, system=system, messages=[{"role": "user", "content": content}],
                  output_config={"format": {"type": "json_schema", "schema": schema}})
    notes, structured, t0 = [], True, time.monotonic()
    msg = None
    for _ in range(2):
        try:
            with client.messages.stream(**kwargs) as stream:
                msg = stream.get_final_message()
            break
        except anthropic.BadRequestError as e:
            if "output_config" in kwargs:   # a schema feature this model does not take: fall back to plain JSON
                kwargs.pop("output_config")
                structured = False
                notes.append("the model did not accept the JSON schema; asked for plain JSON instead")
                continue
            raise _status_error(400, _scrub(str(e.message), api_key)) from e
        except anthropic.RateLimitError as e:
            raise _status_error(429, _scrub(str(e.message), api_key)) from e
        except anthropic.APIStatusError as e:
            raise _status_error(e.status_code, _scrub(str(e.message), api_key)) from e
        except anthropic.APITimeoutError as e:
            raise LLMError("provider_unavailable", "the provider did not answer in time", True) from e
        except anthropic.APIConnectionError as e:
            raise LLMError("provider_unavailable", "the provider could not be reached", True) from e
    u = msg.usage
    inp = int(u.input_tokens or 0) + int(getattr(u, "cache_creation_input_tokens", 0) or 0) + int(getattr(u, "cache_read_input_tokens", 0) or 0)
    res = dict(model_version=msg.model, input_tokens=inp, output_tokens=int(u.output_tokens or 0), cost_usd=None,
               duration_ms=int((time.monotonic() - t0) * 1000), structured=structured, notes=notes)
    text = "".join(b.text for b in msg.content if b.type == "text")
    err = None
    if msg.stop_reason == "refusal":
        err = LLMError("model_refused", "the model declined to process this content")
    elif msg.stop_reason == "max_tokens":
        err = LLMError("output_truncated", f"the answer was cut off at the output limit ({max_tokens} tokens); raise 'Max output tokens per call'")
    else:
        try:
            return LLMResult(data=parse_json(text), text=text, **res)
        except LLMError as e:
            err = e
    err.partial = res
    raise err


# ----------------------------------------------------------------------------- mock
def _mock_annotation(schema: dict, duration: float, tracks: list[str] | None, variant: str) -> dict:
    labels = {}
    for f in schema.get("episode_fields", []):
        t = f.get("type")
        if t == "enum":
            opts = f.get("options") or [None]
            labels[f["key"]] = opts[1 % len(opts)] if variant == "disagree" else opts[0]
        elif t == "bool":
            labels[f["key"]] = True
        elif t == "number":
            labels[f["key"]] = 0
        else:
            labels[f["key"]] = "Placeholder written by the mock agent." if f.get("required") else None
    d = max(float(duration or 3.0), 0.3)
    items = []
    for tr in schema.get("tracks", []):
        if tracks is not None and tr["key"] not in tracks:
            continue
        names = tr.get("labels") or []
        base = {"track": tr["key"], "label": None, "start": None, "end": None, "t": None, "text": None, "stream": None, "box": None, "confidence": 0.9}
        first_segment_track = tr["type"] == "segment" and tr["key"] == next((x["key"] for x in schema.get("tracks", []) if x["type"] == "segment"), None)
        if tr["type"] == "segment" and (tr.get("required") or first_segment_track or tracks is not None):
            for i in range(3):
                seg = {**base, "label": names[i % len(names)] if names else f"step {i + 1}", "start": round(d * i / 3, 3), "end": round(d * (i + 1) / 3, 3)}
                if variant == "invalid-output":
                    seg["start"], seg["end"] = round(d * i / 4, 3), round(d * (i + 2) / 2 + 5, 3)  # overlapping and past the end
                items.append(seg)
        elif tr["type"] == "caption" and tr.get("required"):
            items.append({**base, "start": 0.0, "end": round(d, 3), "text": "Placeholder caption written by the mock agent."})
        elif tr["type"] in ("event", "frame_label") and tr.get("required"):
            items.append({**base, "label": names[0] if names else "event", "t": round(d / 2, 3)})
        elif tr["type"] == "bbox" and tr.get("required"):
            items.append({**base, "label": names[0] if names else "object", "t": round(d / 2, 3), "box": {"x": 0.4, "y": 0.4, "w": 0.2, "h": 0.2}})
    return {"episode_labels": labels, "items": items, "confidence": 0.1 if variant == "low-confidence" else 0.9,
            "notes": "Produced by the built-in mock agent: schema-valid placeholders, not a judgement about the video."}


def _mock(*, model, user_text, frames, meta) -> LLMResult:
    variant = model.split("/", 1)[-1]
    if variant == "unavailable":
        raise LLMError("provider_unavailable", "the provider had a temporary problem (HTTP 503). (simulated by the mock provider)", True, 503)
    task = (meta or {}).get("task")
    m = meta or {}
    if task in ("annotate", "blind"):
        out = _mock_annotation(m.get("task_schema") or {}, m.get("duration_s") or 0, m.get("tracks"), variant if (task == "blind" or variant != "disagree") else "agree")
    elif task == "final":
        if variant == "reject" and not m.get("rework_count"):
            out = {"verdict": "reject", "confidence": 0.9, "summary": "Mock reviewer: rejecting the first submission to exercise the rework loop.",
                   "findings": [{"kind": "reject", "severity": "major", "category": "mock", "target_type": "episode", "target_ref": None, "start_s": None,
                                 "end_s": None, "stream": None, "rationale": "Simulated defect: please resubmit.", "confidence": 0.9, "corrected_value": None}]}
        else:
            out = {"verdict": "approve", "confidence": 0.1 if variant == "low-confidence" else 0.9,
                   "summary": "Mock reviewer: no problems reported (placeholder review, not a judgement about the video).", "findings": []}
    elif task == "adjudicate":
        out = {"decision": "accept_annotator", "confidence": 0.1 if variant == "low-confidence" else 0.9,
               "rationale": "Mock adjudicator: the annotation is accepted as submitted (placeholder decision).", "corrected_annotation": None}
    else:
        out = {"ok": True}
    return LLMResult(data=out, text=json.dumps(out), model_version=model, input_tokens=len(user_text) // 4 + 600 * len(frames),
                     output_tokens=len(json.dumps(out)) // 4, cost_usd=None, duration_ms=5, structured=True)


# ----------------------------------------------------------------------------- entry point
def complete(*, provider: str, model: str, api_key: str, base_url: str | None, system: str, user_text: str,
             frames: list[tuple[str, bytes]], schema: dict, max_tokens: int, meta: dict | None = None) -> LLMResult:
    if provider == "mock":
        return _mock(model=model, user_text=user_text, frames=frames, meta=meta)
    system = (system + "\n\nAnswer with exactly one JSON object and nothing else. It must conform to this JSON Schema:\n"
              + json.dumps(schema, separators=(",", ":")))
    if provider == "openrouter":
        return _chat(base_url="https://openrouter.ai/api/v1", api_key=api_key, model=model, system=system, user_text=user_text,
                     frames=frames, schema=schema, max_tokens=max_tokens, openrouter=True)
    if provider == "openai_compatible":
        return _chat(base_url=base_url or "", api_key=api_key, model=model, system=system, user_text=user_text,
                     frames=frames, schema=schema, max_tokens=max_tokens, openrouter=False)
    if provider == "anthropic":
        return _anthropic(api_key=api_key, model=model, system=system, user_text=user_text, frames=frames, schema=schema, max_tokens=max_tokens)
    raise LLMError("unknown_provider", f"unknown provider '{provider}'")
