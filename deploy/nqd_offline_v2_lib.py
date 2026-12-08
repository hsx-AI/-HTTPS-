#!/usr/bin/env python3
"""Offline deploy V2 helpers: filter, LF normalize, manifests, verify, env/db path resolve.

Stdlib only. Used by Windows packaging (via python), Ubuntu offline scripts, and local tests.
Does not talk to the network and never prints secret values from env files.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tarfile
from contextlib import closing
from pathlib import Path
from typing import Iterable

# Nuclear V2 upload inbox on Ubuntu. Old V1 configs may still say /tmp.
NQD_V2_REMOTE_INBOX = '/srv/nuclear-quality-dashboard/deploy-inbox'
NQD_V2_DEPLOY_ROOT = '/srv/nuclear-quality-dashboard'

TEXT_LF_SUFFIXES = {
    '.sh', '.py', '.service', '.conf', '.example', '.txt', '.json', '.md', '.yml', '.yaml', '.toml', '.ini',
}
TEXT_LF_NAMES = {
    'META.json', 'SHA256SUMS', 'DEPENDENCIES.json', 'CHECK_REPORT.json', 'requirements.txt',
}
REQUIRED_STAGE_RELATIVE = (
    'META.json',
    'SHA256SUMS',
    'DEPENDENCIES.json',
    'dashboard_api/main.py',
    'dashboard_api/requirements.txt',
    'dashboard_api/migrations.py',
    'nuclear-quality-dashboard/dist/index.html',
    'deploy/update-linux-offline-v2.sh',
    'deploy/nqd_offline_v2_lib.py',
    'deploy/nuclear-quality-dashboard-api.service',
    'deploy/nuclear-quality-dashboard.nginx.conf',
)
BLOCKED_BASENAMES = {
    'atrust_config.json',
    'ecs_login_config.json',
    'sms_relay_config.json',
    'lan_sync_config.json',
    'scheduler_config.json',
    'ecs_session_cookies.txt',
    'credentials.json',
    'atrust_current.png',
}
SECRET_NAME_RE = re.compile(r'(^|.*[._-])(password|passwd|secret|token)([._-].*|$)', re.I)
WAL_SHM_RE = re.compile(r'\.(db-wal|db-shm|sqlite3?-wal|sqlite3?-shm)$', re.I)


def rel_posix(root: Path, path: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def is_under_segment(rel: str, segment: str) -> bool:
    parts = rel.split('/')
    return segment in parts


def is_forbidden_release_file(root: Path, path: Path) -> bool:
    """Explicit path/name rules only. Never use broad Windows -Include wildcards."""
    if not path.is_file():
        return False
    rel = rel_posix(root, path)
    name = path.name
    lower = name.lower()
    ext = path.suffix.lower()

    if is_under_segment(rel, 'data'):
        return True
    if is_under_segment(rel, '.venv') or is_under_segment(rel, 'node_modules'):
        return True
    if ext in {'.db', '.sqlite', '.sqlite3', '.pdf'}:
        return True
    if WAL_SHM_RE.search(lower):
        return True
    if lower == '.env' or lower.endswith('.env'):
        return True
    if lower in BLOCKED_BASENAMES:
        return True
    if SECRET_NAME_RE.match(lower) and 'example' not in lower:
        return True
    return False


def remove_forbidden(stage_root: Path) -> list[str]:
    removed: list[str] = []
    for dirname in ('data', '.venv', 'node_modules'):
        bad = stage_root / dirname
        if bad.exists():
            shutil.rmtree(bad)
            removed.append(dirname + '/')
    for path in sorted(stage_root.rglob('*'), reverse=True):
        if path.is_file() and is_forbidden_release_file(stage_root, path):
            removed.append(rel_posix(stage_root, path))
            path.unlink()
    return removed


def should_normalize_lf(path: Path) -> bool:
    if path.name in TEXT_LF_NAMES:
        return True
    if path.suffix.lower() in TEXT_LF_SUFFIXES:
        return True
    if path.name.endswith('.conf.example') or path.name.endswith('.service'):
        return True
    return False


def normalize_lf_file(path: Path) -> bool:
    """Rewrite to UTF-8 without BOM and LF newlines. Return True if changed."""
    raw = path.read_bytes()
    if b'\x00' in raw[:1024]:
        return False
    text = raw.decode('utf-8-sig')
    normalized = text.replace('\r\n', '\n').replace('\r', '\n')
    out = normalized.encode('utf-8')
    if out != raw:
        path.write_bytes(out)
        return True
    return False


def normalize_linux_text_files(stage_root: Path) -> list[str]:
    changed: list[str] = []
    for path in stage_root.rglob('*'):
        if not path.is_file():
            continue
        if not should_normalize_lf(path):
            continue
        if normalize_lf_file(path):
            changed.append(rel_posix(stage_root, path))
    return changed


def assert_lf_no_bom(path: Path) -> None:
    raw = path.read_bytes()
    if raw.startswith(b'\xef\xbb\xbf'):
        raise SystemExit(f'BOM present after normalize: {path}')
    if b'\r' in raw:
        # Allow CR only inside binary-ish content; these paths must be pure LF.
        raise SystemExit(f'CRLF/CR remains after normalize: {path}')


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def write_sha256sums(stage_root: Path, out_name: str = 'SHA256SUMS') -> Path:
    lines: list[str] = []
    for path in sorted(p for p in stage_root.rglob('*') if p.is_file()):
        rel = rel_posix(stage_root, path)
        if rel == out_name:
            continue
        lines.append(f'{sha256_file(path)}  {rel}')
    out = stage_root / out_name
    out.write_text('\n'.join(lines) + ('\n' if lines else ''), encoding='utf-8')
    return out


def verify_sha256sums(stage_root: Path, sums_name: str = 'SHA256SUMS') -> None:
    sums = stage_root / sums_name
    if not sums.is_file():
        raise SystemExit(f'missing {sums_name}')
    for line in sums.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        digest, rel = line.split(None, 1)
        rel = rel.lstrip('*').strip()
        path = stage_root / rel
        if not path.is_file():
            raise SystemExit(f'SHA256 target missing: {rel}')
        actual = sha256_file(path)
        if actual != digest:
            raise SystemExit(f'SHA256 mismatch for {rel}: expected {digest}, got {actual}')


def _asset_refs(index_html: str) -> Iterable[str]:
    for match in re.finditer(r'''(?:src|href)=["']([^"']+)["']''', index_html):
        yield match.group(1)


def verify_stage(stage_root: Path, require_wheels: bool = True) -> None:
    stage_root = Path(stage_root)
    for rel in REQUIRED_STAGE_RELATIVE:
        path = stage_root / rel
        if not path.is_file():
            raise SystemExit(f'missing required file: {rel}')
        if path.stat().st_size <= 0 and rel != 'META.json':
            raise SystemExit(f'required file empty: {rel}')

    index = stage_root / 'nuclear-quality-dashboard/dist/index.html'
    text = index.read_text(encoding='utf-8')
    if 'id="app"' not in text and "id='app'" not in text:
        raise SystemExit('dist/index.html missing id=app')
    # Frontend must keep relative /api (no absolute AI-bid API host baked in).
    if re.search(r'''["']https?://[^"']+/api''', text):
        raise SystemExit('dist/index.html embeds absolute http(s) /api URL; keep relative /api')

    dist_root = stage_root / 'nuclear-quality-dashboard/dist'
    for asset in _asset_refs(text):
        if not asset or asset.startswith(('http://', 'https://', 'data:', '#')):
            continue
        asset_path = dist_root / asset.lstrip('/')
        if not asset_path.is_file():
            raise SystemExit(f'index.html references missing asset: {asset}')

    for path in stage_root.rglob('*'):
        if path.is_file() and is_forbidden_release_file(stage_root, path):
            raise SystemExit(f'forbidden business/credential file still present: {rel_posix(stage_root, path)}')

    offline_sh = stage_root / 'deploy/update-linux-offline-v2.sh'
    assert_lf_no_bom(offline_sh)
    lib_py = stage_root / 'deploy/nqd_offline_v2_lib.py'
    assert_lf_no_bom(lib_py)

    if require_wheels:
        wheel_dir = stage_root / 'python-wheels'
        if not wheel_dir.is_dir():
            raise SystemExit('missing python-wheels/')
        wheels = list(wheel_dir.glob('*.whl'))
        if not wheels:
            raise SystemExit('python-wheels/ has no .whl files')

    for must in (
        stage_root / 'dashboard_api/main.py',
        stage_root / 'dashboard_api/requirements.txt',
        stage_root / 'nuclear-quality-dashboard/dist/index.html',
    ):
        if not must.is_file():
            raise SystemExit(f'critical program file missing after filter: {must}')


def verify_archive(package: Path, release_name: str) -> None:
    package = Path(package)
    with tarfile.open(package, 'r:gz') as tar:
        names = [m.name.replace('\\', '/').rstrip('/') for m in tar.getmembers()]
    required = [
        f'{release_name}/META.json',
        f'{release_name}/SHA256SUMS',
        f'{release_name}/DEPENDENCIES.json',
        f'{release_name}/dashboard_api/main.py',
        f'{release_name}/dashboard_api/requirements.txt',
        f'{release_name}/dashboard_api/migrations.py',
        f'{release_name}/nuclear-quality-dashboard/dist/index.html',
        f'{release_name}/deploy/update-linux-offline-v2.sh',
        f'{release_name}/deploy/nqd_offline_v2_lib.py',
    ]
    for rel in required:
        if rel not in names:
            raise SystemExit(f'archive missing {rel}')
    if not any(n.startswith(f'{release_name}/python-wheels/') and n.endswith('.whl') for n in names):
        raise SystemExit('archive has no python-wheels/*.whl')

    # Byte-level LF check for the offline script inside the archive.
    with tarfile.open(package, 'r:gz') as tar:
        member = tar.getmember(f'{release_name}/deploy/update-linux-offline-v2.sh')
        extracted = tar.extractfile(member)
        assert extracted is not None
        raw = extracted.read()
    if raw.startswith(b'\xef\xbb\xbf') or b'\r' in raw:
        raise SystemExit('archived update-linux-offline-v2.sh still has BOM or CR bytes')


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines. Never print values to callers that log blindly."""
    values: dict[str, str] = {}
    for line in Path(path).read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        values[key.strip()] = value.strip().strip('"\'')
    return values


def resolve_db_paths(env_file: Path, deploy_root: Path) -> dict[str, str]:
    """Resolve business DB paths using the same defaults as the running app."""
    env = parse_env_file(env_file)
    ecs = env.get('ECS_DB_PATH') or str(Path(deploy_root) / 'data' / 'ecs_documents.db')
    cgn = env.get('CGN_DB_PATH') or str(Path(ecs).parent / 'cgn_documents.db')
    catalog = env.get('PLAN_CATALOG_PATH') or str(Path(ecs).parent / 'quality_plan_catalog.db')
    out = {
        'ECS_DB_PATH': ecs,
        'CGN_DB_PATH': cgn,
        'PLAN_CATALOG_PATH': catalog,
        'PLAN_CATALOG_PATH_FROM_ENV': 'PLAN_CATALOG_PATH' in env,
        'CGN_DB_PATH_FROM_ENV': 'CGN_DB_PATH' in env,
    }
    for key in ('ECS_DB_PATH', 'CGN_DB_PATH', 'PLAN_CATALOG_PATH'):
        if not Path(out[key]).is_absolute():
            raise SystemExit(f'{key} must resolve to an absolute path, got {out[key]!r}')
    return out


def normalize_req_line(line: str) -> str | None:
    line = line.strip()
    if not line or line.startswith('#'):
        return None
    if line.startswith(('-', '--')):
        raise SystemExit(f'unsupported requirements directive for offline deploy: {line}')
    if '://' in line or line.endswith('.git') or line.startswith('git+'):
        raise SystemExit(f'unsupported VCS/URL requirement for offline deploy: {line}')
    return line


def read_requirements(path: Path) -> list[str]:
    items: list[str] = []
    for raw in Path(path).read_text(encoding='utf-8').splitlines():
        item = normalize_req_line(raw)
        if item:
            items.append(item)
    if not items:
        raise SystemExit(f'no requirements in {path}')
    return items


def parse_pip_freeze(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if '==' in line:
            name, ver = line.split('==', 1)
            out[name.strip().lower().replace('_', '-')] = ver.strip()
    return out


def requirements_satisfied(requirements: list[str], installed: dict[str, str]) -> tuple[bool, list[str]]:
    missing: list[str] = []
    for item in requirements:
        if '==' not in item:
            missing.append(f'non-pinned requirement not supported for reuse check: {item}')
            continue
        name, ver = item.split('==', 1)
        key = name.strip().lower().replace('_', '-')
        have = installed.get(key)
        if have != ver.strip():
            missing.append(f'{key}: need {ver.strip()}, have {have or "missing"}')
    return (not missing, missing)


def backup_sqlite(source: Path, destination: Path) -> str:
    source = Path(source)
    destination = Path(destination)
    if not source.exists():
        raise SystemExit(f'sqlite source missing: {source}')
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise SystemExit(f'backup destination exists: {destination}')
    with closing(sqlite3.connect(str(source))) as src, closing(sqlite3.connect(str(destination))) as dst:
        src.backup(dst)
    return str(destination)


def write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def is_path_within(path: Path, root: Path) -> bool:
    """True if path is root or a descendant. Positive allowlist helper (not a name blocklist)."""
    try:
        path = Path(path).resolve()
        root = Path(root).resolve()
    except OSError:
        return False
    if path == root:
        return True
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def assert_managed_path(path: Path | str, allowed_roots: Iterable[Path | str], *, action: str) -> Path:
    """Refuse cleanup/overwrite/restore targets outside configured nuclear roots."""
    target = Path(path)
    roots = [Path(r) for r in allowed_roots]
    if not roots:
        raise SystemExit(f'refused {action}: no nuclear managed roots configured')
    for root in roots:
        if is_path_within(target, root):
            try:
                return target.resolve()
            except OSError:
                return target
    root_list = ', '.join(str(Path(r)) for r in roots)
    raise SystemExit(f'refused {action} outside nuclear managed roots ({root_list}): {target}')


def safe_rmtree(path: Path | str, allowed_roots: Iterable[Path | str]) -> None:
    target = assert_managed_path(path, allowed_roots, action='delete-tree')
    if target.exists():
        if not target.is_dir():
            raise SystemExit(f'refused delete-tree on non-directory: {target}')
        # Never delete the managed root itself—only descendants.
        for root in allowed_roots:
            if Path(target).resolve() == Path(root).resolve():
                raise SystemExit(f'refused delete of managed root itself: {target}')
        shutil.rmtree(target)


def write_lf_copy(source: Path, destination: Path, allowed_roots: Iterable[Path | str] | None = None) -> Path:
    """Copy text to destination as UTF-8 LF without BOM. Does not modify source."""
    source = Path(source)
    destination = Path(destination)
    if allowed_roots is not None:
        assert_managed_path(destination, allowed_roots, action='write-lf-copy')
    raw = source.read_bytes()
    text = raw.decode('utf-8-sig').replace('\r\n', '\n').replace('\r', '\n')
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(text.encode('utf-8'))
    return destination


def filter_ssh_extra_args_without_tty(extra_args: Iterable[str] | None) -> list[str]:
    """Remove -t/-tt and -o RequestTTY=* so a leading -T cannot be overridden."""
    if not extra_args:
        return []
    args = [str(a) for a in extra_args]
    out: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if re.fullmatch(r'-t+', arg):
            i += 1
            continue
        if arg == '-o' and i + 1 < len(args):
            opt = args[i + 1]
            if re.match(r'(?i)^RequestTTY=', opt):
                i += 2
                continue
            out.extend([arg, opt])
            i += 2
            continue
        if re.match(r'(?i)^-oRequestTTY=', arg):
            i += 1
            continue
        out.append(arg)
        i += 1
    return out


def build_readonly_probe_ssh_argv(
    *,
    target: str,
    remote_command: str,
    extra_args: Iterable[str] | None = None,
) -> list[str]:
    """Argv after ssh.exe for readonly probe: always -T, never -tt, stdout-only capture in PS."""
    return ['-T', *filter_ssh_extra_args_without_tty(extra_args), target, remote_command]


def build_sudo_stage_ssh_argv(
    *,
    target: str,
    remote_command: str,
    request_tty: bool = True,
    extra_args: Iterable[str] | None = None,
) -> list[str]:
    """Argv after ssh.exe for sudo mkdir/check/apply: keep -tt when configured."""
    args: list[str] = []
    if request_tty:
        args.append('-tt')
    if extra_args:
        args.extend(str(a) for a in extra_args)
    args.extend([target, remote_command])
    return args


def build_entry_forward_params(
    *,
    config_path: str,
    commit: str = '',
    preflight_only: bool = False,
    package_only: bool = False,
    skip_fetch: bool = False,
) -> dict:
    """Mirror of deploy/nqd-windows-entry/deploy-nqd.ps1 named-parameter splat."""
    params: dict = {'ConfigPath': config_path}
    if commit and commit.strip():
        params['Commit'] = commit
    if preflight_only:
        params['PreflightOnly'] = True
    if package_only:
        params['PackageOnly'] = True
    if skip_fetch:
        params['SkipFetch'] = True
    return params


def nuclear_server_probe_script() -> str:
    """Read-only probe for nuclear Python + venv freeze. No env/credential dumps."""
    return """set -euo pipefail
python_bin=/usr/bin/python3
if [[ -x /usr/bin/python3 ]]; then
  python_bin=/usr/bin/python3
fi
"$python_bin" - <<'PY'
import json, platform, sys
print(json.dumps({
  "python": "%d.%d.%d" % sys.version_info[:3],
  "executable": sys.executable,
  "machine": platform.machine(),
}, ensure_ascii=False))
PY
echo '---PIP---'
if [[ -x /srv/nuclear-quality-dashboard/venv/bin/python ]]; then
  /srv/nuclear-quality-dashboard/venv/bin/python -m pip list --format=freeze
else
  echo 'NQD_VENV_MISSING'
  exit 2
fi
"""


def to_lf_text(text: str) -> str:
    return text.replace('\r\n', '\n').replace('\r', '\n')


_SSH_ENCODED_PREFIX = (
    "/usr/bin/python3 -c "
    "'import base64,os,sys; os.execv(\"/bin/bash\",[\"bash\",\"-c\",base64.b64decode(sys.argv[1]).decode()])' "
)


def build_ssh_encoded_bash_command(script: str) -> str:
    """Build a single ssh remote argv: base64 LF script decoded by python3 then exec bash -c.

    Avoids bash -s stdin, nested script quoting, and GNU/BSD `base64 -d` differences.
    The returned string is ONE remote command argument; ssh must not split it further.
    `os.execv` preserves the probe script exit code (e.g. 2 when venv is missing).
    """
    lf = to_lf_text(script)
    if not lf.endswith('\n'):
        lf += '\n'
    b64 = base64.b64encode(lf.encode('utf-8')).decode('ascii')
    if any(ch.isspace() for ch in b64):
        raise SystemExit('base64 payload unexpectedly contains whitespace')
    return _SSH_ENCODED_PREFIX + b64


def decode_ssh_encoded_bash_command(command: str) -> str:
    """Test helper: recover script text that the remote python3+bash command would run."""
    text = command.strip()
    if not text.startswith(_SSH_ENCODED_PREFIX):
        raise SystemExit(f'unexpected encoded ssh command form: {command!r}')
    b64 = text[len(_SSH_ENCODED_PREFIX):].strip()
    if not re.fullmatch(r'[A-Za-z0-9+/=]+', b64):
        raise SystemExit(f'unexpected base64 payload in ssh command: {b64!r}')
    return base64.b64decode(b64).decode('utf-8')


def resolve_v2_remote_package_dir(current: str | None) -> tuple[str, bool, str]:
    """Return (path, needs_compat_migration, reason). Never allows arbitrary dirs."""
    value = (current or '').strip()
    if not value:
        return NQD_V2_REMOTE_INBOX, True, 'missing NqdRemotePackageDir; use V2 deploy-inbox'
    if value in {'/tmp', '/tmp/'}:
        return NQD_V2_REMOTE_INBOX, True, 'legacy V1 /tmp is not a nuclear V2 inbox'
    if value == NQD_V2_REMOTE_INBOX:
        return value, False, 'already V2 inbox'
    raise SystemExit(
        f'NqdRemotePackageDir must be {NQD_V2_REMOTE_INBOX} for V2; refusing {value!r} '
        f'(remote path checks stay strict; will not accept arbitrary directories)'
    )


def migrate_nqd_remote_package_dir_config_text(text: str, new_value: str = NQD_V2_REMOTE_INBOX) -> tuple[str, bool]:
    """Replace only $NqdRemotePackageDir assignments. Preserve other settings and BOM-less body."""
    body = text
    bom = ''
    if body.startswith('\ufeff'):
        bom = '\ufeff'
        body = body[1:]
    pattern = re.compile(
        r"(?m)^(?P<prefix>\s*\$NqdRemotePackageDir\s*=\s*)(?P<q>['\"])(?P<val>.*?)(?P=q)(?P<suffix>\s*(?:#.*)?)?\s*$"
    )
    found = False

    def repl(match: re.Match[str]) -> str:
        nonlocal found
        found = True
        suffix = match.group('suffix') or ''
        return f"{match.group('prefix')}'{new_value}'{suffix}"

    new_body, count = pattern.subn(repl, body)
    if count == 0:
        # Append if missing entirely.
        if not new_body.endswith('\n'):
            new_body += '\n'
        new_body += f"$NqdRemotePackageDir = '{new_value}'\n"
        return bom + new_body, True
    return bom + new_body, found or count > 0


def cmd_filter(args: argparse.Namespace) -> int:
    removed = remove_forbidden(Path(args.stage))
    print(json.dumps({'removed': removed}, ensure_ascii=False))
    return 0


def cmd_normalize_lf(args: argparse.Namespace) -> int:
    changed = normalize_linux_text_files(Path(args.stage))
    print(json.dumps({'changed': changed}, ensure_ascii=False))
    return 0


def cmd_manifest(args: argparse.Namespace) -> int:
    out = write_sha256sums(Path(args.stage), args.name)
    print(out)
    return 0


def cmd_verify_stage(args: argparse.Namespace) -> int:
    verify_stage(Path(args.stage), require_wheels=not args.allow_empty_wheels)
    verify_sha256sums(Path(args.stage))
    print('stage OK')
    return 0


def cmd_verify_archive(args: argparse.Namespace) -> int:
    verify_archive(Path(args.package), args.release_name)
    print('archive OK')
    return 0


def cmd_resolve_dbs(args: argparse.Namespace) -> int:
    print(json.dumps(resolve_db_paths(Path(args.env_file), Path(args.deploy_root)), ensure_ascii=False, indent=2))
    return 0


def cmd_compare_reqs(args: argparse.Namespace) -> int:
    reqs = read_requirements(Path(args.requirements))
    installed = parse_pip_freeze(Path(args.pip_list).read_text(encoding='utf-8'))
    ok, missing = requirements_satisfied(reqs, installed)
    print(json.dumps({'satisfied': ok, 'missing': missing, 'requirements': reqs}, ensure_ascii=False, indent=2))
    return 0 if ok else 2


def cmd_backup_sqlite(args: argparse.Namespace) -> int:
    print(backup_sqlite(Path(args.source), Path(args.destination)))
    return 0


def cmd_assert_managed(args: argparse.Namespace) -> int:
    assert_managed_path(args.path, args.root, action=args.action)
    print('managed OK')
    return 0


def cmd_safe_rmtree(args: argparse.Namespace) -> int:
    safe_rmtree(args.path, args.root)
    print('removed' if not Path(args.path).exists() else 'missing')
    return 0


def cmd_write_lf_copy(args: argparse.Namespace) -> int:
    roots = args.root or None
    out = write_lf_copy(Path(args.source), Path(args.destination), roots)
    print(out)
    return 0


def cmd_build_ssh_probe_command(args: argparse.Namespace) -> int:
    script = nuclear_server_probe_script()
    command = build_ssh_encoded_bash_command(script)
    if args.verify:
        decoded = decode_ssh_encoded_bash_command(command)
        expected = to_lf_text(script)
        if not expected.endswith('\n'):
            expected += '\n'
        if to_lf_text(decoded) != expected:
            raise SystemExit('probe command round-trip mismatch')
    print(command)
    return 0


def cmd_resolve_remote_inbox(args: argparse.Namespace) -> int:
    path, migrate, reason = resolve_v2_remote_package_dir(args.current)
    print(json.dumps({'path': path, 'migrate': migrate, 'reason': reason}, ensure_ascii=False))
    return 0


def cmd_migrate_remote_inbox_config(args: argparse.Namespace) -> int:
    src = Path(args.config)
    original = src.read_text(encoding='utf-8')
    updated, changed = migrate_nqd_remote_package_dir_config_text(original, args.new_value)
    if args.write:
        if changed and updated != original:
            backup = Path(args.backup) if args.backup else src.with_suffix(src.suffix + '.v2-compat-bak')
            backup.write_text(original, encoding='utf-8')
            src.write_text(updated, encoding='utf-8')
            print(json.dumps({'changed': True, 'backup': str(backup), 'path': args.new_value}, ensure_ascii=False))
        else:
            print(json.dumps({'changed': False, 'path': args.new_value}, ensure_ascii=False))
    else:
        print(updated, end='')
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='NQD offline deploy V2 helpers')
    sub = parser.add_subparsers(dest='command', required=True)

    p = sub.add_parser('filter-stage')
    p.add_argument('stage')
    p.set_defaults(func=cmd_filter)

    p = sub.add_parser('normalize-lf')
    p.add_argument('stage')
    p.set_defaults(func=cmd_normalize_lf)

    p = sub.add_parser('write-manifest')
    p.add_argument('stage')
    p.add_argument('--name', default='SHA256SUMS')
    p.set_defaults(func=cmd_manifest)

    p = sub.add_parser('verify-stage')
    p.add_argument('stage')
    p.add_argument('--allow-empty-wheels', action='store_true')
    p.set_defaults(func=cmd_verify_stage)

    p = sub.add_parser('verify-archive')
    p.add_argument('package')
    p.add_argument('release_name')
    p.set_defaults(func=cmd_verify_archive)

    p = sub.add_parser('resolve-dbs')
    p.add_argument('env_file')
    p.add_argument('deploy_root')
    p.set_defaults(func=cmd_resolve_dbs)

    p = sub.add_parser('compare-reqs')
    p.add_argument('requirements')
    p.add_argument('pip_list')
    p.set_defaults(func=cmd_compare_reqs)

    p = sub.add_parser('backup-sqlite')
    p.add_argument('source')
    p.add_argument('destination')
    p.set_defaults(func=cmd_backup_sqlite)

    p = sub.add_parser('assert-managed')
    p.add_argument('path')
    p.add_argument('--root', action='append', required=True)
    p.add_argument('--action', default='access')
    p.set_defaults(func=cmd_assert_managed)

    p = sub.add_parser('safe-rmtree')
    p.add_argument('path')
    p.add_argument('--root', action='append', required=True)
    p.set_defaults(func=cmd_safe_rmtree)

    p = sub.add_parser('write-lf-copy')
    p.add_argument('source')
    p.add_argument('destination')
    p.add_argument('--root', action='append', default=[])
    p.set_defaults(func=cmd_write_lf_copy)

    p = sub.add_parser('build-ssh-probe-command')
    p.add_argument('--verify', action='store_true')
    p.set_defaults(func=cmd_build_ssh_probe_command)

    p = sub.add_parser('resolve-remote-inbox')
    p.add_argument('--current', default='')
    p.set_defaults(func=cmd_resolve_remote_inbox)

    p = sub.add_parser('migrate-remote-inbox-config')
    p.add_argument('config')
    p.add_argument('--new-value', default=NQD_V2_REMOTE_INBOX)
    p.add_argument('--write', action='store_true')
    p.add_argument('--backup', default='')
    p.set_defaults(func=cmd_migrate_remote_inbox_config)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == '__main__':
    sys.exit(main())
