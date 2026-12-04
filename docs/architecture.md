# Architecture

A modular monolith: one FastAPI codebase (`backend/das`) run as two kinds of process (**API** and **worker**), a
Next.js browser client, and standard infrastructure. PostgreSQL is the only system of record.

```mermaid
flowchart LR
  subgraph tailnet["Private tailnet (Tailscale) - nothing here is reachable from the public internet"]
    B[Browser<br/>Next.js UI + hls.js]
    subgraph host["Docker host (Akamai/Linode)"]
      C[Caddy ingress<br/>bound to the 100.x tailnet IP only]
      W[web: Next.js]
      A[api: FastAPI<br/>auth, RBAC, state machine, media gateway]
      K[worker: outbox relay + DBOS workflows<br/>+ FFmpeg transcodes + machine reviewers]
      N[(NATS JetStream<br/>events, retries, DLQ)]
      R[(Redis<br/>rate limits / cache only)]
      M[(MinIO<br/>originals + HLS derivatives + exports)]
      O[Prometheus / Grafana / Loki / Tempo<br/>via OpenTelemetry]
    end
  end
  subgraph ext["External managed providers (outside the tailnet, outbound HTTPS only)"]
    P[(Supabase PostgreSQL<br/>system of record + DBOS state)]
    E[Resend<br/>magic-link e-mail]
    V[VLM provider / Argus<br/>optional]
    S[(Snowflake + dbt<br/>optional, downstream only)]
  end
  B -->|HTTPS| C --> W
  C -->|/api| A
  B -. presigned PUT (uploads) .-> C -.-> M
  A --> P & R & M
  A -->|transactional outbox row| P
  K -->|poll outbox| P
  K <--> N
  K --> M
  K --> V
  A --> E
  K -. scheduled extract .-> S
  A & K -. metrics, logs, traces .-> O
```

## Why it is built this way

| Concern | Decision |
|---|---|
| Source of truth | PostgreSQL only. Redis can be wiped; NATS can be wiped and replayed from the outbox; MinIO holds bytes whose keys/hashes are in Postgres. |
| Trust boundary | The browser talks only to the API (and to MinIO with short-lived presigned upload URLs). No database client or service key in the browser. Authorization is enforced in FastAPI dependencies (`api/deps.py`); non-members get 404 so ids cannot be probed. |
| Workflow state | `statemachine.py` is the single place an episode/batch changes state. Every transition locks the row, checks the transition table and who may trigger it, and writes `workflow_transitions` + `audit_events` in the same transaction. |
| Durable execution | DBOS workflows are **short, event-driven and bounded**: each event (`annotation.submitted`, `review.completed`, ...) starts one workflow whose id is `<subject>:<outbox event id>`, so a redelivered message cannot run it twice. Long human waits are *state in Postgres*, not sleeping workflows (DBOS's long-suspend feature is a paid tier and is not used). |
| Messaging | Transactional outbox: business change + event row commit together. The relay publishes to JetStream with `Nats-Msg-Id` = event id (server-side de-duplication). Durable pull consumers with explicit ack, bounded redelivery with backoff, then a dead-letter stream (`<STREAM>_DLQ`). Handlers are idempotent (`processed_events`). |
| Media | Originals are immutable objects (`.../original/...`, sha256 recorded). The worker (never the API) probes with ffprobe and transcodes with FFmpeg to HLS renditions + poster under `.../derived/...`. Playback goes through an authenticated API gateway that only serves whitelisted HLS file names of an episode the caller may see. |
| Independent review | Two-phase review enforced server-side: the reviewer first records a **blind** pass; only then does the API reveal the annotation, machine findings and the comparison. Annotator and reviewer must be different users. |
| Machine reviewers | Uniform `ReviewResult` (verdict, confidence, findings with target/time range/severity/category/evidence) + provenance (provider, model, version, rubric, prompt hash, inputs). Deterministic validators and a mock VLM always work; real VLM/Argus are optional adapters. Machine output never overwrites human work. |
| Batch gate | Metrics are computed from recorded facts with a **snapshot of the policy version**, an `as_of` time and a sha256 of the inputs; `verify` recomputes and compares. The decision (accept/reject/rework) is an explicit, audited human action; deviating from the recommendation needs a rationale. |
| Immutability | Database triggers refuse UPDATE/DELETE on submitted revisions, reviews, findings, audit, transitions, schema/policy versions and decided gate results - even for code with direct DB access. |

## Episode and batch lifecycle

```mermaid
stateDiagram-v2
  [*] --> ingested
  ingested --> validating: uploads finalized
  validating --> ready: video probed + transcoded to HLS
  validating --> ingest_failed: bad/missing media
  ingest_failed --> ingested: discard bad upload, retry
  ready --> assigned
  assigned --> annotating
  annotating --> submitted: validators pass
  submitted --> independent_review: machine reviews recorded
  independent_review --> episode_approved: agree, no critical findings
  independent_review --> rework: reviewer rejects
  independent_review --> adjudication: disagreement / critical / uncertain / human-machine conflict
  rework --> annotating
  adjudication --> episode_approved: accept annotator / reviewer / corrected
  adjudication --> rework
  adjudication --> indeterminate
  episode_approved --> batch_qa: gate run for the batch
  batch_qa --> accepted
  batch_qa --> rejected
  batch_qa --> rework
  accepted --> exported
```

## Event subjects

`episode.ingested`, `media.transcode.requested`, `media.transcode.completed`, `annotation.submitted`,
`review.requested`, `review.completed`, `adjudication.requested`, `adjudication.completed`, `batch.qa.requested`,
`batch.qa.completed`, `export.requested`, `export.completed`. On the wire they are prefixed with the lower-cased
stream name (`das.annotation.submitted`).

## Code map

| Path | What |
|---|---|
| `backend/das/api/` | HTTP layer: `auth`, `admin`, `episodes` (uploads, media gateway), `work` (annotate/review/adjudicate), `qa` (gate, exports, reports) |
| `backend/das/svc_*.py` | Domain services (annotation, review + routing, QA gate, media, export) |
| `backend/das/workflows.py`, `worker.py` | DBOS workflows/steps; outbox relay, NATS consumers, transcode loop |
| `backend/das/reviewers/` | deterministic, mock VLM, VLM (Anthropic / OpenAI-compatible), Argus adapter + mock |
| `backend/das/importers/`, `integrations/` | dataset adapters, telemetry parsers, CVAT XML, warehouse extract |
| `backend/migrations/` | Alembic: schema + immutability triggers |
| `frontend/` | Next.js app (see `frontend/README.md`) |
| `infra/`, `docker-compose.yml` | Deployment: Caddy, NATS, observability configs |
| `scripts/` | `dev.sh` (one-command local stack), backup/restore, dataset sample fetchers, live validation run |
