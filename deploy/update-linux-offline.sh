#!/usr/bin/env bash
# Offline Ubuntu update for a package built by deploy/deploy-nqd-windows.ps1.
# Usage (on the server): sudo ./deploy/update-linux-offline.sh /path/to/nqd-release-*.tgz
# Keeps the same live paths / systemd / Nginx / env as deploy/update-linux.sh.
# Does not touch data/, service secrets, or require outbound network access.
# Must run as root via sudo. Interactive sudo password is fine; NOPASSWD is optional only.
set -Eeuo pipefail

step='预检'
cutover=0
stage=''
rollback_dir=''
extract_root=''

fail() {
  printf '离线部署失败 [%s]：%s\n' "$step" "$*" >&2
  if (( cutover )); then on_error 1; fi
  exit 1
}

restore_path() {
  local live=$1 old=$2
  if [[ -L "$live" ]]; then unlink "$live"; fi
  if [[ -e "$old" || -L "$old" ]]; then mv "$old" "$live"; fi
}

cleanup_extract() {
  if [[ -n ${extract_root:-} && -d ${extract_root:-} ]]; then
    rm -rf "$extract_root"
  fi
}

on_error() {
  local code=${1:-$?}
  trap - ERR
  set +e
  printf '离线部署失败 [%s]，退出码 %s。\n' "$step" "$code" >&2
  if (( cutover )); then
    printf '正在恢复上一版程序、网页和服务配置（代码回滚）。\n' >&2
    printf '数据库不会自动回滚；升级前 SQLite 快照保留在 %s/backups。\n' "$DEPLOY_ROOT" >&2
    restore_path "$DEPLOY_ROOT/app/dashboard_api" "$rollback_dir/dashboard_api"
    restore_path "$DEPLOY_ROOT/web/dist" "$rollback_dir/dist"
    restore_path "$DEPLOY_ROOT/venv" "$rollback_dir/venv"
    cp -a "$rollback_dir/service.conf" "$DEPLOY_SERVICE_FILE"
    cp -a "$rollback_dir/nginx.conf" "$DEPLOY_NGINX_FILE"
    systemctl daemon-reload || true
    nginx -t && systemctl reload nginx || true
    systemctl restart "$DEPLOY_SERVICE" || true
  fi
  cleanup_extract
  printf '请查看上面的失败步骤及 journalctl -u %s。\n' "${DEPLOY_SERVICE:-服务名}" >&2
  printf '代码恢复：若已切换失败，脚本已尝试恢复上一版程序目录与服务模板；也可从 %s 手动还原。\n' "${rollback_dir:-releases/previous-*}" >&2
  printf '数据库恢复：先 systemctl stop 服务，再从 %s/backups 选取升级前快照覆盖对应库路径，确认属主后 systemctl start。勿用开发机 data/ 覆盖线上。\n' "${DEPLOY_ROOT:-/srv/nuclear-quality-dashboard}" >&2
  exit "$code"
}
trap on_error ERR

[[ $EUID -eq 0 ]] || fail '请用 sudo 运行此脚本'
[[ $(uname -s) == Linux ]] || fail '离线部署入口只在 Linux 上运行'

package=${1:-${NQD_OFFLINE_PACKAGE:-}}
[[ -n $package ]] || fail '请传入发布包路径，例如：sudo ./deploy/update-linux-offline.sh /tmp/nqd-release-....tgz'
[[ -f $package ]] || fail "发布包不存在：$package"
package=$(readlink -f "$package")

config=${NQD_DEPLOY_CONFIG:-/etc/nuclear-quality-dashboard-deploy.conf}
[[ -f $config ]] || fail "缺少部署配置 $config；请参照 deploy/update-linux.conf.example（与原入口共用）"
[[ $(stat -c %u "$config") == 0 ]] || fail '部署配置必须由 root 持有'
# shellcheck disable=SC1090
source "$config"
for key in DEPLOY_ROOT DEPLOY_SERVICE_USER DEPLOY_SERVICE DEPLOY_PYTHON DEPLOY_ENV_FILE DEPLOY_SERVICE_FILE DEPLOY_NGINX_FILE DEPLOY_API_URL DEPLOY_WEB_URL; do
  [[ -n ${!key:-} ]] || fail "部署配置缺少 $key"
done
[[ $DEPLOY_ROOT == /* && $DEPLOY_PYTHON == /* && $DEPLOY_ENV_FILE == /* ]] || fail '部署路径必须是绝对路径'

for command in tar systemctl nginx curl "$DEPLOY_PYTHON" runuser; do
  command -v "$command" >/dev/null || fail "缺少命令：$command"
done
id "$DEPLOY_SERVICE_USER" >/dev/null || fail "服务用户不存在：$DEPLOY_SERVICE_USER"
[[ -f $DEPLOY_ENV_FILE ]] || fail "服务环境文件不存在：$DEPLOY_ENV_FILE（保留线上口令与同步令牌，离线包不得覆盖）"
for live in "$DEPLOY_ROOT/app/dashboard_api" "$DEPLOY_ROOT/web/dist" "$DEPLOY_ROOT/venv" "$DEPLOY_SERVICE_FILE" "$DEPLOY_NGINX_FILE"; do
  [[ -e $live || -L $live ]] || fail "现有部署路径不存在：$live；此脚本用于从上一版升级，请先完成首次装机"
done

# Refuse developer data overlays and obvious wrong packages.
case $package in
  */data/*|*/data.tgz|*/data.tar.gz) fail '禁止用 data 目录或 data 压缩包覆盖线上数据' ;;
esac

step='解压并检查发布包'
install -d -m 755 "$DEPLOY_ROOT/releases" "$DEPLOY_ROOT/backups"
extract_root=$(mktemp -d "$DEPLOY_ROOT/releases/.extract-XXXXXX")
tar -xzf "$package" -C "$extract_root"
# Support either a single top-level release directory or flat contents.
payload=''
if [[ -f $extract_root/META.json ]]; then
  payload=$extract_root
else
  mapfile -t top_dirs < <(find "$extract_root" -mindepth 1 -maxdepth 1 -type d)
  if [[ ${#top_dirs[@]} -eq 1 && -f ${top_dirs[0]}/META.json ]]; then
    payload=${top_dirs[0]}
  fi
fi
[[ -n $payload ]] || fail '发布包缺少 META.json；请使用 deploy/deploy-nqd-windows.ps1 生成的版本化包'

[[ -f $payload/dashboard_api/requirements.txt ]] || fail '发布包缺少 dashboard_api/requirements.txt'
[[ -s $payload/nuclear-quality-dashboard/dist/index.html ]] || fail '发布包缺少已构建的前端 dist/index.html'
[[ -d $payload/python-wheels ]] || fail '发布包缺少 python-wheels（Linux 离线依赖）'
[[ -f $payload/deploy/nuclear-quality-dashboard-api.service ]] || fail '发布包缺少 systemd 模板'
[[ -f $payload/deploy/nuclear-quality-dashboard.nginx.conf ]] || fail '发布包缺少 Nginx 模板'
grep -Fq "WorkingDirectory=$DEPLOY_ROOT/app" "$payload/deploy/nuclear-quality-dashboard-api.service" || fail 'systemd 模板 WorkingDirectory 与 DEPLOY_ROOT 不一致'
grep -Fq "ExecStart=$DEPLOY_ROOT/venv/bin/uvicorn" "$payload/deploy/nuclear-quality-dashboard-api.service" || fail 'systemd Python 环境与 DEPLOY_ROOT 不一致'
grep -Fq "User=$DEPLOY_SERVICE_USER" "$payload/deploy/nuclear-quality-dashboard-api.service" || fail 'systemd 服务用户与配置不一致'
grep -Fq "EnvironmentFile=$DEPLOY_ENV_FILE" "$payload/deploy/nuclear-quality-dashboard-api.service" || fail 'systemd 环境文件与配置不一致'
grep -Fq "root $DEPLOY_ROOT/web/dist;" "$payload/deploy/nuclear-quality-dashboard.nginx.conf" || fail 'Nginx 模板与 DEPLOY_ROOT 不一致'

# Optional META checks (best-effort; do not require python3-json module quirks).
if [[ -f $payload/META.json ]]; then
  if grep -Eq '"python_target"[[:space:]]*:[[:space:]]*"3\.12"' "$payload/META.json"; then
    :
  else
    printf '警告：META.json 未标明 python_target 3.12；服务器当前应使用 Python 3.12.x。\n' >&2
  fi
fi
server_py=$("$DEPLOY_PYTHON" -c 'import sys; print("%d.%d" % sys.version_info[:2])')
[[ $server_py == 3.12 ]] || fail "服务器 Python 为 $server_py，离线包需按 3.12 准备依赖（当前核电环境为 3.12.3）"

revision=$(grep -Eo '"revision"[[:space:]]*:[[:space:]]*"[^"]+"' "$payload/META.json" | head -1 | sed -E 's/.*"([^"]+)".*/\1/')
[[ -n $revision ]] || revision=unknown
release_id=$(date +%Y%m%d-%H%M%S)-$revision
stage="$DEPLOY_ROOT/releases/$release_id"
[[ ! -e $stage ]] || fail "发布目录已存在：$stage"

step='安置隔离发布目录'
mkdir -m 755 "$stage"
# Move payload contents into the versioned release dir; keep extract_root for cleanup of wrapper.
shopt -s dotglob nullglob
mv "$payload"/* "$stage"/
shopt -u dotglob nullglob
cleanup_extract
extract_root=''

# Safety: never ship or apply a data directory from the package.
if [[ -e $stage/data ]]; then
  rm -rf "$stage/data"
  printf '已丢弃发布包中的 data/，线上业务库与上传清单不受影响。\n'
fi

step='准备后端离线虚拟环境'
chown -R "$DEPLOY_SERVICE_USER:$(id -gn "$DEPLOY_SERVICE_USER")" "$stage"
# Use ensurepip's bundled pip only. Never upgrade pip from the internet during offline apply.
runuser -u "$DEPLOY_SERVICE_USER" -- "$DEPLOY_PYTHON" -m venv "$stage/venv"
runuser -u "$DEPLOY_SERVICE_USER" -- "$stage/venv/bin/python" -m pip install --no-index --find-links="$stage/python-wheels" -r "$stage/dashboard_api/requirements.txt"
runuser -u "$DEPLOY_SERVICE_USER" -- "$stage/venv/bin/python" -m pip check
runuser -u "$DEPLOY_SERVICE_USER" -- env PYTHONPATH="$stage" "$stage/venv/bin/python" -c 'import pdfplumber; from dashboard_api.main import app'

step='备份并升级业务数据库'
# Read only database paths. Do not execute the secret-bearing environment file.
db_output=$("$DEPLOY_PYTHON" - "$DEPLOY_ENV_FILE" <<'PY'
import sys
values = {}
for line in open(sys.argv[1], encoding='utf-8'):
    line = line.strip()
    if not line or line.startswith('#') or '=' not in line:
        continue
    key, value = line.split('=', 1)
    if key.strip() in ('PLAN_CATALOG_PATH', 'ECS_DB_PATH'):
        values[key.strip()] = value.strip().strip(chr(34) + chr(39))
for key in ('PLAN_CATALOG_PATH', 'ECS_DB_PATH'):
    print(values.get(key, ''))
PY
)
mapfile -t db_paths <<< "$db_output"
PLAN_CATALOG_PATH=${db_paths[0]:-}
ECS_DB_PATH=${db_paths[1]:-}
[[ ${PLAN_CATALOG_PATH:-} == /* && ${ECS_DB_PATH:-} == /* ]] || fail '服务环境必须设置绝对路径 PLAN_CATALOG_PATH 和 ECS_DB_PATH'
# Refuse paths that look like a wholesale data tree replacement target outside DEPLOY_ROOT/data.
[[ $PLAN_CATALOG_PATH == "$DEPLOY_ROOT/data/"* || $PLAN_CATALOG_PATH == /srv/nuclear-quality-dashboard/data/* ]] || \
  printf '警告：PLAN_CATALOG_PATH=%s 不在默认 data 目录下，请确认未指向错误文件。\n' "$PLAN_CATALOG_PATH" >&2
chown "$DEPLOY_SERVICE_USER:$(id -gn "$DEPLOY_SERVICE_USER")" "$DEPLOY_ROOT/backups"
# Migrations are idempotent via schema_migrations; re-running applies only pending versions.
runuser -u "$DEPLOY_SERVICE_USER" -- env -i PATH=/usr/bin:/bin PYTHONPATH="$stage" PLAN_CATALOG_PATH="$PLAN_CATALOG_PATH" ECS_DB_PATH="$ECS_DB_PATH" NQD_BACKUP_DIR="$DEPLOY_ROOT/backups" "$stage/venv/bin/python" -m dashboard_api.migrations

step='切换发布版本'
release=$stage
stage=''
rollback_dir="$DEPLOY_ROOT/releases/previous-$release_id"
mkdir -m 700 "$rollback_dir"
cp -a "$DEPLOY_SERVICE_FILE" "$rollback_dir/service.conf"
cp -a "$DEPLOY_NGINX_FILE" "$rollback_dir/nginx.conf"
cutover=1
systemctl stop "$DEPLOY_SERVICE"
mv "$DEPLOY_ROOT/app/dashboard_api" "$rollback_dir/dashboard_api"
mv "$DEPLOY_ROOT/web/dist" "$rollback_dir/dist"
mv "$DEPLOY_ROOT/venv" "$rollback_dir/venv"
ln -sfn "$release/dashboard_api" "$DEPLOY_ROOT/app/dashboard_api"
ln -sfn "$release/nuclear-quality-dashboard/dist" "$DEPLOY_ROOT/web/dist"
ln -sfn "$release/venv" "$DEPLOY_ROOT/venv"
install -m 644 "$release/deploy/nuclear-quality-dashboard-api.service" "$DEPLOY_SERVICE_FILE"
install -m 644 "$release/deploy/nuclear-quality-dashboard.nginx.conf" "$DEPLOY_NGINX_FILE"
nginx -t
systemctl daemon-reload
systemctl reload nginx
systemctl restart "$DEPLOY_SERVICE"

step='检查首页和 API'
systemctl is-active --quiet "$DEPLOY_SERVICE"
ready=0
for attempt in {1..15}; do
  if curl --fail --silent --show-error --max-time 5 "$DEPLOY_API_URL/api/health" >/dev/null && \
     curl --fail --silent --show-error --max-time 5 "$DEPLOY_API_URL/api/catalog/pdf/latest" >/dev/null; then
    ready=1
    break
  fi
  sleep 1
done
(( ready )) || fail 'API 健康检查未通过'
curl --fail --silent --show-error --max-time 10 "$DEPLOY_WEB_URL" | grep -q 'id="app"' || fail '网页首页检查未通过'
cutover=0

printf '离线部署成功：%s\n' "$revision"
printf '上一版程序（代码恢复用）：%s\n' "$rollback_dir"
printf '数据库备份（仅在有待执行迁移时生成）：%s/backups\n' "$DEPLOY_ROOT"
printf '线上 data/、%s 与同步令牌未被离线包覆盖；同事仍可用 sudo ./deploy/update-linux.sh 按原方式更新。\n' "$DEPLOY_ENV_FILE"
