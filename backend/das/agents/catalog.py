"""Providers, models, prices and per-role defaults for AI agents.

Prices are USD per million tokens (input, output). The curated lists were checked on 2026-12-05 against
https://openrouter.ai/api/v1/models and Anthropic's model overview. For OpenRouter the full live list (models that
accept images) is fetched from the same public endpoint and cached, so new models and price changes show up
without a code change; the curated list is the fallback when that request fails.

The role defaults are a judgement about price tier and model family, NOT a benchmark on robot video:
  annotator   - mid-priced, strong multimodal model; sees the most frames, runs on every episode
  reviewer    - a model from a DIFFERENT family than the annotator, so the two do not share blind spots
  adjudicator - the strongest model; it only runs on the minority of episodes that are disputed
"""
import logging
import threading
import time

import httpx

from ..config import get_settings

log = logging.getLogger("das.agents")

PROVIDERS = {
    "openrouter": {"label": "OpenRouter", "hint": "One key for models from Anthropic, Google, OpenAI and others. Reports the exact cost of every call.",
                   "needs_base_url": False, "own_key_required": False},
    "anthropic": {"label": "Anthropic (Claude API)", "hint": "Direct Claude API access with an Anthropic key.",
                  "needs_base_url": False, "own_key_required": False},
    "openai_compatible": {"label": "OpenAI-compatible endpoint", "hint": "Any server that speaks the chat-completions dialect: OpenAI, a Gemini "
                          "OpenAI-compatible endpoint, vLLM, Ollama. You supply the base URL, the model name and the prices.",
                          "needs_base_url": True, "own_key_required": True},
    "mock": {"label": "Built-in mock (free)", "hint": "No model is called and nothing leaves this server. Produces schema-valid placeholder "
             "work so the pipeline, the logs and the failure handling can be tried without spending anything.",
             "needs_base_url": False, "own_key_required": False},
}


def _m(id, name, inp, out, note="", roles=(), free=False):
    return {"id": id, "name": name, "input_per_mtok": inp, "output_per_mtok": out, "note": note, "recommended_for": list(roles), "free": free}


CURATED = {
    "openrouter": [
        _m("google/gemini-3.8-flash", "Gemini 3.8 Flash", 0.825, 4.125, "Default annotator: strong on images for the price.", ("annotator",)),
        _m("z-ai/glm-5.4", "GLM 5.4 (open weights)", 1.4, 4.4, "Default reviewer: Z.ai's open-weight flagship with native vision; a different family than the default annotator.", ("reviewer",)),
        _m("moonshotai/kimi-k3.1-pro", "Kimi K3.1 Pro (open weights)", 0.253, 8.8, "Default adjudicator: Moonshot's open-weight multimodal reasoning flagship; a third family. Only runs on disputed episodes.", ("adjudicator",)),
        _m("stepfun/step-5", "Step 5 (open weights)", 1.0, 2.7, "Another open-weight flagship with vision."),
        _m("qwen/qwen4-35b-a3b", "Qwen4 35B A3B (open weights)", 0.06, 0.36, "Small open-weight multimodal model; very cheap."),
        _m("anthropic/claude-sonnet-5.5", "Claude Sonnet 5.5", 2.0, 10.0, "Closed-weight alternative reviewer."),
        _m("anthropic/claude-opus-5.5", "Claude Opus 5.5", 4.0, 20.0, "Closed-weight alternative adjudicator: strongest reasoning."),
        _m("anthropic/claude-fable-5.2", "Claude Fable 5.2", 8.0, 40.0, "Most capable, most expensive."),
        _m("openai/gpt-5.6-terra", "GPT-5.6 Terra", 2.0, 12.0, "A third model family, useful as an independent reviewer."),
        _m("anthropic/claude-haiku-5.5", "Claude Haiku 5.5", 0.10, 0.50, "Cheapest capable option for high volume."),
        _m("openai/gpt-5.6-luna", "GPT-5.6 Luna", 0.20, 1.20, "Low-cost."),
        _m("nvidia/nemotron-3.5-super-vl:free", "Nemotron 3.5 Super VL (free)", 0.0, 0.0, "Free tier: rate-limited, quality varies; fine for trying the flow.", free=True),
    ],
    "anthropic": [
        _m("claude-sonnet-5-5", "Claude Sonnet 5.5", 2.0, 10.0, "Balanced default for annotation and review.", ("annotator", "reviewer")),
        _m("claude-opus-5-5", "Claude Opus 5.5", 4.0, 20.0, "Strongest reasoning; suited to adjudication.", ("adjudicator",)),
        _m("claude-fable-5-2", "Claude Fable 5.2", 8.0, 40.0, "Most capable, most expensive."),
        _m("claude-haiku-5-5", "Claude Haiku 5.5", 0.10, 0.50, "Cheapest; high volume."),
    ],
    "openai_compatible": [],
    "mock": [
        _m("mock/agree", "Mock: agrees", 0, 0, "Annotates, reviews and approves; the happy path.", ("annotator", "reviewer", "adjudicator"), True),
        _m("mock/disagree", "Mock: disagrees", 0, 0, "As a reviewer its blind pass differs from the annotation, which sends the episode to adjudication.", free=True),
        _m("mock/reject", "Mock: rejects once", 0, 0, "As a reviewer it rejects the first submission and approves the rework.", free=True),
        _m("mock/low-confidence", "Mock: unsure", 0, 0, "Reports low confidence, so the agent hands the episode to a person.", free=True),
        _m("mock/invalid-output", "Mock: invalid output", 0, 0, "Returns an annotation that fails validation, to show how failures are logged.", free=True),
        _m("mock/unavailable", "Mock: provider down", 0, 0, "Every call fails like an unreachable provider, to show retries and the final failure.", free=True),
    ],
}
# Used when a model's price is unknown and the provider does not report cost: deliberately high, so the spend
# limit errs on the side of stopping early.
UNKNOWN_PRICE = (15.0, 75.0)

# ----------------------------------------------------------------------------- settings
# key -> spec. `roles` limits where it applies; `default` may differ per role.
SETTINGS = {
    "max_frames": {"label": "Frames per model call", "type": "int", "min": 2, "max": 64, "default": {"annotator": 24, "reviewer": 16, "adjudicator": 16},
                   "hint": "Still frames sampled across the episode. More frames = finer timing and higher cost."},
    "frame_width": {"label": "Frame width (px)", "type": "int", "min": 256, "max": 1280, "default": 512,
                    "hint": "Frames are downscaled to this width before they are sent."},
    "cameras": {"label": "Cameras used", "type": "int", "min": 1, "max": 4, "default": 1,
                "hint": "1 = the first camera only. With more, the frame budget is split between cameras."},
    "max_output_tokens": {"label": "Max output tokens per call", "type": "int", "min": 1000, "max": 64000, "default": 16000,
                          "hint": "Includes the model's reasoning. Too low truncates the answer and fails the run."},
    "max_repair_rounds": {"label": "Repair rounds", "type": "int", "min": 0, "max": 4, "default": {"annotator": 2, "reviewer": 1, "adjudicator": 1},
                          "hint": "When the output fails validation, the errors are sent back this many times before the run fails."},
    "min_confidence": {"label": "Hand over to a person below confidence", "type": "float", "min": 0, "max": 1,
                       "default": {"annotator": 0.3, "adjudicator": 0.6}, "roles": ["annotator", "adjudicator"],
                       "hint": "The model reports its own confidence (0-1). Below this the agent does not submit / decide; the work waits for a person. 0 disables it."},
    "max_runs_per_episode": {"label": "Max successful runs per episode", "type": "int", "min": 1, "max": 10, "default": 4,
                             "hint": "Stops an annotator and a reviewer agent from sending the same episode back and forth indefinitely."},
    "allowed_decisions": {"label": "Decisions the adjudicator may take", "type": "choices", "roles": ["adjudicator"],
                          "choices": ["accept_annotator", "accept_reviewer", "corrected", "indeterminate", "return_for_rework"],
                          "default": ["accept_annotator", "accept_reviewer", "corrected", "indeterminate", "return_for_rework"],
                          "hint": "Any other decision is left to a human adjudicator."},
    "instructions": {"label": "Extra instructions", "type": "text", "max": 4000, "default": "",
                     "hint": "Project-specific guidance added to the prompt (labelling conventions, edge cases)."},
    "input_price_per_mtok": {"label": "Input price ($ per million tokens)", "type": "float", "min": 0, "max": 1000, "default": None, "advanced": True,
                             "hint": "Only needed for an OpenAI-compatible endpoint or to override the catalog price. Used to enforce the spend limit."},
    "output_price_per_mtok": {"label": "Output price ($ per million tokens)", "type": "float", "min": 0, "max": 5000, "default": None, "advanced": True,
                              "hint": "As above."},
}
ROLE_DEFAULTS = {
    "annotator": {"provider": "openrouter", "model": "google/gemini-3.8-flash", "spend_limit_usd": 5.0},
    "reviewer": {"provider": "openrouter", "model": "z-ai/glm-5.4", "spend_limit_usd": 5.0},
    "adjudicator": {"provider": "openrouter", "model": "moonshotai/kimi-k3.1-pro", "spend_limit_usd": 5.0},
}


def default_settings(role: str) -> dict:
    out = {}
    for k, spec in SETTINGS.items():
        if spec.get("roles") and role not in spec["roles"]:
            continue
        d = spec["default"]
        out[k] = d.get(role) if isinstance(d, dict) else d
    return out


def clean_settings(role: str, given: dict | None) -> tuple[dict, list[str]]:
    """Validate user-supplied settings. Returns (settings to store, problems)."""
    out, errs = {}, []
    for k, v in (given or {}).items():
        spec = SETTINGS.get(k)
        if spec is None or (spec.get("roles") and role not in spec["roles"]):
            continue  # unknown / not applicable keys are dropped, not stored
        if v is None or v == "":
            continue  # fall back to the default
        t = spec["type"]
        try:
            if t == "int":
                v = int(v)
            elif t == "float":
                v = float(v)
            elif t == "text":
                v = str(v)
                if len(v) > spec["max"]:
                    raise ValueError(f"at most {spec['max']} characters")
            elif t == "choices":
                v = [c for c in spec["choices"] if c in list(v)]
                if not v:
                    raise ValueError("choose at least one")
            if t in ("int", "float") and not (spec["min"] <= v <= spec["max"]):
                raise ValueError(f"must be between {spec['min']} and {spec['max']}")
        except (TypeError, ValueError) as e:
            errs.append(f"{spec['label']}: {e}")
            continue
        out[k] = v
    return out, errs


def effective_settings(role: str, stored: dict | None) -> dict:
    return {**default_settings(role), **(stored or {})}


# ----------------------------------------------------------------------------- live OpenRouter catalog
_cache = {"at": 0.0, "models": None}
_lock = threading.Lock()
CACHE_SECONDS = 6 * 3600


def openrouter_models(force: bool = False) -> list[dict]:
    """Image-capable chat models from OpenRouter's public list (no key needed). Curated entries come first."""
    with _lock:
        fresh = _cache["models"] is not None and time.time() - _cache["at"] < CACHE_SECONDS
        if fresh and not force:
            return _cache["models"]
        curated = CURATED["openrouter"]
        if get_settings().app_env == "test":
            return curated
        try:
            r = httpx.get("https://openrouter.ai/api/v1/models", timeout=10)
            r.raise_for_status()
            seen, live = {m["id"] for m in curated}, []
            for m in r.json().get("data", []):
                arch = m.get("architecture") or {}
                if "image" not in (arch.get("input_modalities") or []) or "text" not in (arch.get("output_modalities") or ["text"]):
                    continue
                if "image" in (arch.get("output_modalities") or []) or m["id"].endswith(":batch") or m["id"] in seen:
                    continue
                p = m.get("pricing") or {}
                try:
                    inp, out = float(p.get("prompt") or 0) * 1e6, float(p.get("completion") or 0) * 1e6
                except (TypeError, ValueError):
                    continue
                if inp < 0 or out < 0:
                    continue  # routers with dynamic pricing
                live.append(_m(m["id"], m.get("name") or m["id"], round(inp, 4), round(out, 4), free=(inp == 0 and out == 0)))
            live.sort(key=lambda x: x["id"])
            _cache.update(at=time.time(), models=curated + live)
        except Exception as e:
            log.warning("OpenRouter model list unavailable, using the built-in list: %s", e)
            _cache.update(at=time.time() - CACHE_SECONDS + 300, models=curated)  # retry in five minutes
        return _cache["models"]


def models_for(provider: str) -> list[dict]:
    return openrouter_models() if provider == "openrouter" else CURATED.get(provider, [])


def price_for(provider: str, model: str, settings: dict | None = None) -> tuple[tuple[float, float], bool]:
    """((input, output) USD per million tokens, known?)."""
    s = settings or {}
    if s.get("input_price_per_mtok") is not None and s.get("output_price_per_mtok") is not None:
        return (float(s["input_price_per_mtok"]), float(s["output_price_per_mtok"])), True
    if provider == "mock":
        return (0.0, 0.0), True
    for m in models_for(provider):
        if m["id"] == model:
            return (m["input_per_mtok"], m["output_per_mtok"]), True
    return UNKNOWN_PRICE, False


def platform_key(provider: str) -> str:
    """The server-wide key for a provider ("" when there is none)."""
    s = get_settings()
    if provider == "openrouter":
        return s.openrouter_api_key
    if provider == "anthropic":
        return s.anthropic_api_key
    return ""
