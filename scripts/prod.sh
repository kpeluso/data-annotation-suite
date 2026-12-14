#!/usr/bin/env bash
# Production WITHOUT Docker or root: every process runs as the current user, internal services listen on 127.0.0.1
# only, and the single ingress (Caddy, HTTPS) binds ONLY to this machine's Tailscale address.
#
#   scripts/prod.sh up        build the web app if needed, migrate, start everything (each process auto-restarts)
#   scripts/prod.sh down      stop everything started by this script
#   scripts/prod.sh restart [name...]
#   scripts/prod.sh status
#   scripts/prod.sh smoke     end-to-end check through the real ingress with a throw-away organization
#   scripts/prod.sh backup <dir>   database dump + object-storage mirror (install-backup: nightly at 03:17 to ~/das-backups)
#   scripts/prod.sh install-boot   start automatically after a reboot (user crontab @reboot)
#   scripts/prod.sh cli <args>     run `python -m das.cli <args>` with the production environment
#
# Reads ./.env (never sourced as shell, so values may contain spaces or <>). Data: $DAS_PROD_DATA (~/das-prod-data).
# The database is whatever DATABASE_URL names (Supabase); object storage is a local MinIO under the data directory.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENVF="${DAS_ENV_FILE:-$ROOT/.env}"
DATA="${DAS_PROD_DATA:-$HOME/das-prod-data}"
TOOLS="${DAS_TOOLS:-$HOME/.local/share/das-tools}"
export PATH="$TOOLS/mamba/envs/das/bin:$PATH"
CADDY="${CADDY_BIN:-$TOOLS/caddy/caddy}"
PY="$ROOT/backend/.venv/bin/python"
mkdir -p "$DATA"/{redis,nats,minio,caddy,work,logs,run}; chmod 700 "$DATA"

envget() { # KEY [default] - last assignment in the env file, surrounding quotes removed
  local v; v="$(sed -n "s/^$1=//p" "$ENVF" | tail -1)"; v="${v%\"}"; v="${v#\"}"; v="${v%\'}"; v="${v#\'}"
  printf '%s' "${v:-${2:-}}"
}
TS_IP="$(envget TAILSCALE_IP)"; SITE_HOST="$(envget SITE_HOST)"
HTTPS_PORT="$(envget HTTPS_PORT 8443)"; S3_HTTPS_PORT="$(envget S3_HTTPS_PORT 9443)"
CF_TOKEN="$(envget CLOUDFLARE_API_TOKEN)"; TLS_MODE="$(envget TLS_MODE internal)"
S3_AK="$(envget S3_ACCESS_KEY)"; S3_SK="$(envget S3_SECRET_KEY)"
# Optional access from outside Tailscale: an outbound Cloudflare Tunnel (no inbound port is opened) whose application
# hostname sits behind Cloudflare Access. Set up by scripts/public_access.py; active only when both values are present.
TUNNEL_TOKEN="$(envget PUBLIC_TUNNEL_TOKEN)"; MEDIA_HOST="$(envget PUBLIC_MEDIA_HOST)"
TUNNEL_SITE_PORT=47080; TUNNEL_MEDIA_PORT=47090; CLOUDFLARED="${CLOUDFLARED_BIN:-cloudflared}"
PUBLIC=0; [ -n "$TUNNEL_TOKEN" ] && [ -n "$MEDIA_HOST" ] && PUBLIC=1
[ -n "$TS_IP" ] && [ -n "$SITE_HOST" ] && [ -n "$S3_AK" ] && [ -n "$S3_SK" ] || { echo "TAILSCALE_IP, SITE_HOST, S3_ACCESS_KEY and S3_SECRET_KEY must be set in $ENVF"; exit 1; }
case "$TS_IP" in 100.*|fd7a:*) ;; *) echo "TAILSCALE_IP ($TS_IP) is not a Tailscale address - refusing to bind the ingress to it"; exit 1;; esac
port_sfx() { [ "$1" = 443 ] && printf '' || printf ':%s' "$1"; }
REDIS_PORT=46379; NATS_PORT=44222; NATS_MON=48222; MINIO_PORT=49000; API_PORT=48000; WEB_PORT=43000; WORKER_METRICS=49101

# Environment for the application processes (overrides anything of the same name in the env file).
export DAS_ENV_FILE="$ENVF" APP_ENV=production COOKIE_SECURE=true
export APP_BASE_URL="https://$SITE_HOST$(port_sfx "$HTTPS_PORT")"
export S3_PUBLIC_ENDPOINT_URL="https://$SITE_HOST:$S3_HTTPS_PORT" S3_ENDPOINT_URL="http://127.0.0.1:$MINIO_PORT"
if [ "$PUBLIC" = 1 ]; then
  [ "$HTTPS_PORT" = 443 ] || { echo "public access needs HTTPS_PORT=443"; exit 1; }
  export S3_PUBLIC_ENDPOINT_URL="https://$MEDIA_HOST"
fi
export REDIS_URL="redis://127.0.0.1:$REDIS_PORT/0" NATS_URL="nats://127.0.0.1:$NATS_PORT" WORK_DIR="$DATA/work"
export WORKER_METRICS_PORT=$WORKER_METRICS TRANSCODE_THREADS=1 TRANSCODE_MAX_CONCURRENCY=1

NAMES="redis nats minio api worker web caddy"; [ "$PUBLIC" = 1 ] && NAMES="$NAMES cloudflared"
sup() { # name, workdir, command... : run under a restart loop in its own process group
  local name=$1 dir=$2 pidf="$DATA/run/$1.pid"; shift 2
  if [ -f "$pidf" ] && kill -0 "$(cat "$pidf")" 2>/dev/null; then echo "$name already running"; return; fi
  (cd "$dir" && exec setsid nohup bash -c 'trap "kill 0" TERM INT; while :; do "$@" & wait $!; echo "[supervisor] $(date -Is) exited ($?), restarting in 3s"; sleep 3; done' _ "$@" \
     >>"$DATA/logs/$name.log" 2>&1 </dev/null) &
  echo $! >"$pidf"; echo "started $name"
}
stop_one() {
  local pidf="$DATA/run/$1.pid" pid
  [ -f "$pidf" ] || return 0
  pid="$(cat "$pidf")"
  kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
  for _ in $(seq 1 60); do kill -0 -- "-$pid" 2>/dev/null || break; sleep 0.25; done
  kill -KILL -- "-$pid" 2>/dev/null || true
  rm -f "$pidf"; echo "stopped $1"
}

write_configs() {
  cat >"$DATA/run/nats.conf" <<CONF
listen: 127.0.0.1:$NATS_PORT
http: 127.0.0.1:$NATS_MON
jetstream { store_dir: "$DATA/nats", max_memory_store: 64MB, max_file_store: 2GB }
CONF
  local tls="tls internal"
  if [ "$TLS_MODE" = cloudflare ]; then
    [ -n "$CF_TOKEN" ] || { echo "TLS_MODE=cloudflare needs CLOUDFLARE_API_TOKEN in $ENVF"; exit 1; }
    tls=$'tls {\n\t\tdns cloudflare {env.CLOUDFLARE_API_TOKEN}\n\t\tresolvers 1.1.1.1\n\t}'
  fi
  local public_sites=""
  if [ "$PUBLIC" = 1 ]; then
    # Loopback-only listeners for the tunnel. Cloudflare ends TLS and names the visitor in CF-Connecting-IP; nothing
    # but cloudflared on this machine can reach these ports, so those values can be passed on as the client address.
    public_sites="http://:$TUNNEL_SITE_PORT {
	bind 127.0.0.1
	import app
	@api path /api/* /healthz /readyz
	reverse_proxy @api 127.0.0.1:$API_PORT {
		flush_interval -1
		header_up X-Forwarded-For {http.request.header.CF-Connecting-IP}
		header_up X-Forwarded-Proto https
	}
	reverse_proxy 127.0.0.1:$WEB_PORT {
		header_up X-Forwarded-For {http.request.header.CF-Connecting-IP}
		header_up X-Forwarded-Proto https
	}
}
http://:$TUNNEL_MEDIA_PORT {
	bind 127.0.0.1
	# Object storage for the browser. This hostname has no Cloudflare Access gate (media and uploads are cross-site
	# requests that cannot carry its cookie), so only presigned requests and CORS preflights are let through.
	@unsigned {
		not method OPTIONS
		not query X-Amz-Signature=*
	}
	respond @unsigned 403
	reverse_proxy 127.0.0.1:$MINIO_PORT
}"
  fi
  cat >"$DATA/run/Caddyfile" <<CONF
{
	admin off
	auto_https disable_redirects
	default_bind $TS_IP
	storage file_system $DATA/caddy
	skip_install_trust
}
(app) {
	encode zstd gzip
	header {
		Strict-Transport-Security "max-age=31536000"
		X-Content-Type-Options nosniff
		X-Frame-Options DENY
		Referrer-Policy no-referrer
		-Server
	}
	@blocked path /metrics /api/dev/* /api/docs* /api/openapi.json
	respond @blocked 404
}
$SITE_HOST:$HTTPS_PORT {
	$tls
	import app
	@api path /api/* /healthz /readyz
	reverse_proxy @api 127.0.0.1:$API_PORT {
		flush_interval -1
	}
	reverse_proxy 127.0.0.1:$WEB_PORT
}
$SITE_HOST:$S3_HTTPS_PORT {
	$tls
	# Browser <-> object storage for presigned uploads only (SigV4 signs the Host header, so it gets its own port).
	request_body {
		max_size 5GB
	}
	reverse_proxy 127.0.0.1:$MINIO_PORT
}
$public_sites
CONF
}

build_web() {
  local out="$ROOT/frontend/.next/standalone"
  if [ ! -f "$out/server.js" ] || [ -n "$(find "$ROOT/frontend/src" "$ROOT/frontend/package.json" -newer "$out/server.js" -print -quit)" ]; then
    echo "building the web app..."
    (cd "$ROOT/frontend" && { [ -d node_modules ] || npm ci; } && NODE_OPTIONS=--max-old-space-size=1536 npm run build >"$DATA/logs/web-build.log" 2>&1) \
      || { echo "web build failed: see $DATA/logs/web-build.log"; exit 1; }
  fi
  # The standalone server does not include the browser assets: without them every page stays on its loading state.
  rm -rf "$out/.next/static"; cp -r "$ROOT/frontend/.next/static" "$out/.next/static"
  if [ -d "$ROOT/frontend/public" ]; then rm -rf "$out/public"; cp -r "$ROOT/frontend/public" "$out/public"; fi
}

up() {
  write_configs; build_web
  sup redis "$DATA" redis-server --bind 127.0.0.1 --port $REDIS_PORT --dir "$DATA/redis" --maxmemory 64mb --maxmemory-policy allkeys-lru --save "" --appendonly no
  sup nats "$DATA" nats-server -c "$DATA/run/nats.conf"
  sup minio "$DATA" env MINIO_ROOT_USER="$S3_AK" MINIO_ROOT_PASSWORD="$S3_SK" MINIO_BROWSER=off MINIO_API_CORS_ALLOW_ORIGIN="$APP_BASE_URL" \
    minio server "$DATA/minio" --address 127.0.0.1:$MINIO_PORT --quiet
  for _ in $(seq 1 40); do curl -fsS -o /dev/null "http://127.0.0.1:$MINIO_PORT/minio/health/live" 2>/dev/null && break; sleep 0.5; done
  (cd "$ROOT/backend" && "$PY" -m das.cli migrate)
  sup worker "$ROOT/backend" "$PY" -m das.worker
  sup api "$ROOT/backend" "$PY" -m uvicorn das.api.main:app --host 127.0.0.1 --port $API_PORT --proxy-headers --forwarded-allow-ips 127.0.0.1
  sup web "$ROOT/frontend/.next/standalone" env NODE_ENV=production HOSTNAME=127.0.0.1 PORT=$WEB_PORT API_INTERNAL_URL="http://127.0.0.1:$API_PORT" node server.js
  sup caddy "$DATA" env CLOUDFLARE_API_TOKEN="$CF_TOKEN" HOME="$DATA/caddy" "$CADDY" run --config "$DATA/run/Caddyfile" --adapter caddyfile
  if [ "$PUBLIC" = 1 ]; then
    sup cloudflared "$DATA" env TUNNEL_TOKEN="$TUNNEL_TOKEN" "$CLOUDFLARED" tunnel --no-autoupdate --metrics 127.0.0.1:47091 run
    echo; echo "Site: $APP_BASE_URL   (public through Cloudflare Tunnel, behind Cloudflare Access; logs in $DATA/logs)"
  else
    echo; echo "Site: $APP_BASE_URL   (reachable only over Tailscale; logs in $DATA/logs)"
  fi
}

status() {
  for n in $NAMES; do
    pidf="$DATA/run/$n.pid"
    if [ -f "$pidf" ] && kill -0 "$(cat "$pidf")" 2>/dev/null; then echo "$n: up"; else echo "$n: DOWN"; fi
  done
  printf 'api ready: '; curl -fsS -m 5 "http://127.0.0.1:$API_PORT/readyz" 2>/dev/null || echo no; echo
  printf 'https via tailnet address: '
  curl -sk -m 8 -o /dev/null -w '%{http_code}\n' --resolve "$SITE_HOST:$HTTPS_PORT:$TS_IP" "$APP_BASE_URL/login" || true
  echo "listening sockets of this stack:"; ss -tlnH 2>/dev/null | awk '{print $4}' | grep -E ":($HTTPS_PORT|$S3_HTTPS_PORT|$REDIS_PORT|$NATS_PORT|$NATS_MON|$MINIO_PORT|$API_PORT|$WEB_PORT|$WORKER_METRICS)$" | sort | sed 's/^/  /'
}

case "${1:-}" in
  up) up;;
  down) for n in cloudflared caddy web api worker minio nats redis; do stop_one "$n"; done;;
  restart) shift; if [ $# -eq 0 ]; then "$0" down; exec "$0" up; else for n in "$@"; do stop_one "$n"; done; exec "$0" up; fi;;
  status) status;;
  smoke) cd "$ROOT/backend"; [ "$PUBLIC" = 1 ] && export PUBLIC_SMOKE_CLIENT_ID="$(envget PUBLIC_SMOKE_CLIENT_ID)" PUBLIC_SMOKE_CLIENT_SECRET="$(envget PUBLIC_SMOKE_CLIENT_SECRET)" SMOKE_VIA_IP="$TS_IP"
    exec "$PY" "$ROOT/scripts/prod_smoke.py";;
  backup) d="$(realpath -m "${2:?usage: prod.sh backup <dir>}")"; mkdir -p "$d"; chmod 700 "$d"; cd "$ROOT/backend"
    PG_DUMP="$TOOLS/mamba/envs/pg17/bin/pg_dump" exec "$PY" "$ROOT/scripts/prod_backup.py" "$d";;
  install-backup)
    line="17 3 * * * $ROOT/scripts/prod.sh backup $HOME/das-backups >>$DATA/logs/backup.log 2>&1"
    ( crontab -l 2>/dev/null | grep -vF "scripts/prod.sh backup" || true; echo "$line" ) | crontab -
    echo "installed: $line";;
  py) shift; cd "$ROOT/backend"; exec "$PY" "$@";;
  cli) shift; cd "$ROOT/backend"; exec "$PY" -m das.cli "$@";;
  install-boot)
    line="@reboot sleep 20; $ROOT/scripts/prod.sh up >>$DATA/logs/boot.log 2>&1"
    ( crontab -l 2>/dev/null | grep -vF "scripts/prod.sh up" || true; echo "$line" ) | crontab -
    echo "installed: $line";;
  *) echo "usage: $0 up|down|restart [name...]|status|smoke|backup <dir>|install-boot|install-backup|cli <args>"; exit 2;;
esac
