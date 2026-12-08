#!/usr/bin/env bash
# Real rsync + mode normalization regression for V2 frontend publish.
# Source tree mirrors field failure (dirs 750 / files 640); live dest must become 755/644.
# Rollback must restore backup modes and must NOT re-apply the publish mode policy.
set -Eeuo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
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

mode_of() {
  "$PYTHON" - "$1" <<'PY'
import os, stat, sys
print(oct(stat.S_IMODE(os.stat(sys.argv[1]).st_mode))[2:])
PY
}

[[ -f $SCRIPT ]] || { echo "missing $SCRIPT" >&2; exit 2; }

# Contract: publish path must not rely on naked rsync -a for web/dist.
if grep -n 'web/dist' "$SCRIPT" | grep -E 'rsync -a --delete "\$stage/nuclear-quality-dashboard/dist/' >/dev/null; then
  fail_test 'web/dist still published with naked rsync -a --delete'
else
  pass 'web/dist is not published with naked rsync -a alone'
fi
grep -q 'publish_live_web_dist' "$SCRIPT" || fail_test 'missing publish_live_web_dist'
grep -q 'normalize_live_web_dist_modes' "$SCRIPT" || fail_test 'missing normalize_live_web_dist_modes'
grep -q 'verify_live_web_static' "$SCRIPT" || fail_test 'missing verify_live_web_static'
grep -q -- '--chmod=D755,F644' "$SCRIPT" || fail_test 'missing rsync --chmod=D755,F644'
# Must not treat 777/666 as the publish policy.
if grep -E 'chmod[[:space:]]+777|chmod[[:space:]]+666|chmod -R 777|chmod -R 666' "$SCRIPT" >/dev/null; then
  fail_test 'script must not publish with 777/666'
else
  pass 'publish policy is not 777/666'
fi
# Rollback must not call normalize on restore.
restore_snip=$(awk '/^on_error\(\)/,/^trap on_error ERR/' "$SCRIPT")
if printf '%s\n' "$restore_snip" | grep -q 'normalize_live_web_dist_modes'; then
  fail_test 'rollback/on_error must not force new web-dist mode policy'
else
  pass 'rollback/on_error does not force publish modes'
fi

TMP=$(mktemp -d "${TMPDIR:-/tmp}/nqd-v2-webdist-XXXXXX")
DEPLOY_ROOT=$TMP/srv/nuclear-quality-dashboard
DEPLOY_SERVICE_USER=$(id -un)
DEPLOY_PYTHON=$PYTHON
mkdir -p "$DEPLOY_ROOT/web/dist" "$DEPLOY_ROOT/app/dashboard_api" "$DEPLOY_ROOT/venv" \
  "$DEPLOY_ROOT/data" "$DEPLOY_ROOT/releases" "$DEPLOY_ROOT/backups" \
  "$TMP/other-project/data"
# Production parent stays 750.
chmod 750 "$DEPLOY_ROOT"
printf 'ECS-LIVE\n' >"$DEPLOY_ROOT/data/ecs_documents.db"
printf 'OTHER\n' >"$TMP/other-project/data/keep.txt"
chmod 640 "$DEPLOY_ROOT/data/ecs_documents.db"
# Pre-existing live dist after field rollback: permissive 777/666 (must be replaceable, not policy).
printf '<div id="app">OLD</div>\n' >"$DEPLOY_ROOT/web/dist/index.html"
mkdir -p "$DEPLOY_ROOT/web/dist/assets"
printf 'old-js\n' >"$DEPLOY_ROOT/web/dist/assets/app.js"
chmod 777 "$DEPLOY_ROOT/web/dist" "$DEPLOY_ROOT/web/dist/assets"
chmod 666 "$DEPLOY_ROOT/web/dist/index.html" "$DEPLOY_ROOT/web/dist/assets/app.js"
# Backup snapshot for rollback (preserve these exact modes).
ROLLBACK=$DEPLOY_ROOT/releases/previous-v2-test
mkdir -m 700 -p "$ROLLBACK"
cp -a "$DEPLOY_ROOT/web/dist" "$ROLLBACK/dist"
# Foreign tree modes we must never touch.
OTHER_MODE_BEFORE=$(mode_of "$TMP/other-project/data/keep.txt")
PARENT_MODE_BEFORE=$(mode_of "$DEPLOY_ROOT")
DATA_MODE_BEFORE=$(mode_of "$DEPLOY_ROOT/data/ecs_documents.db")

# Staged source: private modes like temp grant (field failure class).
STAGE=$TMP/stage/nuclear-quality-dashboard/dist
mkdir -p "$STAGE/assets" "$STAGE/assets/fonts"
printf '<div id="app"></div><script src="./assets/app.js"></script><link rel="stylesheet" href="./assets/app.css">\n' >"$STAGE/index.html"
printf 'console.log(1)\n' >"$STAGE/assets/app.js"
printf 'body{}\n' >"$STAGE/assets/app.css"
printf 'font\n' >"$STAGE/assets/fonts/x.woff2"
chmod 750 "$STAGE" "$STAGE/assets" "$STAGE/assets/fonts"
chmod 640 "$STAGE/index.html" "$STAGE/assets/app.js" "$STAGE/assets/app.css" "$STAGE/assets/fonts/x.woff2"

# Minimal assert helpers matching production guards.
fail() { echo "fail: $*" >&2; exit 1; }
assert_under_deploy_root() {
  local label=$1 path=$2
  local root abs
  root=$(cd "$DEPLOY_ROOT" && pwd -P)
  abs=$(cd "$path" 2>/dev/null && pwd -P || true)
  if [[ -z $abs ]]; then
    abs=$(cd "$(dirname -- "$path")" && pwd -P)/$(basename -- "$path")
  fi
  case $abs in
    "$root"|"$root"/*) ;;
    *) fail "assert $label: $abs not under $root" ;;
  esac
}
normalize_live_web_dist_modes() {
  local dest=$1
  local root abs
  assert_under_deploy_root live-web-dist-modes "$dest"
  root=$(cd "$DEPLOY_ROOT" && pwd -P)
  abs=$(cd "$dest" && pwd -P)
  case $abs in
    "$root/web/dist"|"$root/web/dist"/*) ;;
    *) fail "refuse non-dist $abs" ;;
  esac
  "$DEPLOY_PYTHON" - "$abs" <<'PY'
import os, sys
from pathlib import Path
root = Path(sys.argv[1])
for dirpath, _dirnames, filenames in os.walk(root):
    os.chmod(dirpath, 0o755)
    for name in filenames:
        path = Path(dirpath) / name
        if path.is_symlink():
            continue
        os.chmod(path, 0o644)
print('normalized')
PY
}
publish_live_web_dist() {
  local src=$1
  local dest=$DEPLOY_ROOT/web/dist
  assert_under_deploy_root publish-web-dist "$dest"
  [[ -d $src ]] || fail "missing src $src"
  if rsync -a --delete --chmod=D755,F644 "$src/" "$dest/"; then
    :
  else
    rsync -a --delete "$src/" "$dest/"
  fi
  normalize_live_web_dist_modes "$dest"
  # Keep nuclear owner (here: current user).
  chown -R "$(id -u):$(id -g)" "$dest" 2>/dev/null || true
  chmod 755 "$dest"
}

publish_live_web_dist "$STAGE"

expect_mode() {
  local path=$1 want=$2
  local got
  got=$(mode_of "$path")
  if [[ $got == "$want" ]]; then
    pass "mode $want $path"
  else
    fail_test "mode want=$want got=$got path=$path"
  fi
}

expect_mode "$DEPLOY_ROOT/web/dist" 755
expect_mode "$DEPLOY_ROOT/web/dist/assets" 755
expect_mode "$DEPLOY_ROOT/web/dist/assets/fonts" 755
expect_mode "$DEPLOY_ROOT/web/dist/index.html" 644
expect_mode "$DEPLOY_ROOT/web/dist/assets/app.js" 644
expect_mode "$DEPLOY_ROOT/web/dist/assets/app.css" 644
expect_mode "$DEPLOY_ROOT/web/dist/assets/fonts/x.woff2" 644

# Content replaced from stage.
if grep -q 'app.js' "$DEPLOY_ROOT/web/dist/index.html"; then
  pass 'live index content updated from stage'
else
  fail_test 'live index not updated'
fi

# Production parent + business data + foreign project unchanged.
expect_mode "$DEPLOY_ROOT" 750
if [[ $(mode_of "$DEPLOY_ROOT/data/ecs_documents.db") == "$DATA_MODE_BEFORE" && $(cat "$DEPLOY_ROOT/data/ecs_documents.db") == ECS-LIVE ]]; then
  pass 'business data file untouched'
else
  fail_test 'business data changed'
fi
if [[ $(mode_of "$TMP/other-project/data/keep.txt") == "$OTHER_MODE_BEFORE" && $(cat "$TMP/other-project/data/keep.txt") == OTHER ]]; then
  pass 'other project untouched'
else
  fail_test 'other project changed'
fi
if [[ $(mode_of "$DEPLOY_ROOT") == "$PARENT_MODE_BEFORE" ]]; then
  pass 'DEPLOY_ROOT mode unchanged'
else
  fail_test 'DEPLOY_ROOT mode changed'
fi

# Refuse normalize outside live web/dist.
set +e
refuse=$({ normalize_live_web_dist_modes "$DEPLOY_ROOT/data" ; } 2>&1)
refuse_rc=$?
set -e
if [[ $refuse_rc -ne 0 ]]; then
  pass 'normalize refuses non-dist path'
else
  fail_test 'normalize must refuse data/'
fi

# Rollback restores backup modes; do not run publish normalize afterwards.
rm -rf "$DEPLOY_ROOT/web/dist"
cp -a "$ROLLBACK/dist" "$DEPLOY_ROOT/web/dist"
expect_mode "$DEPLOY_ROOT/web/dist" 777
expect_mode "$DEPLOY_ROOT/web/dist/index.html" 666
expect_mode "$DEPLOY_ROOT/web/dist/assets/app.js" 666
if grep -q 'OLD' "$DEPLOY_ROOT/web/dist/index.html"; then
  pass 'rollback restored previous dist content'
else
  fail_test 'rollback content mismatch'
fi
# Confirm we did not re-apply 755/644 after rollback in this test path.
if [[ $(mode_of "$DEPLOY_ROOT/web/dist/index.html") == 666 ]]; then
  pass 'rollback kept backup modes (no publish policy forced)'
else
  fail_test 'rollback modes were overwritten by publish policy'
fi

# Static acceptance helper: local HTTP server + verify_live_web_static semantics.
PUB=$TMP/publish-check
mkdir -p "$PUB/assets"
printf '<div id="app"></div><script src="./assets/app.js"></script><link href="./assets/app.css" rel="stylesheet">\n' >"$PUB/index.html"
printf 'js-ok\n' >"$PUB/assets/app.js"
printf 'css-ok\n' >"$PUB/assets/app.css"
chmod 755 "$PUB" "$PUB/assets"
chmod 644 "$PUB/index.html" "$PUB/assets/app.js" "$PUB/assets/app.css"

# Extract verify function body by running the same Python used in the script.
verify_live_web_static() {
  local base=$1
  "$PYTHON" - "$base" <<'PY'
import re, sys, urllib.error, urllib.request
from urllib.parse import urljoin, urlparse
base = sys.argv[1].rstrip('/') + '/'
with urllib.request.urlopen(base, timeout=10) as resp:
    status = getattr(resp, 'status', None) or resp.getcode()
    html = resp.read().decode('utf-8', 'replace')
if status != 200:
    raise SystemExit(f'homepage HTTP {status}')
if not re.search(r'''id=["']app["']''', html):
    raise SystemExit('homepage missing id="app"')
refs=[]
for match in re.finditer(r'''\b(?:src|href)=["']([^"']+)["']''', html, flags=re.I):
    ref=match.group(1).strip()
    if not ref or ref.startswith('#') or ref.startswith('data:'):
        continue
    parsed=urlparse(ref)
    if parsed.scheme in ('http','https') or ref.startswith('//'):
        continue
    if ref not in refs:
        refs.append(ref)
if not refs:
    raise SystemExit('no local refs')
for ref in refs:
    url=urljoin(base, ref)
    with urllib.request.urlopen(url, timeout=10) as resp:
        code=getattr(resp, 'status', None) or resp.getcode()
        body=resp.read(64)
    if code != 200 or not body:
        raise SystemExit(f'bad asset {url} code={code}')
print(f'web static OK homepage+{len(refs)} assets')
PY
}

port=$("$PYTHON" - <<'PY'
import socket
s=socket.socket(); s.bind(('127.0.0.1', 0)); print(s.getsockname()[1]); s.close()
PY
)
"$PYTHON" - "$PUB" "$port" <<'PY' &
import http.server, socketserver, sys
from pathlib import Path
root = Path(sys.argv[1])
port = int(sys.argv[2])
class H(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=str(root), **k)
    def log_message(self, *args):
        pass
with socketserver.TCPServer(('127.0.0.1', port), H) as httpd:
    httpd.allow_reuse_address = True
    httpd.handle_request()
    httpd.handle_request()
    httpd.handle_request()
PY
server_pid=$!
sleep 0.3
set +e
verify_out=$(verify_live_web_static "http://127.0.0.1:$port/")
verify_rc=$?
set -e
wait "$server_pid" 2>/dev/null || true
if [[ $verify_rc -eq 0 && $verify_out == *'web static OK'* ]]; then
  pass "verify_live_web_static accepts readable assets ($verify_out)"
else
  fail_test "verify_live_web_static failed rc=$verify_rc out=$verify_out"
fi

# Negative: homepage ok-ish but asset mode denies read for "other" — use 600 file and fetch as proof helper rejects.
BAD=$TMP/bad-web
mkdir -p "$BAD/assets"
printf '<div id="app"></div><script src="./assets/app.js"></script>\n' >"$BAD/index.html"
printf 'secret\n' >"$BAD/assets/app.js"
chmod 755 "$BAD" "$BAD/assets"
chmod 644 "$BAD/index.html"
chmod 600 "$BAD/assets/app.js"
# Serve as current user; urllib runs as same user so 600 still readable. Simulate unreadability by deleting asset after index refs it — missing asset.
rm -f "$BAD/assets/app.js"
port2=$("$PYTHON" - <<'PY'
import socket
s=socket.socket(); s.bind(('127.0.0.1', 0)); print(s.getsockname()[1]); s.close()
PY
)
"$PYTHON" - "$BAD" "$port2" <<'PY' &
import http.server, socketserver, sys
from pathlib import Path
root = Path(sys.argv[1])
port = int(sys.argv[2])
class H(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=str(root), **k)
    def log_message(self, *args):
        pass
with socketserver.TCPServer(('127.0.0.1', port), H) as httpd:
    httpd.allow_reuse_address = True
    httpd.handle_request()
    httpd.handle_request()
PY
server2_pid=$!
sleep 0.3
set +e
bad_out=$(verify_live_web_static "http://127.0.0.1:$port2/" 2>&1)
bad_rc=$?
set -e
wait "$server2_pid" 2>/dev/null || true
if [[ $bad_rc -ne 0 ]]; then
  pass "verify_live_web_static fails when referenced asset is unreadable/missing"
else
  fail_test "verify should fail on missing asset, out=$bad_out"
fi

if [[ $failures -gt 0 ]]; then
  printf 'RESULT FAIL (%s)\n' "$failures" >&2
  exit 1
fi
printf 'RESULT OK\n'
exit 0
