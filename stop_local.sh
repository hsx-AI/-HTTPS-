#!/usr/bin/env bash
# Stop only processes started by start_local.sh for this checkout.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
RUN_DIR="$ROOT/run"

stop_pidfile() {
  local name="$1"
  local file="$RUN_DIR/$name.pid"
  if [[ ! -f "$file" ]]; then
    echo "No $name pid file."
    return 0
  fi
  local pid
  pid="$(cat "$file" 2>/dev/null || true)"
  if [[ -z "${pid}" ]]; then
    rm -f "$file"
    return 0
  fi
  if ! kill -0 "$pid" 2>/dev/null; then
    echo "$name pid $pid not running; removing stale pid file."
    rm -f "$file"
    return 0
  fi
  # Only stop if the process cwd/cmdline looks like this project.
  local cmd
  cmd="$(ps -p "$pid" -o command= 2>/dev/null || true)"
  if [[ "$cmd" != *"$ROOT"* && "$cmd" != *"dashboard_api"* && "$cmd" != *"vite"* && "$cmd" != *"npm run dev"* ]]; then
    echo "Refusing to kill pid $pid (command does not look like this project): $cmd" >&2
    return 1
  fi
  kill "$pid" 2>/dev/null || true
  for _ in 1 2 3 4 5; do
    if ! kill -0 "$pid" 2>/dev/null; then
      break
    fi
    sleep 0.4
  done
  if kill -0 "$pid" 2>/dev/null; then
    kill -TERM "$pid" 2>/dev/null || true
    sleep 0.5
  fi
  if kill -0 "$pid" 2>/dev/null; then
    echo "Warning: $name pid $pid still running after TERM." >&2
  else
    echo "Stopped $name pid $pid"
  fi
  rm -f "$file"
}

mkdir -p "$RUN_DIR"
stop_pidfile web || true
stop_pidfile api || true
echo "Done."
