# Integrations

Each integration is optional. If it is not configured, only that feature is unavailable; the app says so in
*Admin -> Integrations* and continues to work.

| Integration | Status in this build |
|---|---|
| Resend e-mail | Implemented (HTTPS API call). **Not exercised**: the existing Resend configuration on the host is not readable by the build user. Without a key the app uses a local dev mailbox (development only). |
| Deterministic reviewer | Implemented and tested. Schema, timestamps, coordinates, coverage/gaps, telemetry sanity (NaN, time order, spikes), camera sync. |
| Mock VLM reviewer | Implemented and tested. Deterministic; reacts to markers in caption/notes text (`[mock:critical]`, `[mock:major]`, `[mock:uncertain]`) so routing can be tested without a model. Do not enable in production. |
| VLM reviewer | Implemented behind a provider interface: Anthropic (official SDK, structured JSON output, default model `claude-opus-5-5`) and any OpenAI-compatible endpoint. Tested only with a stub provider - **no real model call was made** (no key, no paid inference). Install with `pip install '.[vlm]'` (or build arg `EXTRAS=[vlm]`). |
| Argus | Adapter + mock. **The HTTP contract is assumed, not confirmed**: `POST {ARGUS_BASE_URL}/v1/qa` (review an annotation) and `POST {ARGUS_BASE_URL}/v1/preannotate` (propose one), JSON bodies, bearer token; the expected request/response fields are written down at the top of `reviewers/argus.py`. Adjust `reviewers/argus.py` when the real API is known. `ARGUS_BASE_URL=mock` uses the built-in mock. |
| CVAT | File-level conversion of "CVAT for video 1.1" XML <-> bbox/polygon items (unit-tested with hand-written XML). No live CVAT server integration. |
| LeRobot | Import of v2.1 trees (tested with real RoboInter files); export of an annotation side-car. |
| Snowflake + dbt | `python -m das.cli warehouse-sync` writes Parquet extracts (tested) and, when `SNOWFLAKE_ENABLED=true`, PUT/COPYs them (**untested** - no account). `analytics/dbt` has three starter models (**never run**). User e-mail addresses are not exported. |

## Meta SAM 3.1: suggested boxes and a box-checking reviewer (costs money per call)

`META_API_KEY` in `.env` makes two things *available*; each project switches them on in its settings
(`projects.settings`, set at creation or in the database):

```json
{"machine_reviewers": ["deterministic", "sam"],
 "sam": {"preannotate": true, "track": "objects", "cameras": "all",
         "concepts": {"gripper": "robot arm", "container": "bowl", "target_object": "toy"}}}
```

- **Suggested boxes.** When an episode becomes *Ready*, each concept is sent once per camera. Tracked objects come back
  as boxes, one per object per second, stored as an unsubmitted `preannotation` revision. The annotator's first draft
  starts from it; nothing counts until a person submits.
- **Reviewer `sam`.** After submission every box is compared with what SAM finds for that label on the nearest frame.
  Overlap under 10 % with SAM at least 80 % confident is a critical finding (routes to adjudication); weaker mismatches
  are flags with SAM's box offered as a correction. No boxes means no call.
- **Cost.** Meta bills $0.20 per 1,000 video frames, minimum 50 per request. Only a 2 fps, 640 px proxy clip is sent
  (`SAM_PROXY_FPS`, `SAM_MAX_FRAMES`), so a 40 s camera costs about 1.6 cents per concept. Every call is logged in
  `<WORK_DIR>/sam-usage.jsonl`; calls are refused once `SAM_MAX_SPEND_USD` (default 15) is reached.
  `python -m das.cli sam-usage` prints the total.
- **Data leaves the server.** The proxy clip goes to Meta. Do not enable SAM on a project whose licence forbids
  sharing the footage (the Poseidon preview projects are an example).
- Prompts are one short noun phrase each. "robot gripper" found nothing on DROID footage; "robot arm" did.

## Enabling a real VLM reviewer (costs money per review)

1. Get explicit budget approval; each review sends up to `VLM_MAX_FRAMES` (8) JPEG frames plus the annotation JSON.
2. Set `VLM_PROVIDER=anthropic`, `VLM_API_KEY`, optionally `VLM_MODEL`; add `vlm` to `MACHINE_REVIEWERS`.
3. Restart api + worker. *Admin -> Integrations* shows the reviewer as available.
4. Set a spend limit in the provider console first.

Failures (timeout, quota, malformed output) are recorded as `review.machine_failed` audit events and never block
the human workflow unless the policy says `require_machine_review` and *no* machine reviewer succeeded.

## AI agents: automatic annotation, review and adjudication (costs money per call unless the mock is used)

Set up in the app: *Project admin -> AI agents -> New agent* (role, model, key, spend limit, behaviour). Then pick the
agent in *Batch -> Episodes -> Assign / Bulk assign* like a person. Assigning starts the work.

| Provider | Key | Cost accounting |
|---|---|---|
| OpenRouter | `OPENROUTER_API_KEY` on the server, or a key entered per agent | exact: OpenRouter reports the cost of each call |
| Anthropic (Claude API) | `ANTHROPIC_API_KEY` on the server, or per agent | tokens x catalog price |
| OpenAI-compatible endpoint | per agent (required), plus base URL | tokens x the prices entered for the agent (else a high assumed price) |
| Built-in mock | none | free; nothing leaves the server |

Suggested defaults (OpenRouter list prices on 2026-12-05, US$ per million tokens in/out; chosen by price tier and model
family, not benchmarked on your data):

| Role | Model | Price | Why |
|---|---|---|---|
| Annotator | `google/gemini-3.8-flash` | 0.825 / 4.125 | runs on every episode: cheap, good with images |
| Reviewer | `z-ai/glm-5.4` (open weights) | 1.4 / 4.4 | Z.ai's open-weight flagship with native vision; a different model family than the annotator, so the review is a real second opinion |
| Adjudicator | `moonshotai/kimi-k3.1-pro` (open weights) | 0.253 / 8.8 | Moonshot's open-weight multimodal reasoning flagship; a third family; only runs on disputed episodes |

Other defaults: $5 spend limit per agent, $10 server-wide cap for agents on the server's keys, 24 frames per call for the
annotator and 16 for the others at 512 px, first camera only, 2 repair rounds (annotator) / 1, hand over to a person below
confidence 0.3 (annotator) / 0.6 (adjudicator), at most 4 successful runs per episode.

Measured once on 2026-12-05 (DROID sample, 19.5 s, real models through OpenRouter): annotator $0.03, reviewer $0.09 (two calls),
adjudicator $0.13 (reasoning tokens are billed as output), all first attempt, structured output accepted by all three.
The open-weight reviewer and adjudicator were picked from the OpenRouter catalog (recency, flagship tier, image input,
structured output), not benchmarked. Claude Sonnet 5.5 / Opus 5.5 remain in the list as closed-weight alternatives.

**With SAM 3.1:** when a project has SAM pre-annotation switched on, the boxes SAM drew on a box track are kept exactly as
drawn by the annotator agent (logged as `preannotation.kept`); the model fills the episode fields, segments, events and
captions. After submission SAM's box check runs as a machine reviewer as usual. So a fully automatic episode is:
SAM draws boxes -> annotator agent -> rule checks + SAM box check -> reviewer agent -> adjudicator agent if disputed.

How a run works: the worker samples frames, asks the model for JSON matching a schema derived from the task schema,
normalises and validates it with the same validator as human work, sends validation errors back for the configured
number of repair rounds, then submits through the normal workflow. A reviewer agent makes two calls: an independent
pass without the annotation, then the judgement. Agents see still frames only (no audio, no telemetry values) and
cannot draw masks, keypoints or polygons.

Quality gate: an agent's review counts for `review_coverage` but not for `human_review_coverage`. The default policy
requires full human review coverage, so a fully automated batch is recommended for rework until you either lower that
threshold in the QA policy (or switch it to `review_coverage`) or override the gate with a reason.
