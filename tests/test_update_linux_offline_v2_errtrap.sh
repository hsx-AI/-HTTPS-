#!/usr/bin/env bash
# Real bash execution regression for update-linux-offline-v2.sh control flow.
# Runs under set -Eeuo pipefail + ERR trap (bash -n is not enough).
# Does NOT touch a live server, AI 评标, or update-linux.sh.
set -Eeuo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
LIB=$ROOT/deploy/nqd_offline_v2_lib.py
SCRIPT=$ROOT/deploy/update-linux-offline-v2.sh
PYTHON=${NQD_TEST_PYTHON:-python3}
failures=0
TMP=
cleanup() {
  if [[ -n ${TMP:-} && -d ${TMP:-} ]]; then
    rm -rf "$TMP"
  fi
}
trap cleanup EXIT

pass() { printf 'PASS %s\n' "$*"; }
fail_test() { printf 'FAIL %s\n' "$*" >&2; failures=$((failures + 1)); }

[[ -f $SCRIPT && -f $LIB ]] || { echo "missing script/lib" >&2; exit 2; }

# --- Static contract: production script must use if/else, not disabling errexit around compare-reqs ---
deps_snip=$(awk "/step='依赖对比'/,/step='迁移条件预检/" "$SCRIPT")
if printf '%s\n' "$deps_snip" | grep -E '^[^#]*\bset \+e\b' >/dev/null; then
  fail_test 'script still disables errexit around compare-reqs'
else
  pass 'script does not disable errexit around compare-reqs'
fi
if printf '%s\n' "$deps_snip" | grep -q 'cmp_rc=\$?' \
  && printf '%s\n' "$deps_snip" | grep -q 'run_capture_rc' \
  && printf '%s\n' "$deps_snip" | grep -q 'compare-reqs'; then
  pass 'script captures compare-reqs via if/else'
else
  fail_test 'script missing if/else compare-reqs capture'
fi
if grep -q 'grant_service_user_temp_access' "$SCRIPT"; then
  pass 'script defines grant_service_user_temp_access'
else
  fail_test 'missing grant_service_user_temp_access'
fi
if grep -q 'validate_deps_compare_json' "$SCRIPT"; then
  pass 'script validates deps-compare JSON'
else
  fail_test 'missing validate_deps_compare_json'
fi

TMP=$(mktemp -d "${TMPDIR:-/tmp}/nqd-v2-errtrap-XXXXXX")
REQ=$TMP/requirements.txt
FREEZE_OK=$TMP/freeze-ok.txt
FREEZE_MISS=$TMP/freeze-miss.txt
printf 'fastapi==0.116.1\nuvicorn==0.35.0\n' >"$REQ"
printf 'fastapi==0.116.1\nuvicorn==0.35.0\n' >"$FREEZE_OK"
printf 'fastapi==0.116.1\n' >"$FREEZE_MISS"

# --- Prove set +e still trips ERR (documents why if/else is required) ---
set +e
demo_out=$(
  set -Eeuo pipefail
  trap 'echo TRAP; exit 97' ERR
  set +e
  "$PYTHON" -c 'raise SystemExit(2)'
  rc=$?
  set -e
  echo SURVIVED rc=$rc
)
demo_rc=$?
set -e
if [[ $demo_rc -eq 97 && $demo_out == *TRAP* && $demo_out != *SURVIVED* ]]; then
  pass 'control: set +e still trips ERR on exit 2'
else
  fail_test "control: expected ERR trap on set +e path, got rc=$demo_rc out=$demo_out"
fi

# Shared helpers matching production semantics (executed for real under ERR trap).
run_capture_rc() { "$@"; }

validate_deps_compare_json() {
  local path=$1 expected=$2
  [[ -s $path ]] || return 11
  "$PYTHON" - "$path" "$expected" <<'PY'
import json, pathlib, sys
path = pathlib.Path(sys.argv[1])
expected = sys.argv[2]
raw = path.read_text(encoding='utf-8')
if not raw.strip():
    raise SystemExit(12)
try:
    data = json.loads(raw)
except json.JSONDecodeError:
    raise SystemExit(13)
if not isinstance(data, dict) or 'satisfied' not in data or 'missing' not in data:
    raise SystemExit(14)
if not isinstance(data['missing'], list) or not isinstance(data['satisfied'], bool):
    raise SystemExit(14)
if expected == 'satisfied':
    if data['satisfied'] is not True or data['missing']:
        raise SystemExit(15)
elif expected == 'missing':
    if data['satisfied'] is not False or not data['missing']:
        raise SystemExit(15)
else:
    raise SystemExit(16)
PY
}

handle_compare() {
  local req=$1 freeze=$2 out=$3
  local cmp_rc=0 branch=''
  step='依赖对比'
  if run_capture_rc "$PYTHON" "$LIB" compare-reqs "$req" "$freeze" >"$out"; then
    cmp_rc=0
  else
    cmp_rc=$?
  fi
  case $cmp_rc in
    0)
      validate_deps_compare_json "$out" satisfied
      branch=reuse
      ;;
    2)
      validate_deps_compare_json "$out" missing
      branch=candidate
      ;;
    *)
      printf 'hard-fail cmp_rc=%s\n' "$cmp_rc" >&2
      return "$cmp_rc"
      ;;
  esac
  printf '%s\n' "$branch"
  return 0
}

# Case A: exit 0 -> reuse, ERR must not fire
set +e
out0=$TMP/deps0.json
branch0=$(
  set -Eeuo pipefail
  trap 'echo TRAP_RC=$?; exit 96' ERR
  handle_compare "$REQ" "$FREEZE_OK" "$out0"
)
rc0=$?
set -e
if [[ $rc0 -eq 0 && $branch0 == reuse && -s $out0 ]]; then
  pass 'compare-reqs 0 -> reuse under ERR trap'
else
  fail_test "compare-reqs 0 failed rc=$rc0 branch=$branch0"
fi

# Case B: exit 2 + valid JSON -> candidate branch, ERR must not fire
set +e
out2=$TMP/deps2.json
branch2=$(
  set -Eeuo pipefail
  trap 'echo TRAP_RC=$?; exit 96' ERR
  handle_compare "$REQ" "$FREEZE_MISS" "$out2"
)
rc2=$?
set -e
if [[ $rc2 -eq 0 && $branch2 == candidate ]]; then
  miss=$("$PYTHON" -c 'import json,sys; print(len(json.load(open(sys.argv[1],encoding="utf-8"))["missing"]))' "$out2")
  if [[ $miss -ge 1 ]]; then
    pass 'compare-reqs 2 -> candidate under ERR trap'
  else
    fail_test 'compare-reqs 2 JSON missing list empty'
  fi
else
  fail_test "compare-reqs 2 failed rc=$rc2 branch=$branch2"
fi

# Case C: other error (exit 1) must stop / surface real rc (not become candidate)
set +e
out1=$TMP/deps1.json
branch1=$(
  set -Eeuo pipefail
  trap 'echo TRAPPED; exit 96' ERR
  handle_compare "$REQ" "$TMP/no-such-freeze.txt" "$out1" 2>/dev/null
)
rc1=$?
set -e
if [[ $rc1 -ne 0 && $branch1 != candidate && $branch1 != reuse ]]; then
  pass "other compare error stops with rc=$rc1 (not candidate)"
else
  fail_test "other error should stop, got rc=$rc1 branch=$branch1"
fi

# Case D: exit 2 with corrupt/empty JSON must stop (not enter candidate)
set +e
badjson=$TMP/bad.json
branch_bad=$(
  set -Eeuo pipefail
  trap 'echo TRAPPED; exit 96' ERR
  step='依赖对比'
  cmp_rc=0
  if run_capture_rc "$PYTHON" -c 'import sys; print("{not-json"); sys.exit(2)'; then
    cmp_rc=0
  else
    cmp_rc=$?
  fi
  printf '%s' '{not-json' >"$badjson"
  if [[ $cmp_rc -eq 2 ]]; then
    validate_deps_compare_json "$badjson" missing
    echo candidate
  else
    echo unexpected-$cmp_rc
    exit "$cmp_rc"
  fi
)
rc_bad=$?
set -e
if [[ $rc_bad -ne 0 && $branch_bad != candidate ]]; then
  pass "corrupt JSON on rc 2 stops (rc=$rc_bad)"
else
  fail_test "corrupt JSON should stop, got rc=$rc_bad branch=$branch_bad"
fi

set +e
emptyjson=$TMP/empty.json
: >"$emptyjson"
branch_empty=$(
  set -Eeuo pipefail
  trap 'echo TRAPPED; exit 96' ERR
  cmp_rc=2
  validate_deps_compare_json "$emptyjson" missing
  echo candidate
)
rc_empty=$?
set -e
if [[ $rc_empty -ne 0 && $branch_empty != candidate ]]; then
  pass "empty JSON on rc 2 stops (rc=$rc_empty)"
else
  fail_test "empty JSON should stop, got rc=$rc_empty branch=$branch_empty"
fi

# --- Access chain: parent 0700 blocks non-owner; grant_service_user_temp_access fixes tree ---
# Do not treat "current (root-like owner) can read" as proof the service user can.
ACCESS_PY=$TMP/access_chain.py
cat >"$ACCESS_PY" <<'PY'
"""POSIX permission walk: would uid/gid reach target without being root?"""
from __future__ import annotations

import os
import stat
import sys
from pathlib import Path


def mode_allows(mode: int, *, is_owner: bool, is_group: bool, want: str) -> bool:
    bit = {'x': 1, 'w': 2, 'r': 4}[want]
    if is_owner:
        return bool(mode & (bit << 6))
    if is_group:
        return bool(mode & (bit << 3))
    return bool(mode & bit)


def can_reach(path: Path, uid: int, gids: set[int], *, start: Path) -> tuple[bool, str]:
    """Walk from start (inclusive) to path. Assumes caller already entered ancestors of start.

    This mirrors the server case: nuclear-dashboard already owns/traverses DEPLOY_ROOT (750),
    but still must traverse extract_root created by root mktemp (0700).
    """
    path = path.resolve()
    start = start.resolve()
    try:
        rel = path.relative_to(start)
    except ValueError:
        return False, f'{path} is outside start {start}'
    comps = [start]
    cur = start
    if str(rel) != '.':
        for part in rel.parts:
            cur = cur / part
            comps.append(cur)
    for comp in comps:
        try:
            st = comp.stat()
        except OSError as exc:
            return False, f'stat failed on {comp}: {exc}'
        mode = stat.S_IMODE(st.st_mode)
        is_owner = st.st_uid == uid
        is_group = st.st_gid in gids
        if comp.is_dir():
            if not mode_allows(mode, is_owner=is_owner, is_group=is_group, want='x'):
                return False, f'{comp} mode={oct(mode)} owner={st.st_uid} denies uid={uid} need=x'
            if comp == path and not mode_allows(mode, is_owner=is_owner, is_group=is_group, want='r'):
                return False, f'{comp} mode={oct(mode)} denies directory read for uid={uid}'
        else:
            if not mode_allows(mode, is_owner=is_owner, is_group=is_group, want='r'):
                return False, f'{comp} mode={oct(mode)} owner={st.st_uid} denies uid={uid} need=r'
    return True, 'ok'


def main() -> int:
    target = Path(sys.argv[1])
    uid = int(sys.argv[2])
    gids = {int(x) for x in sys.argv[3].split(',') if x}
    start = Path(sys.argv[4])
    ok, reason = can_reach(target, uid, gids, start=start)
    print(reason)
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
PY

DEPLOY_ROOT=$TMP/srv/nuclear-quality-dashboard
mkdir -p "$DEPLOY_ROOT/releases" "$DEPLOY_ROOT/app" "$DEPLOY_ROOT/web/dist" "$DEPLOY_ROOT/venv" "$DEPLOY_ROOT/backups"
# Production-like 750 on deploy root (owned by current test user acting as service user).
chmod 750 "$DEPLOY_ROOT"
SVC_UID=$(id -u)
SVC_GID=$(id -g)
# Foreign uid that must NOT be treated as able to read merely because we (creator) can.
FOREIGN_UID=1
FOREIGN_GIDS=1

EXTRACT=$DEPLOY_ROOT/releases/.extract-v2-testacl
mkdir -p "$EXTRACT/nqd-v2-release-x/python-wheels" "$EXTRACT/nqd-v2-release-x/dashboard_api"
printf 'wheel-bytes\n' >"$EXTRACT/nqd-v2-release-x/python-wheels/demo-0.0.1-py3-none-any.whl"
printf 'app = "ok"\n' >"$EXTRACT/nqd-v2-release-x/dashboard_api/main.py"
# Simulate root mktemp + tar: extract_root 0700, nested payload more open but useless without traverse.
chmod 700 "$EXTRACT"
chmod 755 "$EXTRACT/nqd-v2-release-x" "$EXTRACT/nqd-v2-release-x/python-wheels" "$EXTRACT/nqd-v2-release-x/dashboard_api"
chmod 644 "$EXTRACT/nqd-v2-release-x/python-wheels/demo-0.0.1-py3-none-any.whl"

WHEEL=$EXTRACT/nqd-v2-release-x/python-wheels/demo-0.0.1-py3-none-any.whl
# Walk from DEPLOY_ROOT: service user can enter production root, but extract_root 0700
# owned by "root-like" creator still blocks a non-owner service uid.
# Owner can read (this is the false comfort that previously masked the bug).
if [[ -r $WHEEL ]]; then
  pass 'owner can read wheel through 0700 extract_root (not sufficient proof)'
else
  fail_test 'owner unexpectedly cannot read own extract tree'
fi
# Production case: service user already traverses DEPLOY_ROOT (750, owned by them).
# extract_root is root mktemp 0700 — model that as "non-owner" relative to extract_root.
# Start at releases/ (755) so the probe is not stopped by DEPLOY_ROOT's 750, and must pass extract_root.
chmod 755 "$DEPLOY_ROOT/releases"
set +e
foreign_msg=$("$PYTHON" "$ACCESS_PY" "$WHEEL" "$FOREIGN_UID" "$FOREIGN_GIDS" "$DEPLOY_ROOT/releases")
foreign_rc=$?
nested_only_msg=$("$PYTHON" "$ACCESS_PY" "$WHEEL" "$FOREIGN_UID" "$FOREIGN_GIDS" "$EXTRACT/nqd-v2-release-x")
nested_only_rc=$?
set -e
if [[ $foreign_rc -ne 0 && $foreign_msg == *'.extract-v2-testacl'* ]]; then
  pass "non-owner blocked at extract_root ($foreign_msg)"
else
  fail_test "non-owner should be blocked at extract_root, got rc=$foreign_rc msg=$foreign_msg"
fi
if [[ $nested_only_rc -eq 0 ]]; then
  pass 'payload-only chown/read is insufficient proof (parent extract_root still gates runuser)'
else
  fail_test "pre-grant payload subtree should be world-traversable in isolation, got: $nested_only_msg"
fi

# Apply the same grant semantics as the production function (self as service user).
grant_service_user_temp_access() {
  local path=$1
  local root abs
  root=$(cd "$DEPLOY_ROOT" && pwd -P)
  abs=$(cd "$path" && pwd -P)
  case $abs in
    "$root/releases/.extract-v2-"*|"$root/releases/.candidate-venv-"*) ;;
    *) echo "refuse non-temp $abs" >&2; return 2 ;;
  esac
  # chown to service user (here: self); on server this is nuclear-dashboard.
  chown -R "$SVC_UID:$SVC_GID" "$abs" 2>/dev/null || true
  chmod -R u=rwX,g=rX,o= "$abs"
}

grant_service_user_temp_access "$EXTRACT"
CAND=$DEPLOY_ROOT/releases/.candidate-venv-testacl
mkdir -m 700 "$CAND"
grant_service_user_temp_access "$CAND"

# After grant, service uid owns extract/candidate and can traverse full chain from DEPLOY_ROOT.
set +e
svc_msg=$("$PYTHON" "$ACCESS_PY" "$WHEEL" "$SVC_UID" "$SVC_GID" "$DEPLOY_ROOT")
svc_rc=$?
cand_msg=$("$PYTHON" "$ACCESS_PY" "$CAND" "$SVC_UID" "$SVC_GID" "$DEPLOY_ROOT")
cand_rc=$?
set -e
if [[ $svc_rc -eq 0 ]]; then
  pass "service uid can reach wheel after grant ($svc_msg)"
else
  fail_test "service uid cannot reach wheel after grant: $svc_msg"
fi
if [[ $cand_rc -eq 0 ]]; then
  pass "service uid can reach candidate dir after grant ($cand_msg)"
else
  fail_test "service uid cannot reach candidate after grant: $cand_msg"
fi

# Production deploy root mode must remain 750 (grant must not loosen it).
prod_mode=$(stat -f '%OLp' "$DEPLOY_ROOT" 2>/dev/null || stat -c '%a' "$DEPLOY_ROOT")
if [[ $prod_mode == 750 ]]; then
  pass "DEPLOY_ROOT stays mode 750 after temp grants"
else
  fail_test "DEPLOY_ROOT mode changed to $prod_mode"
fi

# Refuse granting on non-temp paths (positive allowlist).
set +e
refuse_out=$(grant_service_user_temp_access "$DEPLOY_ROOT/app" 2>&1)
refuse_rc=$?
set -e
if [[ $refuse_rc -ne 0 ]]; then
  pass 'grant refuses non-temp production path'
else
  fail_test 'grant must refuse production app path'
fi

if [[ $failures -gt 0 ]]; then
  printf 'RESULT FAIL (%s)\n' "$failures" >&2
  exit 1
fi
printf 'RESULT OK\n'
exit 0
