#!/usr/bin/env bash
# Nuclear Quality Dashboard V2 read-only environment probe.
# Intended invocation (from Windows over ssh -tt as zns):
#   sudo bash /home/zns/nqd-deploy/scripts/nqd-env-probe-v2.sh \
#     --probe-id <id> --result /home/zns/nqd-deploy/probes/<id>.json --owner zns
#
# Does NOT chmod/chown production trees, does NOT modify the formal venv,
# does NOT read /etc/nuclear-quality-dashboard.env, and never prints secrets.
set -Eeuo pipefail

fail() { printf 'nqd-env-probe-v2 failed: %s\n' "$*" >&2; exit 1; }

probe_id=''
result_path=''
owner=''
service_user='nuclear-dashboard'
venv_python='/srv/nuclear-quality-dashboard/venv/bin/python'
system_python='/usr/bin/python3'
deploy_root='/srv/nuclear-quality-dashboard'

while [[ $# -gt 0 ]]; do
  case "$1" in
    --probe-id) probe_id=$2; shift 2 ;;
    --result) result_path=$2; shift 2 ;;
    --owner) owner=$2; shift 2 ;;
    --service-user) service_user=$2; shift 2 ;;
    --venv-python) venv_python=$2; shift 2 ;;
    --system-python) system_python=$2; shift 2 ;;
    *) fail "unknown arg: $1" ;;
  esac
done

[[ $EUID -eq 0 ]] || fail 'must run via sudo (root); do not relax production directory permissions'
[[ -n $probe_id ]] || fail '--probe-id required'
[[ -n $result_path ]] || fail '--result required'
[[ -n $owner ]] || fail '--owner required (SSH upload user that will download the JSON)'

# Result must stay under the owner's nuclear deploy workspace probes/ only.
case $result_path in
  /home/"$owner"/nqd-deploy/probes/*.json) ;;
  *) fail "refusing result path outside /home/$owner/nqd-deploy/probes/: $result_path" ;;
esac
case $probe_id in
  *..*|*/*|*\\*|*' '* ) fail "invalid probe id: $probe_id" ;;
esac
[[ $(basename "$result_path") == "${probe_id}.json" ]] || fail 'result basename must be <probe-id>.json'

id "$service_user" >/dev/null 2>&1 || fail "service user missing: $service_user"
[[ -x $system_python ]] || fail "system python missing: $system_python"
[[ -e $venv_python ]] || fail "formal venv python missing: $venv_python"
# Executable bit may be unreadable to zns under 750; root/service user can still run it.
if [[ ! -x $venv_python ]]; then
  # Still try as service user; permission errors become structured failure JSON.
  :
fi

mkdir -p "$(dirname "$result_path")"
tmp=$(mktemp /tmp/nqd-probe-XXXXXX.json)
trap 'rm -f "$tmp"' EXIT

# Collect read-only facts as the service user that can traverse the 750 tree.
# Never pip install / upgrade; never touch production files beyond executing python -m pip list.
set +e
sys_json=$( "$system_python" - <<'PY'
import json, platform, sys
print(json.dumps({
  "version": "%d.%d.%d" % sys.version_info[:3],
  "executable": sys.executable,
  "machine": platform.machine(),
}, ensure_ascii=False))
PY
)
sys_rc=$?
venv_json=$(sudo -u "$service_user" -- "$venv_python" - <<'PY'
import json, platform, sys
print(json.dumps({
  "version": "%d.%d.%d" % sys.version_info[:3],
  "executable": sys.executable,
  "machine": platform.machine(),
}, ensure_ascii=False))
PY
)
venv_rc=$?
pkgs_json=$(sudo -u "$service_user" -- "$venv_python" -m pip list --format=json)
pkgs_rc=$?
set -e

ok=true
error=''
if [[ $sys_rc -ne 0 ]]; then ok=false; error="system python probe failed rc=$sys_rc"; fi
if [[ $venv_rc -ne 0 ]]; then ok=false; error="venv python probe failed rc=$venv_rc (service user=$service_user)"; fi
if [[ $pkgs_rc -ne 0 ]]; then ok=false; error="venv pip list failed rc=$pkgs_rc"; fi

"$system_python" - "$tmp" "$probe_id" "$ok" "$error" "$sys_json" "$venv_json" "$pkgs_json" "$service_user" "$deploy_root" <<'PY'
import json, sys, datetime
out, probe_id, ok_s, error, sys_raw, venv_raw, pkgs_raw, service_user, deploy_root = sys.argv[1:10]
ok = ok_s == 'true'
def parse(raw, fallback):
    raw = (raw or '').strip()
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except Exception:
        return fallback
payload = {
  "schema": "nqd-env-probe-v2",
  "probe_id": probe_id,
  "ok": ok,
  "error": error or None,
  "created_at": datetime.datetime.now().astimezone().isoformat(timespec='seconds'),
  "service_user": service_user,
  "deploy_root": deploy_root,
  "system_python": parse(sys_raw, {}),
  "venv_python": parse(venv_raw, {}),
  "packages": parse(pkgs_raw, []),
  "notes": [
    "Read-only probe via service user; formal venv was not modified.",
    "Production tree permissions were not changed.",
  ],
}
with open(out, 'w', encoding='utf-8') as fh:
    json.dump(payload, fh, ensure_ascii=False, indent=2)
    fh.write('\n')
PY

# Minimize permissions and allow the SSH upload user to download (do not touch production).
chown "$owner:$owner" "$tmp"
chmod 600 "$tmp"
mv -f "$tmp" "$result_path"
trap - EXIT

if [[ $ok != true ]]; then
  fail "${error:-probe failed}; result written to $result_path"
fi
printf 'nqd-env-probe-v2 OK probe_id=%s result=%s\n' "$probe_id" "$result_path"
