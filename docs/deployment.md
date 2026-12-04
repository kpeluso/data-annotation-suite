# Deployment (single Docker host, Tailscale-only)

Target: `https://data.somuchflare.com`, reachable **only** from devices on the tailnet.

> **Status: prepared, not deployed.** The build machine user has no root and no Docker, cannot change DNS,
> Tailscale policy or TLS, and could not read the existing Resend configuration. Nothing was exposed publicly.
> The Compose stack, Caddy configuration and observability configuration in this repository are syntax-checked but
> **have never been started**. Expect to fix small issues on first boot.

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
