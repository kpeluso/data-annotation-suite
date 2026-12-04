#!/usr/bin/env bash
# Start/stop the backing services for local development WITHOUT Docker (user-space binaries).
# Everything binds to 127.0.0.1 and stores data under ./dev-data (git-ignored).
#   scripts/dev-services.sh start|stop|status
# Binaries are looked up in $DAS_TOOLS_BIN (default: a micromamba env, see docs/local-development.md).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DATA="${DAS_DEV_DATA:-$ROOT/dev-data}"
BIN="${DAS_TOOLS_BIN:-$HOME/.local/share/das-tools/mamba/envs/das/bin}"
export PATH="$BIN:$PATH"
PG_PORT=55432; REDIS_PORT=56379; NATS_PORT=54222; NATS_MON=58222; MINIO_PORT=59000; MINIO_CONSOLE=59001
mkdir -p "$DATA"/{pg,redis,nats,minio,logs,run}

up() { # name, pidfile, command...
  local name=$1 pidf="$DATA/run/$1.pid"; shift
  if [ -f "$pidf" ] && kill -0 "$(cat "$pidf")" 2>/dev/null; then echo "$name already running"; return; fi
  nohup "$@" >>"$DATA/logs/$name.log" 2>&1 </dev/null &
  echo $! >"$pidf"; echo "started $name (pid $!)"
}

start() {
  if [ ! -f "$DATA/pg/PG_VERSION" ]; then
    initdb -D "$DATA/pg" -U das --auth=scram-sha-256 --pwfile=<(echo das) >/dev/null
    cat >>"$DATA/pg/postgresql.conf" <<CONF
listen_addresses = '127.0.0.1'
port = $PG_PORT
unix_socket_directories = '$DATA/run'
shared_buffers = 64MB
max_connections = 60
logging_collector = off
CONF
  fi
  pg_ctl -D "$DATA/pg" -l "$DATA/logs/postgres.log" -w start >/dev/null 2>&1 || pg_ctl -D "$DATA/pg" status >/dev/null
  PGPASSWORD=das psql -h 127.0.0.1 -p $PG_PORT -U das -d postgres -tc "select 1 from pg_database where datname='das'" | grep -q 1 \
    || PGPASSWORD=das createdb -h 127.0.0.1 -p $PG_PORT -U das das
  PGPASSWORD=das psql -h 127.0.0.1 -p $PG_PORT -U das -d postgres -tc "select 1 from pg_database where datname='das_test'" | grep -q 1 \
    || PGPASSWORD=das createdb -h 127.0.0.1 -p $PG_PORT -U das das_test
  echo "postgres up on 127.0.0.1:$PG_PORT"
  up redis redis-server --bind 127.0.0.1 --port $REDIS_PORT --dir "$DATA/redis" --maxmemory 64mb --maxmemory-policy allkeys-lru --save "" --appendonly no
  cat >"$DATA/run/nats.conf" <<CONF
listen: 127.0.0.1:$NATS_PORT
http: 127.0.0.1:$NATS_MON
jetstream { store_dir: "$DATA/nats", max_memory_store: 64MB, max_file_store: 1GB }
CONF
  up nats nats-server -c "$DATA/run/nats.conf"
  MINIO_ROOT_USER=das-dev-access MINIO_ROOT_PASSWORD=das-dev-secret-key MINIO_BROWSER_REDIRECT=false \
    up minio minio server "$DATA/minio" --address 127.0.0.1:$MINIO_PORT --console-address 127.0.0.1:$MINIO_CONSOLE --quiet
}

stop() {
  for n in minio nats redis; do
    pidf="$DATA/run/$n.pid"
    if [ -f "$pidf" ]; then kill "$(cat "$pidf")" 2>/dev/null || true; rm -f "$pidf"; echo "stopped $n"; fi
  done
  pg_ctl -D "$DATA/pg" -m fast stop >/dev/null 2>&1 && echo "stopped postgres" || true
}

status() {
  pg_ctl -D "$DATA/pg" status >/dev/null 2>&1 && echo "postgres: up" || echo "postgres: down"
  for n in redis nats minio; do
    pidf="$DATA/run/$n.pid"
    if [ -f "$pidf" ] && kill -0 "$(cat "$pidf")" 2>/dev/null; then echo "$n: up"; else echo "$n: down"; fi
  done
}

case "${1:-}" in start) start;; stop) stop;; status) status;; *) echo "usage: $0 start|stop|status"; exit 2;; esac
