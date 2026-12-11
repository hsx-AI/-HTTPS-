#!/usr/bin/env bash
# Start local dashboard API + Vite for this Mac checkout only.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"
RUN_DIR="$ROOT/run"
LOG_DIR="$ROOT/logs"
mkdir -p "$RUN_DIR" "$LOG_DIR" "$ROOT/data"

if [[ ! -x "$ROOT/.venv/bin/python" ]]; then
  echo "Missing $ROOT/.venv/bin/python. Create venv and install dashboard_api/requirements.txt first." >&2
  exit 1
fi
if [[ ! -d "$ROOT/nuclear-quality-dashboard/node_modules" ]]; then
  echo "Missing frontend node_modules. Run: cd nuclear-quality-dashboard && npm ci" >&2
  exit 1
fi

NODE_BIN="${NODE_BIN:-$(command -v node || true)}"
NPM_BIN="${NPM_BIN:-$(command -v npm || true)}"
if [[ -z "${NODE_BIN}" || -z "${NPM_BIN}" ]]; then
  echo "Node/npm not found on PATH." >&2
  exit 1
fi

if [[ -f "$ROOT/data/local.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$ROOT/data/local.env"
  set +a
fi

API_PORT="${DASHBOARD_API_PORT:-8787}"
WEB_PORT="${NQD_WEB_PORT:-5173}"
export DASHBOARD_API_HOST="${DASHBOARD_API_HOST:-127.0.0.1}"
export DASHBOARD_API_PORT="$API_PORT"
export NQD_WEB_PORT="$WEB_PORT"
export PATH="$(dirname "$NODE_BIN"):${PATH}"

port_in_use() {
  local port="$1"
  lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1
}

if port_in_use "$API_PORT"; then
  echo "Port $API_PORT already listening. Identify with: lsof -nP -iTCP:$API_PORT -sTCP:LISTEN" >&2
  echo "Refusing to kill other processes. Set DASHBOARD_API_PORT to a free port if needed." >&2
  exit 1
fi
if port_in_use "$WEB_PORT"; then
  echo "Port $WEB_PORT already listening. Identify with: lsof -nP -iTCP:$WEB_PORT -sTCP:LISTEN" >&2
  echo "Refusing to kill other processes. Set NQD_WEB_PORT to a free port if needed." >&2
  exit 1
fi

if [[ -f "$RUN_DIR/api.pid" ]] || [[ -f "$RUN_DIR/web.pid" ]]; then
  echo "PID files already exist under $RUN_DIR. Run ./stop_local.sh first." >&2
  exit 1
fi

if [[ "$API_PORT" != "8787" ]]; then
  echo "Warning: API port is $API_PORT but vite.config.js proxies /api to 127.0.0.1:8787." >&2
  echo "Update nuclear-quality-dashboard/vite.config.js proxy target to match, or use 8787." >&2
fi

MODE="${NQD_LOCAL_DATA_MODE:-}"
if [[ -z "$MODE" ]]; then
  if [[ -f "$ROOT/data/ecs_documents.db" || -f "$ROOT/data/cgn_documents.db" ]]; then
    MODE="real"
  elif [[ -f "$ROOT/data/demo/ecs_documents.db" ]]; then
    MODE="demo"
  else
    MODE="empty"
  fi
fi

# macOS has no setsid(1); detach via Python start_new_session so IDE shells cannot reap us.
"$ROOT/.venv/bin/python" - "$ROOT" "$NPM_BIN" "$WEB_PORT" "$LOG_DIR" "$RUN_DIR" <<'PY'
import os, subprocess, sys
from pathlib import Path
root, npm, web_port, log_dir, run_dir = map(Path, sys.argv[1:])
api_log = open(log_dir / "api.log", "ab", buffering=0)
web_log = open(log_dir / "web.log", "ab", buffering=0)
api = subprocess.Popen(
    [str(root / "start_dashboard_api_local.sh")],
    cwd=str(root),
    stdout=api_log,
    stderr=subprocess.STDOUT,
    stdin=subprocess.DEVNULL,
    start_new_session=True,
    env=os.environ.copy(),
)
(run_dir / "api.pid").write_text(str(api.pid))
web = subprocess.Popen(
    [str(npm), "run", "dev", "--", "--host", "127.0.0.1", "--port", str(web_port)],
    cwd=str(root / "nuclear-quality-dashboard"),
    stdout=web_log,
    stderr=subprocess.STDOUT,
    stdin=subprocess.DEVNULL,
    start_new_session=True,
    env=os.environ.copy(),
)
(run_dir / "web.pid").write_text(str(web.pid))
print(api.pid, web.pid)
PY

API_PID="$(cat "$RUN_DIR/api.pid")"
WEB_PID="$(cat "$RUN_DIR/web.pid")"

for _ in 1 2 3 4 5 6 7 8 9 10 11 12; do
  if port_in_use "$API_PORT" && port_in_use "$WEB_PORT"; then
    break
  fi
  sleep 0.5
done

if ! kill -0 "$API_PID" 2>/dev/null; then
  echo "API failed to stay up. See $LOG_DIR/api.log" >&2
  exit 1
fi
if ! kill -0 "$WEB_PID" 2>/dev/null; then
  echo "Frontend failed to stay up. See $LOG_DIR/web.log" >&2
  exit 1
fi

cat <<EOF
Local dashboard started (mode=$MODE).
  API PID:  $API_PID  log: $LOG_DIR/api.log
  Web PID:  $WEB_PID  log: $LOG_DIR/web.log
  API:  http://127.0.0.1:$API_PORT/api/health
  Web:  http://127.0.0.1:$WEB_PORT/
Stop with: $ROOT/stop_local.sh
EOF
