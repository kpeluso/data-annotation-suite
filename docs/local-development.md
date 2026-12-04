# Local development

Two ways to run everything. Both keep all ports on `127.0.0.1`.

## A. Without Docker (what this project was built and tested with)

Needs user-space binaries of PostgreSQL 16, Redis, NATS server, MinIO and FFmpeg on `PATH` (or in the directory named
by `DAS_TOOLS_BIN`), Python 3.12 with `uv`, and Node 22.

```bash
cd backend && uv venv --python 3.12 && uv pip install -e '.[dev]' && cd ..
(cd frontend && npm ci)
scripts/dev.sh up        # starts Postgres/Redis/NATS/MinIO, migrates, starts API + worker + web, seeds demo data
scripts/dev.sh status
scripts/dev.sh down
```

- App: <http://localhost:3000> - API docs: <http://127.0.0.1:8000/api/docs>
- Demo users: `owner@demo.test`, `annotator@demo.test`, `annotator2@demo.test`, `reviewer@demo.test`,
  `reviewer2@demo.test`, `adjudicator@demo.test`, `customer@demo.test`.
- **Signing in locally:** no e-mail is sent. Request a link on the login page, then open
  <http://127.0.0.1:8000/api/dev/mailbox?email=owner@demo.test> and follow the newest link. (The dev mailbox
  exists only when `APP_ENV` is not `production` and no Resend key is set.)
- Data lives in `./dev-data` (git-ignored). Logs: `dev-data/logs/*.log`.
- Ports: Postgres 55432, Redis 56379, NATS 54222, MinIO 59000, API 8000, web 3000.

## B. With Docker Compose

```bash
cp .env.example .env      # set TAILSCALE_IP=127.0.0.1, TLS_MODE=internal, SITE_HOST=localhost, secrets, and
                          # DATABASE_URL=postgresql+psycopg://das:<LOCAL_DB_PASSWORD>@postgres:5432/das
docker compose --profile localdb up -d --build
docker compose exec api python -m das.cli bootstrap --email you@example.com --org "My Lab"
```

The Compose files could not be executed on the build machine (no Docker there); see `deployment.md`.

## Tests

```bash
scripts/dev-services.sh start
cd backend && .venv/bin/pytest          # 23 tests, ~1 minute; uses database das_test, bucket das-test, stream DAS_TEST
cd frontend && npx tsc --noEmit && npm run build
```

The backend tests are real integration tests: they run the API in-process and a real worker thread against
Postgres, Redis, NATS JetStream, MinIO, DBOS and FFmpeg.

## Useful commands

```bash
cd backend
.venv/bin/python -m das.cli check                 # connectivity + configuration report (no secrets printed)
.venv/bin/python -m das.cli seed-demo             # idempotent
.venv/bin/python -m das.cli import-dataset --format mp4_json --path /path/to/dir --project "My import"
.venv/bin/python -m das.cli warehouse-sync        # Parquet extracts (+ Snowflake load when configured)
```
