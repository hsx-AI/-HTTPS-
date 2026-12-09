#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"
# Persistent DB paths under this Git root's data/; never use /tmp.
export DASHBOARD_API_HOST="${DASHBOARD_API_HOST:-127.0.0.1}"
export DASHBOARD_API_PORT="${DASHBOARD_API_PORT:-8787}"
export ECS_DB_PATH="$ROOT/data/ecs_documents.db"
export CGN_DB_PATH="$ROOT/data/cgn_documents.db"
export PLAN_CATALOG_PATH="$ROOT/data/quality_plan_catalog.db"
# Local monitor DB/env only — never point at production paths from Mac.
export NQD_INTRANET_DOC_MONITOR_DB="${NQD_INTRANET_DOC_MONITOR_DB:-$ROOT/data/intranet_document_monitor.db}"
export NQD_INTRANET_DOC_MONITOR_ENV="${NQD_INTRANET_DOC_MONITOR_ENV:-$ROOT/data/nqd-intranet-doc-monitor.env}"
if [[ ! -x "$ROOT/.venv/bin/python" ]]; then
  echo "Missing $ROOT/.venv/bin/python; create the venv and install dashboard_api/requirements.txt first." >&2
  exit 1
fi
exec "$ROOT/.venv/bin/python" -m dashboard_api.main
