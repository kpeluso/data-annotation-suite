# Data Annotation Suite

A private, role-based platform for annotating robot episodes (multi-camera video + telemetry) and proving their
quality: **annotator -> blind independent reviewer (human + automated) -> senior adjudicator -> batch quality gate
-> export**. Every submission, review, decision and state change is versioned and auditable.

**Start here:** [`docs/WHAT_WE_BUILT_AND_HOW_TO_TEST.md`](docs/WHAT_WE_BUILT_AND_HOW_TO_TEST.md) - plain-English
tour, what works and what does not, and step-by-step test flows for every role.

## Status

| | |
|---|---|
| Application (API, worker, browser UI) | Built; backend covered by integration tests against real Postgres / NATS JetStream / Redis / MinIO / DBOS / FFmpeg |
| Real-data validation | 7 episodes from 4 public datasets run end to end ([report](docs/dataset-validation-report.md)) |
| Production | **Live on the tailnet without Docker** (`scripts/prod.sh`), at `https://das.somuchflare.com` with a Let's Encrypt certificate (DNS-01 through Cloudflare) ([deployment](docs/deployment.md)) |
| External providers (Resend, real VLM, Argus, CVAT server, Snowflake) | Adapters exist; none was exercised with a real account |

## Run it locally

```bash
scripts/dev.sh up          # Postgres, Redis, NATS, MinIO, API, worker, web + demo data, all on 127.0.0.1
open http://localhost:3000 # sign in as owner@demo.test; the sign-in link appears at
                           # http://127.0.0.1:8000/api/dev/mailbox?email=owner@demo.test
```

Details and the Docker alternative: [`docs/local-development.md`](docs/local-development.md).

## Documentation

| Document | For |
|---|---|
| [What we built and how to test it](docs/WHAT_WE_BUILT_AND_HOW_TO_TEST.md) | product owner / tester |
| [Architecture](docs/architecture.md) | how the pieces fit, lifecycle diagram |
| [Local development](docs/local-development.md) | running and testing on a laptop or server |
| [Deployment](docs/deployment.md) | production setup (Tailscale-only, or public behind Cloudflare Access) |
| [Operations](docs/operations.md) | health, logs/metrics/traces, backups, upgrades, secret rotation |
| [Security and Tailscale](docs/security.md) | access boundary, auth, permissions, ACL snippet |
| [Data model](docs/data-model.md) | tables, annotation format, what is immutable |
| [Integrations](docs/integrations.md) | reviewers, Argus, CVAT, LeRobot, Snowflake/dbt |
| [Export format](docs/export-format.md) | what an export archive contains |
| [Dataset validation report](docs/dataset-validation-report.md) | real datasets tried, limits, findings |
| [Known limitations](docs/known-limitations.md) | what is missing or unverified |

## Layout

```
backend/     FastAPI app, worker, DBOS workflows, reviewers, importers, migrations, tests
frontend/    Next.js + TypeScript UI
infra/       Caddy, NATS, Prometheus, Grafana, Loki, Tempo, OpenTelemetry collector configs
analytics/   dbt starter project (downstream reporting only)
scripts/     dev stack, backup/restore, dataset sample fetchers, live validation run
docs/        everything above
```

## Ground rules baked into the code

- PostgreSQL is the only source of truth; Redis and NATS can be lost without losing work.
- The browser never talks to the database; every permission is checked in the API.
- Originals are immutable; submitted work is never edited in place; machine output never replaces human work.
- No secrets in the repository. Missing credentials switch off one integration, not the application.
