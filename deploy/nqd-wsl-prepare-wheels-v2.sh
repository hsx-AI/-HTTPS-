#!/usr/bin/env bash
# Prepare Linux cp312 wheels inside an isolated WSL Python 3.12 environment.
# Does NOT touch any other project's Python (including AI bid-evaluation 3.11).
# Mutable paths (venv/wheel/report) must stay under --managed-root (nuclear work root).
set -Eeuo pipefail

fail() { printf 'WSL wheel prep failed: %s\n' "$*" >&2; exit 1; }

requirements=''
wheel_dir=''
report=''
python_bin="${NQD_WSL_PYTHON:-/usr/bin/python3.12}"
venv_dir=''
managed_root=''
platform="${NQD_PIP_PLATFORM:-manylinux2014_x86_64}"
abi="${NQD_PIP_ABI:-cp312}"
python_version="${NQD_PYTHON_VERSION:-3.12}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --requirements) requirements=$2; shift 2 ;;
    --wheel-dir) wheel_dir=$2; shift 2 ;;
    --report) report=$2; shift 2 ;;
    --python) python_bin=$2; shift 2 ;;
    --venv) venv_dir=$2; shift 2 ;;
    --managed-root) managed_root=$2; shift 2 ;;
    --platform) platform=$2; shift 2 ;;
    --abi) abi=$2; shift 2 ;;
    --python-version) python_version=$2; shift 2 ;;
    *) fail "unknown arg: $1" ;;
  esac
done

[[ -n $requirements && -f $requirements ]] || fail '--requirements file required'
[[ -n $wheel_dir ]] || fail '--wheel-dir required'
[[ -n $report ]] || fail '--report required'
[[ -n $venv_dir ]] || fail '--venv required'
[[ -n $managed_root ]] || fail '--managed-root required (nuclear work root allowlist)'
[[ -x $python_bin ]] || fail "Python not executable: $python_bin (install python3.12 in this WSL distro; do not reuse other project envs)"

# Positive allowlist: path must be managed_root or a descendant (not a name blocklist).
assert_under_managed() {
  local label=$1 path=$2
  local root abs
  root=$(readlink -f "$managed_root" 2>/dev/null || realpath "$managed_root" 2>/dev/null || echo "$managed_root")
  abs=$path
  if [[ $path == /* ]]; then
    # Resolve existing prefix; keep absolute form for not-yet-created leaf.
    local parent base
    parent=$(dirname -- "$path")
    base=$(basename -- "$path")
    if [[ -d $parent ]]; then
      parent=$(cd "$parent" && pwd -P)
      abs="$parent/$base"
    fi
  else
    fail "$label must be absolute: $path"
  fi
  case $abs in
    "$root"|"$root"/*) ;;
    *) fail "refused $label outside nuclear managed root ($root): $abs" ;;
  esac
}

assert_under_managed managed-root "$managed_root"
assert_under_managed wheel-dir "$wheel_dir"
assert_under_managed report "$report"
assert_under_managed venv "$venv_dir"

ver=$("$python_bin" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])')
majmin=$("$python_bin" -c 'import sys; print("%d.%d" % sys.version_info[:2])')
[[ $majmin == "$python_version" ]] || fail "expected Python $python_version, got $ver at $python_bin"

mkdir -p "$(dirname "$venv_dir")" "$(dirname "$report")"
# Delete only after allowlist check above.
if [[ -e $wheel_dir ]]; then
  case $wheel_dir in
    "$managed_root") fail 'refused deleting managed root itself' ;;
  esac
  rm -rf "$wheel_dir"
fi
mkdir -p "$wheel_dir"

if [[ ! -x $venv_dir/bin/python ]]; then
  "$python_bin" -m venv "$venv_dir"
fi
# Use ensurepip-bundled tooling; download target wheels with platform pins.
"$venv_dir/bin/python" -m pip install --upgrade pip setuptools wheel >/dev/null

# Reject unsupported requirement styles early (source builds / VCS / local paths).
"$venv_dir/bin/python" - "$requirements" <<'PY'
import pathlib, sys
path = pathlib.Path(sys.argv[1])
for raw in path.read_text(encoding='utf-8').splitlines():
    line = raw.strip()
    if not line or line.startswith('#'):
        continue
    if line.startswith(('-', '--')) or '://' in line or line.endswith('.git') or line.startswith(('git+', 'http:', 'https:')):
        raise SystemExit(f'unsupported offline requirement line: {line}')
    if '/' in line and not line.split('==')[0].replace('_','').replace('-','').isalnum():
        if line.startswith('.') or line.startswith('/'):
            raise SystemExit(f'local path requirements are not supported offline: {line}')
print('requirements syntax OK')
PY

set +e
"$venv_dir/bin/python" -m pip download \
  -r "$requirements" \
  -d "$wheel_dir" \
  --python-version "$python_version" \
  --platform "$platform" \
  --implementation cp \
  --abi "$abi" \
  --only-binary=:all:
download_rc=$?
set -e
if [[ $download_rc -ne 0 ]]; then
  fail "pip download failed (rc=$download_rc). Dependency may lack a manylinux $abi wheel or needs a system library/source build. Stop; do not force."
fi

shopt -s nullglob
wheels=("$wheel_dir"/*.whl)
shopt -u nullglob
[[ ${#wheels[@]} -ge 1 ]] || fail 'wheel directory has no .whl files'

"$venv_dir/bin/python" - "$requirements" "$wheel_dir" "$report" "$python_bin" "$ver" "$platform" "$abi" <<'PY'
import json, pathlib, sys
reqs = pathlib.Path(sys.argv[1])
wheel_dir = pathlib.Path(sys.argv[2])
report = pathlib.Path(sys.argv[3])
payload = {
    'python_bin': sys.argv[4],
    'python_version': sys.argv[5],
    'platform': sys.argv[6],
    'abi': sys.argv[7],
    'requirements_file': str(reqs),
    'requirements': [ln.strip() for ln in reqs.read_text(encoding='utf-8').splitlines() if ln.strip() and not ln.strip().startswith('#')],
    'wheels': sorted(p.name for p in wheel_dir.glob('*.whl')),
    'wheel_count': len(list(wheel_dir.glob('*.whl'))),
}
report.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
print(json.dumps({'wheel_count': payload['wheel_count'], 'report': str(report)}, ensure_ascii=False))
PY

printf 'WSL wheel prep OK: %s wheels -> %s\n' "${#wheels[@]}" "$wheel_dir"
