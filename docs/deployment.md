# Deployment (single host, Tailscale-only)

Live at: `https://das.somuchflare.com`, reachable **only** from devices on the tailnet.

> **Status: live on the build host WITHOUT Docker** (`scripts/prod.sh`, section "Running without Docker" below).
> The deploying user has no root, so Docker could not be installed. The Docker Compose stack described in the rest of
> this page is syntax-checked but **has never been started**; it is the alternative if you later prefer containers.

## Running without Docker (what is live)

Every process runs as the unprivileged user under a small restart loop; internal services listen on `127.0.0.1`
only; Caddy is the single ingress and binds **only** to the Tailscale address (the script refuses any other).

| Piece | Where |
|---|---|
| Ingress (Caddy, HTTPS) | `TAILSCALE_IP:HTTPS_PORT` (default 8443) = app + API; `TAILSCALE_IP:S3_HTTPS_PORT` (9443) = presigned uploads |
| web 43000, api 48000, worker metrics 49101, redis 46379, nats 44222/48222, minio 49000 | `127.0.0.1` only |
| PostgreSQL | `DATABASE_URL` (Supabase), outbound TLS |
| Data (objects, event stream, certificates, logs) | `~/das-prod-data` (mode 700) |
| Tools (redis, nats, minio, ffmpeg, caddy, pg_dump 17) | `~/.local/share/das-tools` |

```bash
scripts/prod.sh up | down | restart [name...] | status
scripts/prod.sh smoke                      # end-to-end check through the real ingress (throw-away organization)
scripts/prod.sh cli first-run --email you@example.com --org "Your org"   # owner account + sample project
scripts/prod.sh backup ~/das-backups       # pg_dump of schemas public+dbos, incremental object mirror
scripts/prod.sh install-boot               # @reboot crontab entry (installed on this host)
scripts/prod.sh install-backup             # nightly 03:17 backup to ~/das-backups (installed on this host)
```

`.env` is read as data, never sourced by a shell. Besides the names in `.env.example` it accepts Supabase's plain
`postgresql://` URL and Resend's SMTP-style names (`SMTP_HOST=smtp.resend.com`, `SMTP_PASS` = API key, `SMTP_FROM`).
`HTTPS_PORT` defaults to 8443 because an unprivileged process cannot bind 443; to use 443 run once as root
`setcap cap_net_bind_service=+ep ~/.local/share/das-tools/caddy/caddy` and set `HTTPS_PORT=443`.
`TLS_MODE=cloudflare` plus `CLOUDFLARE_API_TOKEN` gives a publicly trusted certificate through DNS-01.

Verified on this host: `scripts/prod.sh smoke` (sign-in session, presigned uploads through port 9443, transcode,
authenticated HLS playback, developer endpoints hidden, logout), one backup and a restore drill of that backup into
a scratch PostgreSQL 17. **Not verified:** a real e-mail delivery, a reboot, and reachability from a second tailnet
device. `migrate` also locks down Supabase's auto-generated Data API: no grants to `anon`/`authenticated` on
`public`, row-level security on every table with no policies.

Choose the Supabase region closest to the host. Measured from this New Jersey host: Sydney 230 ms per query (5 s for
an episode page), US West 67 ms (current).

`OPENROUTER_API_KEY` alone enables the `vlm` reviewer (Claude through OpenRouter; `VLM_MODEL` overrides the model).
A project can choose its own reviewers with `settings.machine_reviewers`; the sample project created by `first-run`
excludes the paid model. `BACKUP_S3_*` adds an off-host copy of every backup to any S3-compatible bucket.

## What listens where

| Service | Published on the host? | Notes |
|---|---|---|
| caddy | `TAILSCALE_IP:443` and `TAILSCALE_IP:9443` only | 443 = app + API (+ `/grafana` when the obs profile runs); 9443 = object storage for presigned browser uploads |
| api, worker, web, redis, nats, minio, observability | **no** | internal Docker network only |
| PostgreSQL | external (Supabase) | outbound TLS from the host |

Caddy additionally returns 404 for `/metrics`, `/api/docs`, `/api/openapi.json` and `/api/dev/*`. MinIO's web console
is disabled. No Tailscale Funnel, no Cloudflare Tunnel route, no public reverse proxy must be added for this app.

**This host also runs other production services (two of them behind a Cloudflare tunnel).** Do not add this
application to that tunnel. The Compose limits allow up to ~2.4 GB for the core stack on a 3.8 GB machine; check
`free -m` with the existing services running before enabling the `obs` profile (+ ~1 GB of limits).

## Steps

1. **Docker**: install Docker Engine + Compose plugin (needs root). Put the deploying user in the `docker` group.
2. **Code**: clone the repository on the host.
3. **Database**: create a Supabase project (free tier is enough to start), copy the *Session pooler* connection
   string into `DATABASE_URL` as `postgresql+psycopg://...`. In Supabase, leave the Data API unused (the app never
   uses it); you may disable it under *Project Settings -> Data API*.
4. **`.env`**: `cp .env.example .env`, fill every value (see comments in the file). `chmod 600 .env`.
   `TAILSCALE_IP` = output of `tailscale ip -4`.
5. **DNS for `data.somuchflare.com`** (pick one):
   - *Simplest:* in Cloudflare DNS add an `A` record `data` -> the host's `100.x.y.z` tailnet address, **DNS only
     (grey cloud, not proxied)**. The address is only routable inside the tailnet.
   - *More private:* no public record; in the Tailscale admin console add a split-DNS / custom record so tailnet
     devices resolve the name to the tailnet address.
6. **TLS** (pick one):
   - `TLS_MODE=cloudflare`: create a Cloudflare API token limited to *Zone -> DNS -> Edit* for `somuchflare.com`, set
     `CLOUDFLARE_API_TOKEN` and `ACME_EMAIL`. Caddy obtains a Let's Encrypt certificate using DNS-01 - no inbound
     internet connection is needed.
   - `TLS_MODE=internal`: Caddy issues a certificate from its own private CA; browsers warn until you install
     Caddy's root certificate (`docker compose cp caddy:/data/caddy/pki/authorities/local/root.crt .`) on each device.
7. **Start**: `docker compose up -d --build` (first build takes several minutes on 2 vCPUs), then
   `docker compose ps` - every service should be `healthy`.
8. **First owner**: `docker compose exec api python -m das.cli bootstrap --email <owner e-mail> --org "<name>"`.
9. **Check**: `docker compose exec api python -m das.cli check`; from a tailnet device open
   `https://data.somuchflare.com`, request a sign-in link, sign in.
10. **Prove it is private**: from a device *not* on the tailnet, `curl -m 10 https://data.somuchflare.com` must time
    out or fail to connect; on the host, `ss -tlnp | grep -E ':443|:9443'` must show only the `100.x` address.
11. **Tailscale ACL (recommended)**: tag the host (e.g. `tag:data`) and allow only the group that should use the app to
    reach `tag:data:443,9443`. See `security.md` for a snippet. Do not broaden existing rules.
12. **Observability (optional)**: set `OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318` and
    `GRAFANA_ADMIN_PASSWORD`, then `docker compose --profile obs up -d`. Grafana: `https://data.somuchflare.com/grafana/`.
13. **Backups**: schedule `scripts/backup.sh` (see `operations.md`).

## Upgrade / rollback

- Upgrade: `git pull && docker compose build && docker compose up -d` (the `migrate` service runs Alembic first;
  API/worker start only after it succeeds).
- Roll back the code: `git checkout <previous commit> && docker compose build && docker compose up -d`. Migrations
  are additive so far; if a future migration must be reverted: `docker compose run --rm migrate alembic downgrade -1`
  **after** taking a backup.

## What was not tested

Docker images/Compose start-up; Caddy with either TLS mode; the 9443 upload path through Caddy; Supabase as the
database (tests ran against PostgreSQL 16 locally - same engine, but pooler behaviour is unverified); Resend
delivery; the observability containers; backup/restore scripts. Everything application-level was tested with the
same code running as plain processes (see `WHAT_WE_BUILT_AND_HOW_TO_TEST.md`).
