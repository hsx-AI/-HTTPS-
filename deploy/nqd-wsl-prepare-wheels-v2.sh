#!/usr/bin/env bash
# Prepare Linux cp312 wheels inside an isolated WSL Python 3.12 environment.
# Does NOT touch any other project's Python (including AI bid-evaluation 3.11).
# Mutable paths (venv/wheel/report/uv-cache) must stay under --managed-root (nuclear work root).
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
uv_bin="${NQD_UV_BIN:-}"
uv_cache=''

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
    --uv) uv_bin=$2; shift 2 ;;
    --uv-cache) uv_cache=$2; shift 2 ;;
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
# Resolve via the longest existing ancestor so macOS /var -> /private/var and not-yet-created
# leaves (logs/, uv-cache/, wheelhouse/) still compare correctly.
assert_under_managed() {
  local label=$1 path=$2
  local root abs cur suffix parent
  [[ -d $managed_root ]] || fail "managed-root must exist as a directory: $managed_root"
  root=$(cd "$managed_root" && pwd -P)
  if [[ $path != /* ]]; then
    fail "$label must be absolute: $path"
  fi
  cur=$path
  suffix=''
  while [[ $cur != / && ! -e $cur ]]; do
    suffix="/$(basename -- "$cur")$suffix"
    cur=$(dirname -- "$cur")
  done
  if [[ -d $cur ]]; then
    parent=$(cd "$cur" && pwd -P)
    abs="$parent$suffix"
  elif [[ -e $cur ]]; then
    # Existing non-directory leaf: resolve its parent.
    parent=$(cd "$(dirname -- "$cur")" && pwd -P)
    abs="$parent/$(basename -- "$cur")"
  else
    abs=$path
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

if [[ -z $uv_cache ]]; then
  uv_cache="$managed_root/uv-cache"
fi
assert_under_managed uv-cache "$uv_cache"

ver=$("$python_bin" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])')
majmin=$("$python_bin" -c 'import sys; print("%d.%d" % sys.version_info[:2])')
[[ $majmin == "$python_version" ]] || fail "expected Python $python_version, got $ver at $python_bin"

mkdir -p "$(dirname "$venv_dir")" "$(dirname "$report")"
# Delete only wheel_dir after allowlist check; never delete venv for missing pip.
if [[ -e $wheel_dir ]]; then
  case $wheel_dir in
    "$managed_root") fail 'refused deleting managed root itself' ;;
  esac
  rm -rf "$wheel_dir"
fi
mkdir -p "$wheel_dir"

find_uv() {
  if [[ -n $uv_bin ]]; then
    [[ -x $uv_bin ]] || fail "NQD_UV_BIN / --uv 不可执行：$uv_bin（不会自动升级或安装 uv）"
    printf '%s\n' "$uv_bin"
    return 0
  fi
  local c
  for c in \
    "${HOME}/.local/bin/uv" \
    /usr/local/bin/uv \
    /opt/homebrew/bin/uv
  do
    if [[ -x $c ]]; then
      printf '%s\n' "$c"
      return 0
    fi
  done
  if command -v uv >/dev/null 2>&1; then
    command -v uv
    return 0
  fi
  return 1
}

venv_has_python() {
  [[ -x $venv_dir/bin/python ]]
}

venv_pip_ok() {
  "$venv_dir/bin/python" -m pip --version >/dev/null 2>&1
}

venv_tooling_ok() {
  venv_pip_ok || return 1
  "$venv_dir/bin/python" -c 'import pip, setuptools, wheel' >/dev/null 2>&1
}

ensure_venv_python() {
  if venv_has_python; then
    return 0
  fi
  printf 'Creating nuclear WSL venv at %s\n' "$venv_dir"
  set +e
  "$python_bin" -m venv "$venv_dir"
  local rc=$?
  set -e
  if [[ $rc -ne 0 ]] || ! venv_has_python; then
    printf 'venv with ensurepip failed (rc=%s); retrying --without-pip (system may lack ensurepip)\n' "$rc"
    "$python_bin" -m venv --without-pip "$venv_dir" || fail "无法创建 venv（含/不含 ensurepip 均失败）：$venv_dir"
  fi
  venv_has_python || fail "venv python missing after create: $venv_dir/bin/python"
}

ensure_venv_prefix_under_managed() {
  local prefix base
  prefix=$("$venv_dir/bin/python" -c 'import sys; print(sys.prefix)')
  base=$("$venv_dir/bin/python" -c 'import sys; print(sys.base_prefix)')
  assert_under_managed venv-sys.prefix "$prefix"
  printf 'venv ok: prefix=%s base_prefix=%s\n' "$prefix" "$base"
}

bootstrap_pip_with_uv() {
  local uv
  if ! uv=$(find_uv); then
    fail "venv 缺少 pip/setuptools/wheel，且未找到可用的 uv。请将 uv 安装到用户目录（例如 ~/.local/bin/uv）或设置 NQD_UV_BIN/--uv。不会修改全局 Python、不会升级 uv、不会动 AI 评标环境。"
  fi
  printf 'Bootstrapping pip/setuptools/wheel via existing uv: %s (cache=%s)\n' "$uv" "$uv_cache"
  mkdir -p "$uv_cache"
  # Field-proven: uv --no-config --cache-dir <nuclear>/uv-cache pip install --python <venv>/bin/python pip setuptools wheel
  "$uv" --no-config --cache-dir "$uv_cache" pip install \
    --python "$venv_dir/bin/python" \
    pip setuptools wheel \
    || fail "uv pip install pip setuptools wheel 失败（cache=$uv_cache）。未改动其他项目环境。"
  venv_pip_ok || fail "uv 安装后仍无法执行：$venv_dir/bin/python -m pip --version"
  "$venv_dir/bin/python" -c 'import pip, setuptools, wheel' \
    || fail 'uv 安装后仍无法 import pip/setuptools/wheel'
  "$venv_dir/bin/python" -m pip --version
}

ensure_venv_python
ensure_venv_prefix_under_managed

if venv_tooling_ok; then
  printf 'Nuclear venv already has pip/setuptools/wheel; skip upgrade\n'
else
  printf 'Nuclear venv missing pip tooling; keeping venv and bootstrapping (will not delete venv)\n'
  bootstrap_pip_with_uv
fi

# Optional test hook: stop after bootstrap without downloading wheels.
if [[ ${NQD_WSL_BOOTSTRAP_ONLY:-0} == 1 ]]; then
  printf 'WSL wheel prep bootstrap OK (NQD_WSL_BOOTSTRAP_ONLY=1)\n'
  exit 0
fi

# Reject unsupported requirement styles early (source builds / VCS / local paths).
"$venv_dir/bin/python" - "$requirements" <<'PY'
import pathlib, sys
path = pathlib.Path(sys.argv[1])
text = path.read_text(encoding='utf-8-sig')
for raw in text.splitlines():
    line = raw.replace('\ufeff', '').strip()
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
req_text = reqs.read_text(encoding='utf-8-sig')
payload = {
    'python_bin': sys.argv[4],
    'python_version': sys.argv[5],
    'platform': sys.argv[6],
    'abi': sys.argv[7],
    'requirements_file': str(reqs),
    'requirements': [ln.replace('\ufeff', '').strip() for ln in req_text.splitlines() if ln.replace('\ufeff', '').strip() and not ln.replace('\ufeff', '').strip().startswith('#')],
    'wheels': sorted(p.name for p in wheel_dir.glob('*.whl')),
    'wheel_count': len(list(wheel_dir.glob('*.whl'))),
}
report.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
print(json.dumps({'wheel_count': payload['wheel_count'], 'report': str(report)}, ensure_ascii=True))
PY

printf 'WSL wheel prep OK: %s wheels -> %s\n' "${#wheels[@]}" "$wheel_dir"
