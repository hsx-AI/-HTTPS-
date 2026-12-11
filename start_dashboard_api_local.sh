#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

mkdir -p "$ROOT/data" "$ROOT/logs" "$ROOT/run"

# Optional local overrides (gitignored under data/).
if [[ -f "$ROOT/data/local.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$ROOT/data/local.env"
  set +a
fi

export DASHBOARD_API_HOST="${DASHBOARD_API_HOST:-127.0.0.1}"
export DASHBOARD_API_PORT="${DASHBOARD_API_PORT:-8787}"

# Choose data root: real data/ copies, else isolated data/demo/, else empty data/.
MODE="${NQD_LOCAL_DATA_MODE:-}"
if [[ -z "$MODE" ]]; then
  if [[ -f "$ROOT/data/ecs_documents.db" || -f "$ROOT/data/cgn_documents.db" ]]; then
    MODE="real"
  elif [[ -f "$ROOT/data/demo/ecs_documents.db" || -f "$ROOT/data/demo/cgn_documents.db" ]]; then
    MODE="demo"
  else
    MODE="empty"
  fi
fi

if [[ "$MODE" == "demo" ]]; then
  DATA_DIR="$ROOT/data/demo"
  echo "[nqd-local] DEMO mode — using $DATA_DIR (fictional data, not business copies)" >&2
else
  DATA_DIR="$ROOT/data"
  if [[ "$MODE" == "empty" ]]; then
    echo "[nqd-local] No business DB copies under data/; API will report empty sources until you migrate or seed demo." >&2
  else
    echo "[nqd-local] Using business/local DB copies under $DATA_DIR" >&2
  fi
fi

# Persistent DB paths under this Git root; never use /tmp or production absolute paths.
export ECS_DB_PATH="${ECS_DB_PATH:-$DATA_DIR/ecs_documents.db}"
export CGN_DB_PATH="${CGN_DB_PATH:-$DATA_DIR/cgn_documents.db}"
export PLAN_CATALOG_PATH="${PLAN_CATALOG_PATH:-$DATA_DIR/quality_plan_catalog.db}"
export PLAN_ACTIVITY_PATH="${PLAN_ACTIVITY_PATH:-$DATA_DIR/quality_plan_activity.db}"
# Local monitor DB/env only — never point at production paths from Mac.
export NQD_INTRANET_DOC_MONITOR_DB="${NQD_INTRANET_DOC_MONITOR_DB:-$DATA_DIR/intranet_document_monitor.db}"
export NQD_INTRANET_DOC_MONITOR_ENV="${NQD_INTRANET_DOC_MONITOR_ENV:-$ROOT/data/nqd-intranet-doc-monitor.env}"

# Refuse accidental production paths.
for var in ECS_DB_PATH CGN_DB_PATH PLAN_CATALOG_PATH PLAN_ACTIVITY_PATH NQD_INTRANET_DOC_MONITOR_DB NQD_INTRANET_DOC_MONITOR_ENV; do
  val="${!var}"
  case "$val" in
    /srv/nuclear-quality-dashboard*|/etc/*)
      echo "Refusing production path in $var=$val" >&2
      exit 1
      ;;
  esac
done

if [[ ! -x "$ROOT/.venv/bin/python" ]]; then
  echo "Missing $ROOT/.venv/bin/python; create the venv and install dashboard_api/requirements.txt first." >&2
  exit 1
fi

echo "[nqd-local] ECS_DB_PATH=$ECS_DB_PATH" >&2
echo "[nqd-local] CGN_DB_PATH=$CGN_DB_PATH" >&2
echo "[nqd-local] PLAN_CATALOG_PATH=$PLAN_CATALOG_PATH" >&2
echo "[nqd-local] admin token configured: $([[ -n "${DASHBOARD_ADMIN_TOKEN:-}" ]] && echo yes || echo NO)" >&2

exec "$ROOT/.venv/bin/python" -m dashboard_api.main
