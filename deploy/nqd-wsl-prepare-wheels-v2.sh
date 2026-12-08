#!/usr/bin/env bash
# Prepare Linux cp312 wheels inside an isolated WSL Python 3.12 environment.
# Does NOT touch any other project's Python (including AI bid-evaluation 3.11).
#
# Persistent cache (--wheel-cache, default <managed>/wheelhouse-linux-cp312):
#   Never wiped. Field-verified reuse via --find-links.
# Release staging (--wheel-dir):
#   Clean per-run directory containing only wheels selected for this requirements set.
#
# Mutable paths must stay under --managed-root (nuclear work root).
set -Eeuo pipefail

fail() { printf 'WSL wheel prep failed: %s\n' "$*" >&2; exit 1; }

requirements=''
wheel_dir=''          # release staging (clean, selected wheels only)
wheel_cache=''        # persistent nuclear cache (never wiped by this script)
report=''
python_bin="${NQD_WSL_PYTHON:-/usr/bin/python3.12}"
venv_dir=''
managed_root=''
platform="${NQD_PIP_PLATFORM:-manylinux2014_x86_64}"
abi="${NQD_PIP_ABI:-cp312}"
python_version="${NQD_PYTHON_VERSION:-3.12}"
uv_bin="${NQD_UV_BIN:-}"
uv_cache=''
pip_timeout="${NQD_PIP_TIMEOUT:-60}"
pip_retries="${NQD_PIP_RETRIES:-2}"
pip_index_url="${NQD_PIP_INDEX_URL:-https://pypi.org/simple}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --requirements) requirements=$2; shift 2 ;;
    --wheel-dir) wheel_dir=$2; shift 2 ;;
    --wheel-cache) wheel_cache=$2; shift 2 ;;
    --report) report=$2; shift 2 ;;
    --python) python_bin=$2; shift 2 ;;
    --venv) venv_dir=$2; shift 2 ;;
    --managed-root) managed_root=$2; shift 2 ;;
    --platform) platform=$2; shift 2 ;;
    --abi) abi=$2; shift 2 ;;
    --python-version) python_version=$2; shift 2 ;;
    --uv) uv_bin=$2; shift 2 ;;
    --uv-cache) uv_cache=$2; shift 2 ;;
    --pip-timeout) pip_timeout=$2; shift 2 ;;
    --pip-retries) pip_retries=$2; shift 2 ;;
    --pip-index-url) pip_index_url=$2; shift 2 ;;
    *) fail "unknown arg: $1" ;;
  esac
done

[[ -n $requirements && -f $requirements ]] || fail '--requirements file required'
[[ -n $wheel_dir ]] || fail '--wheel-dir required (release staging directory)'
[[ -n $report ]] || fail '--report required'
[[ -n $venv_dir ]] || fail '--venv required'
[[ -n $managed_root ]] || fail '--managed-root required (nuclear work root allowlist)'
[[ -x $python_bin ]] || fail "Python not executable: $python_bin (install python3.12 in this WSL distro; do not reuse other project envs)"

# Positive allowlist: path must be managed_root or a descendant (not a name blocklist).
# Resolve via the longest existing ancestor so macOS /var -> /private/var and not-yet-created
# leaves (logs/, uv-cache/, wheelhouse/, wheel-release/) still compare correctly.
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

safe_rm_managed_tree() {
  local label=$1 path=$2
  assert_under_managed "$label" "$path"
  case $path in
    "$managed_root") fail "refused deleting managed root itself ($label)" ;;
  esac
  local root
  root=$(cd "$managed_root" && pwd -P)
  local abs parent
  if [[ -d $path ]]; then
    abs=$(cd "$path" && pwd -P)
  else
    parent=$(dirname -- "$path")
    [[ -d $parent ]] || return 0
    abs="$(cd "$parent" && pwd -P)/$(basename -- "$path")"
  fi
  case $abs in
    "$root"|"$root"/*) ;;
    *) fail "refused delete $label outside managed root: $abs" ;;
  esac
  [[ $abs == "$root" ]] && fail "refused deleting managed root itself"
  rm -rf "$path"
}

assert_under_managed managed-root "$managed_root"
assert_under_managed wheel-dir "$wheel_dir"
assert_under_managed report "$report"
assert_under_managed venv "$venv_dir"

if [[ -z $wheel_cache ]]; then
  wheel_cache="$managed_root/wheelhouse-linux-cp312"
fi
assert_under_managed wheel-cache "$wheel_cache"

if [[ -z $uv_cache ]]; then
  uv_cache="$managed_root/uv-cache"
fi
assert_under_managed uv-cache "$uv_cache"

ver=$("$python_bin" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])')
majmin=$("$python_bin" -c 'import sys; print("%d.%d" % sys.version_info[:2])')
[[ $majmin == "$python_version" ]] || fail "expected Python $python_version, got $ver at $python_bin"

mkdir -p "$(dirname "$venv_dir")" "$(dirname "$report")" "$wheel_cache"

# Release staging only: clean selected-wheel directory. NEVER wipe persistent wheel_cache.
if [[ -e $wheel_dir ]]; then
  safe_rm_managed_tree wheel-dir-staging "$wheel_dir"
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

# Field-verified isolated download flags (defaults match successful site run).
# Do not use --no-deps (transitive deps required). Do not disable TLS verification.
# Do not touch global pip.conf.
pip_download_common=(
  -m pip --isolated download
  --no-cache-dir
  --only-binary=:all:
  --python-version "$python_version"
  --platform "$platform"
  --implementation cp
  --abi "$abi"
  --timeout "$pip_timeout"
  --retries "$pip_retries"
  -r "$requirements"
)

run_pip_download() {
  # Usage: run_pip_download <dest_dir> <mode: offline|online>
  local dest=$1 mode=$2
  local -a cmd
  cmd=("$venv_dir/bin/python" "${pip_download_common[@]}" -d "$dest")
  if [[ $mode == offline ]]; then
    cmd+=(--find-links "$wheel_cache" --no-index)
  else
    cmd+=(--index-url "$pip_index_url" --find-links "$wheel_cache")
  fi
  printf 'Running: %s\n' "${cmd[*]}"
  set +e
  "${cmd[@]}"
  local rc=$?
  set -e
  return "$rc"
}

reset_staging() {
  safe_rm_managed_tree wheel-dir-staging "$wheel_dir"
  mkdir -p "$wheel_dir"
}

cache_mode='unknown'
printf 'Persistent wheel cache: %s (will not be wiped)\n' "$wheel_cache"
printf 'Release staging dir: %s (selected wheels only)\n' "$wheel_dir"

printf 'Attempt 1/2: offline resolve from persistent cache into clean staging...\n'
reset_staging
if run_pip_download "$wheel_dir" offline; then
  cache_mode='cache-hit-offline'
  printf 'Cache hit: full dependency set resolved offline from persistent cache.\n'
else
  offline_rc=$?
  printf 'Cache incomplete for this requirements set (offline pip exit=%s). Filling persistent cache via network...\n' "$offline_rc"
  # Network fill goes into persistent cache; failure must not wipe it.
  set +e
  run_pip_download "$wheel_cache" online
  online_rc=$?
  set -e
  if [[ $online_rc -ne 0 ]]; then
    fail "pip download network fill failed (rc=$online_rc). Persistent cache kept at $wheel_cache. This may be network/index/TLS/timeout — not proof that no compatible wheel exists. See pip output above."
  fi
  printf 'Network fill into persistent cache OK; re-resolving selected wheels into clean staging (offline)...\n'
  reset_staging
  if ! run_pip_download "$wheel_dir" offline; then
    staging_rc=$?
    fail "pip download staging resolve failed after network fill (rc=$staging_rc). Persistent cache kept at $wheel_cache. Staging $wheel_dir left for inspection under managed root."
  fi
  cache_mode='network-fill-then-offline-stage'
fi

shopt -s nullglob
wheels=("$wheel_dir"/*.whl)
shopt -u nullglob
[[ ${#wheels[@]} -ge 1 ]] || fail "release staging has no .whl files: $wheel_dir"

"$venv_dir/bin/python" - "$requirements" "$wheel_dir" "$wheel_cache" "$report" "$python_bin" "$ver" "$platform" "$abi" "$cache_mode" <<'PY'
import json, pathlib, sys
reqs = pathlib.Path(sys.argv[1])
stage = pathlib.Path(sys.argv[2])
cache = pathlib.Path(sys.argv[3])
report = pathlib.Path(sys.argv[4])
req_text = reqs.read_text(encoding='utf-8-sig')
stage_wheels = sorted(p.name for p in stage.glob('*.whl'))
cache_wheels = sorted(p.name for p in cache.glob('*.whl')) if cache.is_dir() else []
payload = {
    'python_bin': sys.argv[5],
    'python_version': sys.argv[6],
    'platform': sys.argv[7],
    'abi': sys.argv[8],
    'cache_mode': sys.argv[9],
    'requirements_file': str(reqs),
    'requirements': [ln.replace('\ufeff', '').strip() for ln in req_text.splitlines() if ln.replace('\ufeff', '').strip() and not ln.replace('\ufeff', '').strip().startswith('#')],
    'wheel_cache': str(cache),
    'wheel_cache_count': len(cache_wheels),
    'release_wheel_dir': str(stage),
    'wheels': stage_wheels,
    'wheel_count': len(stage_wheels),
}
report.parent.mkdir(parents=True, exist_ok=True)
report.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
print(json.dumps({
    'wheel_count': payload['wheel_count'],
    'report': str(report),
    'release_wheel_dir': str(stage),
    'wheel_cache': str(cache),
    'cache_mode': payload['cache_mode'],
}, ensure_ascii=True))
PY

printf 'WSL wheel prep OK: mode=%s staging=%s (%s wheels); cache=%s preserved\n' \
  "$cache_mode" "$wheel_dir" "${#wheels[@]}" "$wheel_cache"
