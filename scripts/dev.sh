#!/usr/bin/env bash
# One-command local development (no Docker needed):
#   scripts/dev.sh up      start backing services, migrate, seed demo data, run API + worker (+ web if installed)
#   scripts/dev.sh down    stop API/worker/web and backing services
#   scripts/dev.sh status
# Logs: dev-data/logs/*.log     App: http://localhost:3000     API docs: http://127.0.0.1:8000/api/docs
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DATA="${DAS_DEV_DATA:-$ROOT/dev-data}"
BIN="${DAS_TOOLS_BIN:-$HOME/.local/share/das-tools/mamba/envs/das/bin}"
export PATH="$BIN:$PATH"
PY="$ROOT/backend/.venv/bin/python"
mkdir -p "$DATA/logs" "$DATA/run"
# generous sign-in limits for local development only (production defaults: 5 per e-mail / 30 per IP per hour)
export RL_LOGIN_PER_EMAIL_PER_HOUR="${RL_LOGIN_PER_EMAIL_PER_HOUR:-200}" RL_LOGIN_PER_IP_PER_HOUR="${RL_LOGIN_PER_IP_PER_HOUR:-2000}"

up_proc() { # name, workdir, command...
  local name=$1 dir=$2 pidf="$DATA/run/$1.pid"; shift 2
  if [ -f "$pidf" ] && kill -0 "$(cat "$pidf")" 2>/dev/null; then echo "$name already running"; return; fi
  (cd "$dir" && exec nohup "$@" >>"$DATA/logs/$name.log" 2>&1 </dev/null) &
  echo $! >"$pidf"
  echo "started $name"
}

case "${1:-}" in
  up)
    "$ROOT/scripts/dev-services.sh" start
    cd "$ROOT/backend"
    "$PY" -m das.cli migrate
    up_proc worker "$ROOT/backend" env WORKER_METRICS_PORT=9101 "$PY" -m das.worker
    up_proc api "$ROOT/backend" "$PY" -m uvicorn das.api.main:app --host 127.0.0.1 --port 8000
    sleep 3
    "$PY" -m das.cli seed-demo
    if [ -d "$ROOT/frontend/node_modules" ]; then
      up_proc web "$ROOT/frontend" env NODE_OPTIONS=--max-old-space-size=1024 API_INTERNAL_URL=http://127.0.0.1:8000 npm run dev -- --hostname 127.0.0.1 --port 3000
    else
      echo "frontend dependencies not installed: run (cd frontend && npm ci) then scripts/dev.sh up again"
    fi
    echo; echo "Open http://localhost:3000  - sign in as owner@demo.test (links appear at http://127.0.0.1:8000/api/dev/mailbox)"
    ;;
  down)
    for n in web api worker; do
      pidf="$DATA/run/$n.pid"
      if [ -f "$pidf" ]; then pkill -TERM -P "$(cat "$pidf")" 2>/dev/null || true; pid="$(cat "$pidf")"; kill "$pid" 2>/dev/null || true
        for _ in $(seq 1 40); do kill -0 "$pid" 2>/dev/null || break; sleep 0.25; done; rm -f "$pidf"; echo "stopped $n"; fi
    done
    "$ROOT/scripts/dev-services.sh" stop
    ;;
  status)
    "$ROOT/scripts/dev-services.sh" status
    for n in api worker web; do
      pidf="$DATA/run/$n.pid"
      if [ -f "$pidf" ] && kill -0 "$(cat "$pidf")" 2>/dev/null; then echo "$n: up"; else echo "$n: down"; fi
    done
    ;;
  *) echo "usage: $0 up|down|status"; exit 2;;
esac
