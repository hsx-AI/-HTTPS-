#!/usr/bin/env bash
# Nuclear Quality Dashboard offline update V2 (Ubuntu).
# Usage:
#   sudo bash update-linux-offline-v2.sh --check /path/to/nqd-v2-release-*.tgz
#   sudo bash update-linux-offline-v2.sh --apply /path/to/nqd-v2-release-*.tgz
#
# Keeps existing live directories, ports, systemd unit name, and Nginx site path.
# Does NOT force softlinks for app/dist/venv and does NOT rewrite live systemd/Nginx
# unless templates still match the configured paths (verification only by default).
# Never touches another project's directories. Never requires outbound network.
set -Eeuo pipefail

MODE=''
PACKAGE=''
step='预检'
cutover=0
stage=''
rollback_dir=''
extract_root=''
candidate_venv=''
lock_fd=''
monitor_timer_paused=0
monitor_timer_was_enabled=0

fail() {
  printf '离线部署 V2 失败 [%s]：%s\n' "$step" "$*" >&2
  if (( cutover )); then on_error 1; fi
  exit 1
}

usage() {
  cat <<'EOF'
Usage:
  sudo bash update-linux-offline-v2.sh --check  /path/to/nqd-v2-release-*.tgz
  sudo bash update-linux-offline-v2.sh --apply  /path/to/nqd-v2-release-*.tgz
EOF
}

assert_under_deploy_root() {
  local label=$1 path=$2
  [[ -n ${DEPLOY_ROOT:-} ]] || fail "assert_under_deploy_root: DEPLOY_ROOT unset ($label)"
  local root abs
  root=$(readlink -f "$DEPLOY_ROOT")
  abs=$(readlink -f "$path" 2>/dev/null || true)
  if [[ -z $abs ]]; then
    local parent base
    parent=$(dirname -- "$path")
    base=$(basename -- "$path")
    parent=$(readlink -f "$parent")
    abs="$parent/$base"
  fi
  case $abs in
    "$root"|"$root"/*) ;;
    *) fail "拒绝${label}：路径不在核电 DEPLOY_ROOT($root) 内：$abs" ;;
  esac
}

safe_rm_rf() {
  local path=$1
  assert_under_deploy_root delete "$path"
  [[ $(readlink -f "$path") == $(readlink -f "$DEPLOY_ROOT") ]] && fail "拒绝删除 DEPLOY_ROOT 本身"
  rm -rf "$path"
}

# mktemp -d as root is typically 0700. chown of a nested payload alone cannot let the
# service user traverse extract_root. Only grant access on this release's temp trees;
# never chmod the production 750 DEPLOY_ROOT itself or alter zns groups/sudoers.
grant_service_user_temp_access() {
  local label=$1 path=$2
  local root abs
  assert_under_deploy_root "$label" "$path"
  root=$(readlink -f "$DEPLOY_ROOT")
  abs=$(readlink -f "$path")
  case $abs in
    "$root/releases/.extract-v2-"*|"$root/releases/.candidate-venv-"*) ;;
    *) fail "拒绝调整非本次临时目录权限：$abs" ;;
  esac
  [[ -d $abs ]] || fail "临时目录不存在：$abs"
  chown -R "$DEPLOY_SERVICE_USER:$(id -gn "$DEPLOY_SERVICE_USER")" "$abs"
  # u=rwX,g=rX,o=: dirs become 750-style (X=>x on dirs), files owner-readable; no world access.
  # Avoid find -exec here so grant stays reliable under restricted environments.
  chmod -R u=rwX,g=rX,o= "$abs"
}

# Capture a command's real exit status under set -Eeuo pipefail + ERR trap.
# Non-zero status inside if/else does not trip ERR; never use set +e / ! inversion here.
run_capture_rc() {
  "$@"
}

# Formal frontend publish modes for Nginx: directories 755, files 644.
# Only the live web/dist tree — never DEPLOY_ROOT (750), data/, venv, or temp extract trees.
# Rollback restores backup modes via cp/mv and must not call this.
normalize_live_web_dist_modes() {
  local dest=$1
  local root abs
  assert_under_deploy_root live-web-dist-modes "$dest"
  root=$(readlink -f "$DEPLOY_ROOT")
  abs=$(readlink -f "$dest")
  case $abs in
    "$root/web/dist"|"$root/web/dist"/*) ;;
    *) fail "拒绝调整非正式前端 dist 权限：$abs" ;;
  esac
  [[ -d $abs ]] || fail "正式前端目录不存在：$abs"
  "$DEPLOY_PYTHON" - "$abs" <<'PY'
import os
import sys
from pathlib import Path

root = Path(sys.argv[1])
for dirpath, _dirnames, filenames in os.walk(root):
    os.chmod(dirpath, 0o755)
    for name in filenames:
        path = Path(dirpath) / name
        if path.is_symlink():
            continue
        os.chmod(path, 0o644)
print('live web/dist modes normalized to dirs=755 files=644')
PY
}

# Publish staged dist into the stable live path. Temp extract may be 750/640 after grant;
# never let those private modes ride in via rsync -a alone (Nginx then gets EACCES).
publish_live_web_dist() {
  local src=$1
  local dest=$DEPLOY_ROOT/web/dist
  assert_under_deploy_root publish-web-dist "$dest"
  [[ -d $src ]] || fail "发布包缺少前端目录：$src"
  # Prefer rsync --chmod=D755,F644 (Ubuntu rsync 3.x). Always normalize afterwards so
  # dist root, nested dirs, index.html, JS/CSS/fonts are correct even if --chmod is ignored.
  if rsync -a --delete --chmod=D755,F644 "$src/" "$dest/"; then
    :
  else
    rsync -a --delete "$src/" "$dest/"
  fi
  normalize_live_web_dist_modes "$dest"
  chown -R "$DEPLOY_SERVICE_USER:$(id -gn "$DEPLOY_SERVICE_USER")" "$dest"
  chmod 755 "$dest"
}

# Fetch homepage and every local static ref (relative script/link). Fail if any asset is unreadable.
verify_live_web_static() {
  local base=$1
  "$DEPLOY_PYTHON" - "$base" <<'PY'
import re
import sys
import urllib.error
import urllib.request
from urllib.parse import urljoin, urlparse

base = sys.argv[1].rstrip('/') + '/'
try:
    with urllib.request.urlopen(base, timeout=10) as resp:
        status = getattr(resp, 'status', None) or resp.getcode()
        html = resp.read().decode('utf-8', 'replace')
except urllib.error.URLError as exc:
    raise SystemExit(f'homepage fetch failed: {exc}') from exc
if status != 200:
    raise SystemExit(f'homepage HTTP {status}')
if not re.search(r'''id=["']app["']''', html):
    raise SystemExit('homepage missing id="app"')

refs: list[str] = []
for match in re.finditer(r'''\b(?:src|href)=["']([^"']+)["']''', html, flags=re.I):
    ref = match.group(1).strip()
    if not ref or ref.startswith('#') or ref.startswith('data:'):
        continue
    parsed = urlparse(ref)
    if parsed.scheme in ('http', 'https') or ref.startswith('//'):
        # Absolute remote URL — skip; only enforce packaged local assets.
        continue
    refs.append(ref)

# Deduplicate while preserving order.
seen: set[str] = set()
local_refs: list[str] = []
for ref in refs:
    if ref in seen:
        continue
    seen.add(ref)
    local_refs.append(ref)

if not local_refs:
    raise SystemExit('homepage has no local static asset references to verify')

for ref in local_refs:
    url = urljoin(base, ref)
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            code = getattr(resp, 'status', None) or resp.getcode()
            body = resp.read(64)
    except urllib.error.HTTPError as exc:
        raise SystemExit(f'static asset HTTP {exc.code}: {url}') from exc
    except urllib.error.URLError as exc:
        raise SystemExit(f'static asset fetch failed: {url}: {exc}') from exc
    if code != 200:
        raise SystemExit(f'static asset HTTP {code}: {url}')
    if not body:
        raise SystemExit(f'static asset empty: {url}')

print(f'web static OK homepage+{len(local_refs)} assets')
PY
}

validate_deps_compare_json() {
  local path=$1 expected=$2
  [[ -s $path ]] || fail "依赖对比 JSON 为空或不存在：$path"
  "$DEPLOY_PYTHON" - "$path" "$expected" <<'PY'
import json, pathlib, sys
path = pathlib.Path(sys.argv[1])
expected = sys.argv[2]
try:
    raw = path.read_text(encoding='utf-8')
except OSError as exc:
    raise SystemExit(f'cannot read deps compare json: {exc}') from exc
if not raw.strip():
    raise SystemExit('deps compare json is empty')
try:
    data = json.loads(raw)
except json.JSONDecodeError as exc:
    raise SystemExit(f'deps compare json is corrupt: {exc}') from exc
if not isinstance(data, dict):
    raise SystemExit('deps compare json must be an object')
if 'satisfied' not in data or 'missing' not in data:
    raise SystemExit('deps compare json missing satisfied/missing')
if not isinstance(data['missing'], list):
    raise SystemExit('deps compare missing must be a list')
satisfied = data['satisfied']
if not isinstance(satisfied, bool):
    raise SystemExit('deps compare satisfied must be boolean')
if expected == 'satisfied':
    if satisfied is not True:
        raise SystemExit('deps compare exit 0 but satisfied is not true')
    if data['missing']:
        raise SystemExit('deps compare exit 0 but missing is not empty')
elif expected == 'missing':
    if satisfied is not False:
        raise SystemExit('deps compare exit 2 but satisfied is not false')
    if not data['missing']:
        raise SystemExit('deps compare exit 2 but missing list is empty')
else:
    raise SystemExit(f'unknown expected mode: {expected}')
print('deps-compare json OK')
PY
}

restore_tree() {
  local live=$1 backup=$2
  assert_under_deploy_root restore-live "$live"
  assert_under_deploy_root restore-backup "$backup"
  if [[ -e $backup || -L $backup ]]; then
    safe_rm_rf "$live"
    mv "$backup" "$live"
  fi
}

cleanup_temps() {
  if [[ -n ${extract_root:-} && -d ${extract_root:-} ]]; then
    safe_rm_rf "$extract_root"
  fi
  if [[ -n ${candidate_venv:-} && -d ${candidate_venv:-} ]]; then
    safe_rm_rf "$candidate_venv"
  fi
}
pause_intranet_doc_monitor() {
  # Stop timer first so no new oneshot starts during backup/migrate/cutover.
  monitor_timer_paused=0
  monitor_timer_was_enabled=0
  if systemctl cat nqd-intranet-doc-monitor.timer >/dev/null 2>&1; then
    if systemctl is-enabled --quiet nqd-intranet-doc-monitor.timer 2>/dev/null; then
      monitor_timer_was_enabled=1
    fi
    systemctl stop nqd-intranet-doc-monitor.timer >/dev/null 2>&1 || true
    systemctl stop nqd-intranet-doc-monitor.service >/dev/null 2>&1 || true
    monitor_timer_paused=1
    printf '已暂停 nqd-intranet-doc-monitor.timer/service，避免升级期间与采集重叠。\n'
  fi
}

restore_intranet_doc_monitor_timer() {
  # After failed cutover: restore prior enablement. Do not invent a new enable if it was off.
  if [[ ${monitor_timer_paused:-0} -ne 1 ]]; then
    return 0
  fi
  if [[ ${monitor_timer_was_enabled:-0} -eq 1 ]]; then
    systemctl enable nqd-intranet-doc-monitor.timer >/dev/null 2>&1 || true
    systemctl start nqd-intranet-doc-monitor.timer >/dev/null 2>&1 || true
    printf '已按升级前状态恢复 nqd-intranet-doc-monitor.timer（enabled）。\n' >&2
  else
    systemctl disable --now nqd-intranet-doc-monitor.timer >/dev/null 2>&1 || true
    printf '升级前 timer 未启用；失败后保持 disabled。\n' >&2
  fi
}

on_error() {
  local code=${1:-$?}
  trap - ERR
  set +e
  printf '离线部署 V2 失败 [%s]，退出码 %s。\n' "$step" "$code" >&2
  if (( cutover )); then
    printf '正在恢复上一版程序与前端（代码回滚）。数据库不会自动回滚。\n' >&2
    if [[ -n ${rollback_dir:-} ]]; then
      [[ -d $rollback_dir/dashboard_api ]] && restore_tree "$DEPLOY_ROOT/app/dashboard_api" "$rollback_dir/dashboard_api"
      [[ -d $rollback_dir/dist ]] && restore_tree "$DEPLOY_ROOT/web/dist" "$rollback_dir/dist"
      if [[ -d $rollback_dir/venv ]]; then
        restore_tree "$DEPLOY_ROOT/venv" "$rollback_dir/venv"
      fi
      systemctl restart "$DEPLOY_SERVICE" || true
    fi
    restore_intranet_doc_monitor_timer
    printf '数据库如需恢复：先 systemctl stop %s，再从 %s/backups 选用升级前快照覆盖对应库，确认属主后 systemctl start。代码恢复不等于数据库已恢复。\n' \
      "${DEPLOY_SERVICE:-服务}" "${DEPLOY_ROOT:-/srv/nuclear-quality-dashboard}" >&2
    printf '内网文档监控：timer/service 已按升级前启用状态尝试恢复；凭据文件 /etc/nqd-intranet-doc-monitor.env 不会被部署覆盖。\n' >&2
  fi
  cleanup_temps
  exit "$code"
}
trap on_error ERR

while [[ $# -gt 0 ]]; do
  case "$1" in
    --check|--apply) MODE=${1#--}; shift ;;
    -h|--help) usage; exit 0 ;;
    *)
      if [[ -z $PACKAGE ]]; then PACKAGE=$1; shift; else fail "多余参数：$1"; fi
      ;;
  esac
done

[[ $MODE == check || $MODE == apply ]] || { usage; fail '必须指定 --check 或 --apply'; }
[[ -n $PACKAGE ]] || fail '请传入发布包路径'
[[ $EUID -eq 0 ]] || fail '请用 sudo 运行'
[[ $(uname -s) == Linux ]] || fail '仅在 Linux 上运行'

PACKAGE=$(readlink -f "$PACKAGE")
[[ -f $PACKAGE ]] || fail "发布包不存在：$PACKAGE"
case $PACKAGE in
  */data/*|*/data.tgz|*/data.tar.gz) fail '禁止用 data 压缩包覆盖线上数据' ;;
esac

config=${NQD_DEPLOY_CONFIG:-/etc/nuclear-quality-dashboard-deploy.conf}
[[ -f $config ]] || fail "缺少部署配置 $config（与原入口共用，勿盲目覆盖）"
[[ $(stat -c %u "$config") == 0 ]] || fail '部署配置必须由 root 持有'
# shellcheck disable=SC1090
source "$config"
for key in DEPLOY_ROOT DEPLOY_SERVICE_USER DEPLOY_SERVICE DEPLOY_PYTHON DEPLOY_ENV_FILE DEPLOY_SERVICE_FILE DEPLOY_NGINX_FILE DEPLOY_API_URL DEPLOY_WEB_URL; do
  [[ -n ${!key:-} ]] || fail "部署配置缺少 $key"
done
[[ $DEPLOY_ROOT == /* && $DEPLOY_PYTHON == /* && $DEPLOY_ENV_FILE == /* ]] || fail '部署路径必须是绝对路径'

# Positive identity for this board only (not a foreign-name blocklist).
[[ $DEPLOY_ROOT == /srv/nuclear-quality-dashboard ]] || fail "DEPLOY_ROOT 必须是 /srv/nuclear-quality-dashboard，拒绝：$DEPLOY_ROOT"
[[ $DEPLOY_SERVICE == nuclear-quality-dashboard-api || $DEPLOY_SERVICE == nuclear-quality-dashboard-api.service ]] || \
  fail "DEPLOY_SERVICE 必须是核电 API 服务名，拒绝：$DEPLOY_SERVICE"

for command in tar systemctl nginx curl "$DEPLOY_PYTHON" runuser flock rsync; do
  command -v "$command" >/dev/null || fail "缺少命令：$command"
done
id "$DEPLOY_SERVICE_USER" >/dev/null || fail "服务用户不存在：$DEPLOY_SERVICE_USER"
[[ -f $DEPLOY_ENV_FILE ]] || fail "服务环境文件不存在：$DEPLOY_ENV_FILE"
for live in "$DEPLOY_ROOT/app/dashboard_api" "$DEPLOY_ROOT/web/dist" "$DEPLOY_ROOT/venv" "$DEPLOY_SERVICE_FILE" "$DEPLOY_NGINX_FILE"; do
  [[ -e $live || -L $live ]] || fail "现有部署路径不存在：$live；V2 用于从已运行版本升级"
done

# Refuse operating on symlink-forced layouts only as a warning; still allow if already present from V1.
for live in "$DEPLOY_ROOT/app/dashboard_api" "$DEPLOY_ROOT/web/dist" "$DEPLOY_ROOT/venv"; do
  if [[ -L $live ]]; then
    printf '注意：%s 当前是软链（可能来自旧离线入口）。V2 将在 apply 时恢复为真实目录内容，不再依赖软链。\n' "$live"
  fi
done

install -d -m 755 "$DEPLOY_ROOT/releases" "$DEPLOY_ROOT/backups" "$DEPLOY_ROOT/deploy-inbox"
lock_file="$DEPLOY_ROOT/deploy-v2.lock"
exec 9>"$lock_file"
if ! flock -n 9; then
  fail "部署锁被占用：$lock_file（防止并发发布）"
fi

LIB_HINT=''
step='解压发布包'
extract_root=$(mktemp -d "$DEPLOY_ROOT/releases/.extract-v2-XXXXXX")
tar -xzf "$PACKAGE" -C "$extract_root"
payload=''
if [[ -f $extract_root/META.json ]]; then
  payload=$extract_root
else
  mapfile -t top_dirs < <(find "$extract_root" -mindepth 1 -maxdepth 1 -type d)
  if [[ ${#top_dirs[@]} -eq 1 && -f ${top_dirs[0]}/META.json ]]; then
    payload=${top_dirs[0]}
  fi
fi
[[ -n $payload ]] || fail '发布包缺少 META.json；请使用 deploy-nqd-v2 生成的版本化包'
[[ -f $payload/deploy/nqd_offline_v2_lib.py ]] || fail '发布包缺少 deploy/nqd_offline_v2_lib.py'
LIB="$payload/deploy/nqd_offline_v2_lib.py"
# Allow nuclear-dashboard to traverse extract_root (mktemp 0700) and read package contents.
grant_service_user_temp_access extract-temp "$extract_root"

step='校验发布包完整性'
"$DEPLOY_PYTHON" "$LIB" verify-stage "$payload"
"$DEPLOY_PYTHON" "$LIB" verify-archive "$PACKAGE" "$(basename "$payload")"

meta_py=$("$DEPLOY_PYTHON" - <<PY
import json
meta=json.load(open("$payload/META.json",encoding="utf-8"))
print(meta.get("commit",""))
print(meta.get("revision",""))
print(meta.get("python_target",""))
print(meta.get("schema_version","v2"))
PY
)
mapfile -t meta_fields <<< "$meta_py"
COMMIT=${meta_fields[0]:-}
REVISION=${meta_fields[1]:-unknown}
PYTHON_TARGET=${meta_fields[2]:-}
[[ -n $COMMIT ]] || fail 'META.json 缺少 commit'
server_py=$("$DEPLOY_PYTHON" -c 'import sys; print("%d.%d" % sys.version_info[:2])')
server_py_full=$("$DEPLOY_PYTHON" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])')
[[ $server_py == 3.12 ]] || fail "服务器 Python 为 $server_py_full，离线包需按 3.12 准备"
if [[ -n $PYTHON_TARGET && $PYTHON_TARGET != 3.12* ]]; then
  fail "包目标 Python 为 $PYTHON_TARGET，与服务器 $server_py_full 不兼容"
fi

# Verify packaged service/nginx templates still match live paths; do not install them in V2.
grep -Fq "WorkingDirectory=$DEPLOY_ROOT/app" "$payload/deploy/nuclear-quality-dashboard-api.service" || fail '包内 systemd WorkingDirectory 与 DEPLOY_ROOT 不一致'
grep -Fq "ExecStart=$DEPLOY_ROOT/venv/bin/uvicorn" "$payload/deploy/nuclear-quality-dashboard-api.service" || fail '包内 systemd venv 路径与 DEPLOY_ROOT 不一致'
grep -Fq "User=$DEPLOY_SERVICE_USER" "$payload/deploy/nuclear-quality-dashboard-api.service" || fail '包内 systemd 用户与配置不一致'
grep -Fq "EnvironmentFile=$DEPLOY_ENV_FILE" "$payload/deploy/nuclear-quality-dashboard-api.service" || fail '包内 systemd EnvironmentFile 与配置不一致'
[[ -f $payload/deploy/nqd-intranet-doc-monitor.service ]] || fail '发布包缺少 nqd-intranet-doc-monitor.service'
[[ -f $payload/deploy/nqd-intranet-doc-monitor.timer ]] || fail '发布包缺少 nqd-intranet-doc-monitor.timer'
[[ -f $payload/deploy/install-nqd-intranet-doc-monitor-units.sh ]] || fail '发布包缺少 install-nqd-intranet-doc-monitor-units.sh'
[[ -f $payload/dashboard_api/intranet_doc_monitor/__main__.py ]] || fail '发布包缺少 intranet_doc_monitor 采集模块'
grep -Fq 'Type=oneshot' "$payload/deploy/nqd-intranet-doc-monitor.service" || fail '内网文档监控 service 应为 oneshot'
grep -Fq 'OnCalendar=' "$payload/deploy/nqd-intranet-doc-monitor.timer" || fail '内网文档监控 timer 缺少 OnCalendar'
grep -Fq "root $DEPLOY_ROOT/web/dist;" "$payload/deploy/nuclear-quality-dashboard.nginx.conf" || fail '包内 Nginx root 与 DEPLOY_ROOT 不一致'
# Live unit/site must still point at the stable paths (V2 will not rewrite them).
grep -Fq "WorkingDirectory=$DEPLOY_ROOT/app" "$DEPLOY_SERVICE_FILE" || fail '线上 systemd WorkingDirectory 已偏离稳定路径，停止以免破坏现网'
grep -Fq "ExecStart=$DEPLOY_ROOT/venv/bin/uvicorn" "$DEPLOY_SERVICE_FILE" || fail '线上 systemd ExecStart 已偏离稳定 venv 路径'
grep -Fq "root $DEPLOY_ROOT/web/dist;" "$DEPLOY_NGINX_FILE" || fail '线上 Nginx root 已偏离稳定前端路径'

step='解析业务库路径（不打印环境文件全文）'
db_json=$("$DEPLOY_PYTHON" "$LIB" resolve-dbs "$DEPLOY_ENV_FILE" "$DEPLOY_ROOT")
ECS_DB_PATH=$("$DEPLOY_PYTHON" -c 'import json,sys; print(json.load(sys.stdin)["ECS_DB_PATH"])' <<<"$db_json")
CGN_DB_PATH=$("$DEPLOY_PYTHON" -c 'import json,sys; print(json.load(sys.stdin)["CGN_DB_PATH"])' <<<"$db_json")
PLAN_CATALOG_PATH=$("$DEPLOY_PYTHON" -c 'import json,sys; print(json.load(sys.stdin)["PLAN_CATALOG_PATH"])' <<<"$db_json")
PLAN_ACTIVITY_PATH=$("$DEPLOY_PYTHON" -c 'import json,sys; print(json.load(sys.stdin)["PLAN_ACTIVITY_PATH"])' <<<"$db_json")
INTRANET_DOC_MONITOR_DB=$("$DEPLOY_PYTHON" -c 'import json,sys; print(json.load(sys.stdin)["NQD_INTRANET_DOC_MONITOR_DB"])' <<<"$db_json")
PLAN_FROM_ENV=$("$DEPLOY_PYTHON" -c 'import json,sys; print(json.load(sys.stdin)["PLAN_CATALOG_PATH_FROM_ENV"])' <<<"$db_json")
# Protect all business DB basenames under data/.
for db in "$ECS_DB_PATH" "$CGN_DB_PATH" "$PLAN_CATALOG_PATH" "$PLAN_ACTIVITY_PATH" "$INTRANET_DOC_MONITOR_DB"; do
  case $db in
    "$DEPLOY_ROOT"/data/*) ;;
    *) printf '警告：业务库不在 %s/data 下：%s\n' "$DEPLOY_ROOT" "$db" >&2 ;;
  esac
done

step='检查磁盘与权限'
avail_kb=$(df -Pk "$DEPLOY_ROOT" | awk 'NR==2{print $4}')
pkg_kb=$(( $(stat -c %s "$PACKAGE") / 1024 + 1 ))
need_kb=$(( pkg_kb * 4 + 1024 * 200 ))
[[ $avail_kb -gt $need_kb ]] || fail "磁盘不足：可用 ${avail_kb}KB，预估需要 ${need_kb}KB"
[[ -w $DEPLOY_ROOT/app && -w $DEPLOY_ROOT/web && -w $DEPLOY_ROOT/backups ]] || fail '部署根目录权限不足'

step='依赖对比'
live_pip=$("$DEPLOY_ROOT/venv/bin/python" -m pip list --format=freeze)
printf '%s\n' "$live_pip" >"$payload/.live-pip-freeze.txt"
deps_compare_json=$payload/.deps-compare.json
cmp_rc=0
# if/else keeps exit 2 from tripping ERR under set -E; disabling errexit alone does NOT.
if run_capture_rc "$DEPLOY_PYTHON" "$LIB" compare-reqs \
  "$payload/dashboard_api/requirements.txt" \
  "$payload/.live-pip-freeze.txt" >"$deps_compare_json"
then
  cmp_rc=0
else
  cmp_rc=$?
fi
deps_ok=0
venv_action='reuse'
candidate_venv=''
case $cmp_rc in
  0)
    validate_deps_compare_json "$deps_compare_json" satisfied
    deps_ok=1
    venv_action='reuse'
    printf '依赖对比：满足（退出码 0），复用正式 venv。\n'
    ;;
  2)
    validate_deps_compare_json "$deps_compare_json" missing
    deps_ok=0
    venv_action='rebuild'
    printf '依赖对比：缺依赖（退出码 2），进入隔离候选环境准备。\n'
    ;;
  *)
    printf '依赖对比失败（退出码 %s）；保留原始退出码，不把该失败断言成缺兼容 wheel。请检查 requirements 与对比输出。\n' "$cmp_rc" >&2
    on_error "$cmp_rc"
    ;;
esac
if [[ $deps_ok -eq 0 ]]; then
  step='准备隔离候选虚拟环境（不切换正式 venv）'
  candidate_venv=$(mktemp -d "$DEPLOY_ROOT/releases/.candidate-venv-XXXXXX")
  grant_service_user_temp_access candidate-venv "$candidate_venv"
  # Payload may have gained root-owned compare artifacts; refresh extract tree access only.
  grant_service_user_temp_access extract-temp "$extract_root"
  runuser -u "$DEPLOY_SERVICE_USER" -- "$DEPLOY_PYTHON" -m venv "$candidate_venv"
  runuser -u "$DEPLOY_SERVICE_USER" -- "$candidate_venv/bin/python" -m pip install --no-index --find-links="$payload/python-wheels" -r "$payload/dashboard_api/requirements.txt"
  runuser -u "$DEPLOY_SERVICE_USER" -- "$candidate_venv/bin/python" -m pip check
  runuser -u "$DEPLOY_SERVICE_USER" -- env PYTHONPATH="$payload" "$candidate_venv/bin/python" -c 'import pdfplumber; import Crypto; import requests; from dashboard_api.main import app; from dashboard_api.intranet_doc_monitor import get_overview_section'
else
  step='复用现有虚拟环境并做导入探活'
  runuser -u "$DEPLOY_SERVICE_USER" -- env PYTHONPATH="$payload" "$DEPLOY_ROOT/venv/bin/python" -c 'import pdfplumber; import Crypto; import requests; from dashboard_api.main import app; from dashboard_api.intranet_doc_monitor import get_overview_section'
fi

step='迁移条件预检（只读，不执行迁移）'
# Refresh temp-tree access for root-written artifacts; do not chmod live app/dist/venv.
grant_service_user_temp_access extract-temp "$extract_root"
runuser -u "$DEPLOY_SERVICE_USER" -- env -i PATH=/usr/bin:/bin \
  PYTHONPATH="$payload" PLAN_CATALOG_PATH="$PLAN_CATALOG_PATH" PLAN_ACTIVITY_PATH="$PLAN_ACTIVITY_PATH" \
  ECS_DB_PATH="$ECS_DB_PATH" CGN_DB_PATH="$CGN_DB_PATH" \
  NQD_INTRANET_DOC_MONITOR_DB="$INTRANET_DOC_MONITOR_DB" \
  "$DEPLOY_PYTHON" -m dashboard_api.migrations --plan "$PLAN_CATALOG_PATH" >"$payload/.migration-plan.json"

check_report="$DEPLOY_ROOT/deploy-inbox/last-check-report.json"
"$DEPLOY_PYTHON" - "$check_report" "$payload/.deps-compare.json" "$payload/.migration-plan.json" \
  "$MODE" "$PACKAGE" "$COMMIT" "$REVISION" "$server_py_full" "$venv_action" \
  "$PLAN_CATALOG_PATH" "$PLAN_FROM_ENV" "$ECS_DB_PATH" "$CGN_DB_PATH" "$DEPLOY_ROOT" \
  "$INTRANET_DOC_MONITOR_DB" <<'PY'
import json, pathlib, sys
report_path = pathlib.Path(sys.argv[1])
deps = json.loads(pathlib.Path(sys.argv[2]).read_text(encoding='utf-8'))
migration_plan = json.loads(pathlib.Path(sys.argv[3]).read_text(encoding='utf-8'))
deploy_root = pathlib.Path(sys.argv[14])
payload = {
  'mode': sys.argv[4],
  'package': sys.argv[5],
  'commit': sys.argv[6],
  'revision': sys.argv[7],
  'server_python': sys.argv[8],
  'venv_action': sys.argv[9],
  'plan_catalog_path': sys.argv[10],
  'plan_catalog_from_env': sys.argv[11] == 'True',
  'ecs_db_path': sys.argv[12],
  'cgn_db_path': sys.argv[13],
  'intranet_doc_monitor_db': sys.argv[15],
  'deps_compare': deps,
  'migration_plan': migration_plan,
  'live_paths_are_symlinks': {
    'dashboard_api': (deploy_root / 'app' / 'dashboard_api').is_symlink(),
    'dist': (deploy_root / 'web' / 'dist').is_symlink(),
    'venv': (deploy_root / 'venv').is_symlink(),
  },
  'notes': [
    '--check does not update live app/dist/venv, does not migrate DBs, does not restart services, does not enable timers.',
    'Code rollback is separate from database restore.',
    'Intranet monitor credentials in /etc/nqd-intranet-doc-monitor.env are never overwritten by deploy.',
  ],
}
report_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
print(json.dumps(payload, ensure_ascii=False, indent=2))
PY
if [[ $MODE == check ]]; then
  step='检查完成'
  printf 'CHECK OK commit=%s revision=%s venv_action=%s report=%s\n' "$COMMIT" "$REVISION" "$venv_action" "$check_report"
  cleanup_temps
  exit 0
fi

# ---- apply ----
step='安置版本化发布目录'
release_id=$(date +%Y%m%d-%H%M%S)-$REVISION
stage="$DEPLOY_ROOT/releases/$release_id"
[[ ! -e $stage ]] || fail "发布目录已存在：$stage"
mkdir -m 755 "$stage"
shopt -s dotglob nullglob
mv "$payload"/* "$stage"/
shopt -u dotglob nullglob
# Keep candidate venv path if created under extract; recreate marker from stage.
payload=$stage
cleanup_extract_only() {
  if [[ -n ${extract_root:-} && -d ${extract_root:-} ]]; then
    safe_rm_rf "$extract_root"
    extract_root=''
  fi
}
cleanup_extract_only
if [[ -e $stage/data ]]; then
  safe_rm_rf "$stage/data"
  printf '已丢弃发布包中的 data/，线上业务库不受影响。\n'
fi

# Protect explicit business filenames under DEPLOY_ROOT/data from accidental deletion.
protect_data() {
  local data_dir="$DEPLOY_ROOT/data"
  [[ -d $data_dir ]] || return 0
  local f
  for f in ecs_documents.db cgn_documents.db quality_plan_catalog.db \
           quality_plan_activity.db \
           intranet_document_monitor.db \
           ecs_documents.db-wal ecs_documents.db-shm \
           cgn_documents.db-wal cgn_documents.db-shm \
           quality_plan_catalog.db-wal quality_plan_catalog.db-shm \
           quality_plan_activity.db-wal quality_plan_activity.db-shm \
           intranet_document_monitor.db-wal intranet_document_monitor.db-shm \
           sync_status.json; do
    [[ -e $data_dir/$f ]] || continue
    chmod u+w "$data_dir/$f" 2>/dev/null || true
  done
}
protect_data

step='备份正式程序与前端'
rollback_dir="$DEPLOY_ROOT/releases/previous-v2-$release_id"
mkdir -m 700 "$rollback_dir"
# Copy-out backups first (safe if live paths are dirs or symlinks).
if [[ -L $DEPLOY_ROOT/app/dashboard_api ]]; then
  cp -a "$DEPLOY_ROOT/app/dashboard_api/" "$rollback_dir/dashboard_api"
else
  cp -a "$DEPLOY_ROOT/app/dashboard_api" "$rollback_dir/dashboard_api"
fi
if [[ -L $DEPLOY_ROOT/web/dist ]]; then
  cp -a "$DEPLOY_ROOT/web/dist/" "$rollback_dir/dist"
else
  cp -a "$DEPLOY_ROOT/web/dist" "$rollback_dir/dist"
fi
venv_backed_up=0
if [[ $venv_action == rebuild ]]; then
  if [[ -L $DEPLOY_ROOT/venv ]]; then
    cp -a "$DEPLOY_ROOT/venv/" "$rollback_dir/venv"
  else
    cp -a "$DEPLOY_ROOT/venv" "$rollback_dir/venv"
  fi
  venv_backed_up=1
fi

step='备份业务数据库（SQLite backup API，处理 WAL）'
stamp=$(date +%Y%m%d-%H%M%S)
backup_dir="$DEPLOY_ROOT/backups/pre-apply-$stamp-$REVISION"
mkdir -m 700 "$backup_dir"
for db in "$ECS_DB_PATH" "$CGN_DB_PATH" "$PLAN_CATALOG_PATH" "$PLAN_ACTIVITY_PATH" "$INTRANET_DOC_MONITOR_DB"; do
  if [[ -f $db ]]; then
    base=$(basename "$db")
    "$DEPLOY_PYTHON" "$stage/deploy/nqd_offline_v2_lib.py" backup-sqlite "$db" "$backup_dir/$base"
  fi
done
chown -R "$DEPLOY_SERVICE_USER:$(id -gn "$DEPLOY_SERVICE_USER")" "$DEPLOY_ROOT/backups"

step='暂停内网文档监控定时采集（避免与备份/迁移/切换重叠）'
pause_intranet_doc_monitor

step='停止服务并切换程序（原地更新稳定路径，不改 API/Nginx 单元文件）'
cutover=1
systemctl stop "$DEPLOY_SERVICE"

# Replace symlink with real directory if needed, then rsync content.
materialize_dir() {
  local live=$1
  assert_under_deploy_root materialize "$live"
  if [[ -L $live ]]; then
    local tmp=${live}.v2-materialize
    assert_under_deploy_root materialize-tmp "$tmp"
    safe_rm_rf "$tmp"
    mkdir -p "$tmp"
    cp -a "$live/." "$tmp/" 2>/dev/null || true
    unlink "$live"
    mv "$tmp" "$live"
  fi
  mkdir -p "$live"
}

materialize_dir "$DEPLOY_ROOT/app/dashboard_api"
materialize_dir "$DEPLOY_ROOT/web/dist"
rsync -a --delete --exclude '__pycache__' "$stage/dashboard_api/" "$DEPLOY_ROOT/app/dashboard_api/"
step='发布前端静态资源（dist 目录 755 / 文件 644，保留服务用户属主）'
publish_live_web_dist "$stage/nuclear-quality-dashboard/dist"

if [[ $venv_action == rebuild ]]; then
  step='重建正式虚拟环境到稳定路径'
  materialize_dir "$DEPLOY_ROOT/venv"
  # Recreate at the exact stable path so shebangs match systemd ExecStart.
  safe_rm_rf "$DEPLOY_ROOT/venv"
  runuser -u "$DEPLOY_SERVICE_USER" -- "$DEPLOY_PYTHON" -m venv "$DEPLOY_ROOT/venv"
  runuser -u "$DEPLOY_SERVICE_USER" -- "$DEPLOY_ROOT/venv/bin/python" -m pip install --no-index --find-links="$stage/python-wheels" -r "$stage/dashboard_api/requirements.txt"
  runuser -u "$DEPLOY_SERVICE_USER" -- "$DEPLOY_ROOT/venv/bin/python" -m pip check
fi

# app/venv ownership only here; web/dist already owned+moded by publish_live_web_dist.
chown -R "$DEPLOY_SERVICE_USER:$(id -gn "$DEPLOY_SERVICE_USER")" \
  "$DEPLOY_ROOT/app/dashboard_api" "$DEPLOY_ROOT/venv"

step='执行版本化迁移（清单库 + 动态库 + 内网文档监控库；不改 AE/CGN 快照结构）'
runuser -u "$DEPLOY_SERVICE_USER" -- env -i PATH=/usr/bin:/bin \
  PYTHONPATH="$DEPLOY_ROOT/app" \
  PLAN_CATALOG_PATH="$PLAN_CATALOG_PATH" \
  PLAN_ACTIVITY_PATH="$PLAN_ACTIVITY_PATH" \
  ECS_DB_PATH="$ECS_DB_PATH" \
  CGN_DB_PATH="$CGN_DB_PATH" \
  NQD_INTRANET_DOC_MONITOR_DB="$INTRANET_DOC_MONITOR_DB" \
  NQD_BACKUP_DIR="$backup_dir" \
  "$DEPLOY_ROOT/venv/bin/python" -m dashboard_api.migrations

step='安装核电专用内网文档监控单元与稳定助手脚本（不改 API/Nginx 单元，不覆盖凭据）'
# Installs units to /etc/systemd/system and helpers to $DEPLOY_ROOT/app/deploy/.
# Re-enables timer after pause; credentials file is never overwritten.
DEPLOY_ROOT="$DEPLOY_ROOT" DEPLOY_SERVICE_USER="$DEPLOY_SERVICE_USER" \
  bash "$stage/deploy/install-nqd-intranet-doc-monitor-units.sh"
monitor_timer_paused=0

step='重启并验收'
systemctl start "$DEPLOY_SERVICE"
systemctl is-active --quiet "$DEPLOY_SERVICE"
ready=0
for attempt in {1..20}; do
  if health=$(curl --fail --silent --show-error --max-time 5 "$DEPLOY_API_URL/api/health"); then
    if printf '%s' "$health" | "$DEPLOY_PYTHON" -c 'import json,sys; d=json.load(sys.stdin); assert d.get("ok") is True; src={s.get("id"): s.get("available") for s in d.get("sources",[])}; assert src.get("ae") is True and src.get("cgn") is True'; then
      ready=1
      break
    fi
  fi
  sleep 1
done
(( ready )) || fail 'API 健康检查未通过或两平台 available 不为 true'
step='验收网页首页及本地静态资源'
verify_live_web_static "$DEPLOY_WEB_URL"
# Do not rewrite systemd/Nginx in V2; only ensure nginx config still tests clean.
# Do not restart the shared Nginx process.
nginx -t >/dev/null

cutover=0
cleanup_temps
printf 'APPLY OK commit=%s revision=%s\n' "$COMMIT" "$REVISION"
printf '程序备份：%s\n' "$rollback_dir"
printf '数据库备份：%s\n' "$backup_dir"
printf 'venv_action=%s venv_backed_up=%s\n' "$venv_action" "$venv_backed_up"
printf '线上 data/ 与 %s 未被覆盖；systemd/Nginx 文件未被改写；同事仍可用 sudo ./deploy/update-linux.sh。\n' "$DEPLOY_ENV_FILE"
