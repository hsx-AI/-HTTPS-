#!/usr/bin/env bash
# Install/enable nuclear-only intranet doc monitor systemd oneshot + timer,
# and install helper scripts to the stable app/deploy path.
# Safe to re-run. Does not modify nuclear-quality-dashboard-api.service or Nginx.
# Does not write or overwrite /etc/nqd-intranet-doc-monitor.env credentials.
set -euo pipefail

DEPLOY_ROOT=${DEPLOY_ROOT:-/srv/nuclear-quality-dashboard}
SERVICE_USER=${DEPLOY_SERVICE_USER:-nuclear-dashboard}
UNIT_DIR=${NQD_SYSTEMD_UNIT_DIR:-/etc/systemd/system}
HELPER_DIR=${NQD_INTRANET_HELPER_DIR:-$DEPLOY_ROOT/app/deploy}
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
SKIP_SYSTEMCTL=${NQD_SKIP_SYSTEMCTL:-0}

if [[ $(id -u) -ne 0 && $SKIP_SYSTEMCTL != 1 ]]; then
  printf '请使用 root 运行\n' >&2
  exit 1
fi

for required in \
  nqd-intranet-doc-monitor.service \
  nqd-intranet-doc-monitor.timer \
  configure-nqd-intranet-doc-monitor.sh \
  nqd-intranet-doc-monitor.env.example
do
  [[ -f $SCRIPT_DIR/$required ]] || {
    printf '缺少安装材料：%s/%s\n' "$SCRIPT_DIR" "$required" >&2
    exit 1
  }
done

install -d -m 755 "$UNIT_DIR"
install -m 644 "$SCRIPT_DIR/nqd-intranet-doc-monitor.service" "$UNIT_DIR/nqd-intranet-doc-monitor.service"
install -m 644 "$SCRIPT_DIR/nqd-intranet-doc-monitor.timer" "$UNIT_DIR/nqd-intranet-doc-monitor.timer"

# Stable documented location for one-time credential setup (not only the release stage tree).
install -d -m 755 "$HELPER_DIR"
install -m 755 "$SCRIPT_DIR/configure-nqd-intranet-doc-monitor.sh" "$HELPER_DIR/configure-nqd-intranet-doc-monitor.sh"
install -m 644 "$SCRIPT_DIR/nqd-intranet-doc-monitor.env.example" "$HELPER_DIR/nqd-intranet-doc-monitor.env.example"
install -m 755 "$SCRIPT_DIR/install-nqd-intranet-doc-monitor-units.sh" "$HELPER_DIR/install-nqd-intranet-doc-monitor-units.sh"
# Keep unit templates next to helpers for re-install from the stable path.
install -m 644 "$SCRIPT_DIR/nqd-intranet-doc-monitor.service" "$HELPER_DIR/nqd-intranet-doc-monitor.service"
install -m 644 "$SCRIPT_DIR/nqd-intranet-doc-monitor.timer" "$HELPER_DIR/nqd-intranet-doc-monitor.timer"

# Ensure data dir exists for the monitor DB; do not touch AE/CGN files.
if [[ $SKIP_SYSTEMCTL != 1 ]]; then
  install -d -m 750 -o "$SERVICE_USER" -g "$SERVICE_USER" "$DEPLOY_ROOT/data"
else
  install -d -m 750 "$DEPLOY_ROOT/data"
fi

# Never overwrite an existing credentials file.
if [[ -f /etc/nqd-intranet-doc-monitor.env ]]; then
  printf '保留已有凭据文件：/etc/nqd-intranet-doc-monitor.env\n'
fi

if [[ $SKIP_SYSTEMCTL == 1 ]]; then
  printf 'NQD_SKIP_SYSTEMCTL=1：已安装单元模板与助手脚本，跳过 systemctl。\n'
  printf '助手脚本：%s/configure-nqd-intranet-doc-monitor.sh\n' "$HELPER_DIR"
  exit 0
fi

systemctl daemon-reload
systemctl enable nqd-intranet-doc-monitor.timer
systemctl start nqd-intranet-doc-monitor.timer
systemctl is-enabled --quiet nqd-intranet-doc-monitor.timer
printf '已启用 nqd-intranet-doc-monitor.timer（默认每天 08:00 Asia/Shanghai，Persistent=true 支持补跑）\n'
printf '手动跑一轮：sudo systemctl start nqd-intranet-doc-monitor.service\n'
printf '凭据配置（一次性）：sudo %s/configure-nqd-intranet-doc-monitor.sh\n' "$HELPER_DIR"
if [[ ! -f /etc/nqd-intranet-doc-monitor.env ]]; then
  printf '提示：尚未配置 /etc/nqd-intranet-doc-monitor.env；定时任务会跳过采集，不影响看板。\n'
fi
