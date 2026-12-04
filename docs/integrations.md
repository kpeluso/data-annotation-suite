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

## Enabling a real VLM reviewer (costs money per review)

1. Get explicit budget approval; each review sends up to `VLM_MAX_FRAMES` (8) JPEG frames plus the annotation JSON.
2. Set `VLM_PROVIDER=anthropic`, `VLM_API_KEY`, optionally `VLM_MODEL`; add `vlm` to `MACHINE_REVIEWERS`.
3. Restart api + worker. *Admin -> Integrations* shows the reviewer as available.
4. Set a spend limit in the provider console first.

Failures (timeout, quota, malformed output) are recorded as `review.machine_failed` audit events and never block
the human workflow unless the policy says `require_machine_review` and *no* machine reviewer succeeded.
