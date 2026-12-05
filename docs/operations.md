# Operations

## Health

| Check | How |
|---|---|
| Liveness | `GET /healthz` (API) |
| Readiness | `GET /readyz` - Postgres, Redis, object storage; reports the e-mail mode |
| Everything | `docker compose ps`; `docker compose exec api python -m das.cli check` |
| Worker | worker container health check scrapes its own `/metrics` on 9101 |
| Queue | `das_outbox_pending` (relay lag), JetStream consumer lag via the NATS exporter, dead letters in stream `DAS_DLQ` |

## Logs, metrics, traces

- **Logs**: JSON on stdout with `correlation_id`, `request_id`, `user_id`, `episode_id`, `batch_id` where known.
  Docker rotates them (10 MB x 3 per container). With the `obs` profile they are shipped to Loki (7-day retention).
  Secrets, tokens and annotation payloads are not logged; e-mail addresses appear only in auth audit rows.
- **Metrics**: Prometheus scrapes API `/metrics` and worker `:9101` (15 days / 1 GB cap). Dashboard *DAS overview*
  is provisioned in Grafana. Alert rules: `infra/prometheus/alerts.yml` (API/worker down, 5xx rate, outbox backlog,
  dead letters, transcode failures, workflow errors, machine-reviewer failures). No pager is wired up.
- **Traces**: OpenTelemetry spans (HTTP request -> service -> workflow step -> transcode / reviewer call) exported
  over OTLP to the collector -> Tempo (72 h). The correlation id of an episode ties traces, logs and audit rows together.
- **Audit**: `audit_events` (who/what/when, append-only) is the durable record; visible per project/batch/episode in
  the admin UI and included in exports.
- No Sentry.

## Backups and restore

```bash
scripts/backup.sh /srv/das-backups                                  # pg_dump (custom format) + bucket mirror
RESTORE_DATABASE_URL=postgresql://... scripts/restore.sh /srv/das-backups das-<timestamp>.dump
```

- Schedule nightly, e.g. `15 3 * * * cd /srv/data-annotation-suite && scripts/backup.sh /srv/das-backups >> /var/log/das-backup.log 2>&1`.
- Supabase free tier has **no** point-in-time recovery and pauses inactive projects after about a week; the nightly
  dump is your backup. Copy backups off the host if losing the host must not lose data (that costs storage).
- Restore drill: restore into a scratch database, point a throw-away stack at it, sign in, open an episode, play video.
- NATS and Redis are not backed up on purpose: unpublished events are still in the Postgres outbox; Redis holds only
  rate-limit counters.

## Retention and disk

| Data | Retention |
|---|---|
| Originals, HLS derivatives, exports | kept until an admin deletes the project data (no automatic deletion) |
| NATS stream | 7 days / `NATS_STREAM_MAX_MB` (default 128 MB); DLQ 30 days |
| Worker scratch (`/work`) | removed after each job |
| Container logs | 30 MB per container |
| Loki / Tempo / Prometheus | 7 d / 72 h / 15 d or 1 GB |

Watch `docker system df` and the MinIO volume: HLS derivatives are roughly 0.5-1x the size of the originals.

## Secret rotation

| Secret | How to rotate | Effect |
|---|---|---|
| `SESSION_SECRET` | change in `.env`, `docker compose up -d api worker` | all users are signed out |
| `RESEND_API_KEY` | create new key in Resend, update `.env`, restart api, delete old key | none |
| `S3_ACCESS_KEY/SECRET` | MinIO root credentials: change both in `.env`, restart minio, api, worker | outstanding presigned URLs stop working (15 min lifetime anyway) |
| Database password | rotate in Supabase, update `DATABASE_URL`, restart api + worker | brief reconnect |
| VLM / Argus / Snowflake / Cloudflare tokens | update `.env`, restart the consumer | none |
| `ANTHROPIC_API_KEY` / `OPENROUTER_API_KEY` (AI agents) | update `.env`, `scripts/prod.sh restart api worker` | none; runs in flight fail with `provider_auth_failed` and can be retried from the agent log |
| An agent's own API key | Project admin -> AI agents -> Edit -> paste the new key | none |
| `AGENT_KEY_SECRET` (or `SESSION_SECRET` when it is unset) | change in `.env`, restart api + worker, then re-enter every agent's own key | stored agent keys can no longer be decrypted: runs fail with `api_key_unreadable` until the key is entered again |

## AI agents

- Where to look: *Project admin -> AI agents -> Activity log*. "Runs" has one row per piece of work with its outcome or
  failure reason; open a run for every step (frames, prompts, model answers, validation, cost). Search covers all of it.
- A failed or handed-over run never moves the episode: it stays where it was, assigned to the agent. Either fix the
  cause and press *Retry this work*, or reassign the episode to a person on the batch page.
- Spend: each agent has its own limit (hard stop, checked before every call). Agents on the server's key also share
  `AGENT_PLATFORM_MAX_SPEND_USD`. Both are raised without a restart (agent: Edit; server cap: `.env` + restart).
- Temporary provider problems (429, 5xx, timeouts) are retried 3 times with backoff, then the run fails with the reason.
- A new release that adds an event subject updates the worker's NATS consumer on start (see `worker.py`).

## Common procedures

- **Dead-lettered message**: inspect with `nats stream view DAS_DLQ`; fix the cause; re-emit by inserting nothing
  by hand - instead retry from the UI (re-run ingest / QA / export) which creates a fresh event.
- **Stuck episode in `validating`**: check worker logs for the episode's correlation id; a failed transcode moves the
  episode to `ingest_failed` with an actionable message; discard the bad upload and retry ingestion.
- **Add a user**: Admin -> Members -> Invite. Invitations expire after 72 h.
- **Remove access**: Admin -> Members -> remove role / deactivate; existing sessions are checked against the
  database on every request, so access ends immediately.
