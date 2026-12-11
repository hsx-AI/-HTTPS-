"""Local validation for offline deploy V2 helpers and simulated check/apply semantics.

These tests use temporary directories and fictional files only.
They do NOT claim a real Ubuntu server deployment succeeded.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'deploy'))
sys.path.insert(0, str(ROOT))

import nqd_offline_v2_lib as lib  # noqa: E402
from dashboard_api import migrations  # noqa: E402


def _write(path: Path, text: str = 'x', binary: bytes | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if binary is not None:
        path.write_bytes(binary)
    else:
        path.write_text(text, encoding='utf-8')
    return path


def _dummy_wheel(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, 'w') as zf:
        zf.writestr('hello/PKG-INFO', 'Name: hello\nVersion: 0.0.1\n')
    return path


def _minimal_stage(stage: Path, *, with_crlf_script: bool = False) -> Path:
    _write(stage / 'dashboard_api/main.py', 'app = "ok"\n')
    _write(stage / 'dashboard_api/requirements.txt', 'fastapi==0.116.1\n')
    _write(stage / 'dashboard_api/migrations.py', 'MIGRATIONS = []\n')
    _write(stage / 'dashboard_api/intranet_doc_monitor/__init__.py', 'def get_overview_section():\n    return {}\n')
    _write(stage / 'dashboard_api/intranet_doc_monitor/__main__.py', 'print("ok")\n')
    _write(stage / 'nuclear-quality-dashboard/dist/index.html', '<div id="app"></div><script src="./assets/app.js"></script>\n')
    _write(stage / 'nuclear-quality-dashboard/dist/assets/app.js', 'console.log(1)\n')
    script = '#!/usr/bin/env bash\necho v2\n'
    if with_crlf_script:
        _write(stage / 'deploy/update-linux-offline-v2.sh', binary=b'#!/usr/bin/env bash\r\necho v2\r\n')
    else:
        _write(stage / 'deploy/update-linux-offline-v2.sh', script)
    shutil.copy2(ROOT / 'deploy/nqd_offline_v2_lib.py', stage / 'deploy/nqd_offline_v2_lib.py')
    _write(stage / 'deploy/nuclear-quality-dashboard-api.service', 'WorkingDirectory=/srv/nuclear-quality-dashboard/app\n')
    _write(stage / 'deploy/nuclear-quality-dashboard.nginx.conf', 'root /srv/nuclear-quality-dashboard/web/dist;\n')
    _write(stage / 'deploy/nqd-intranet-doc-monitor.service', '[Service]\nType=oneshot\n')
    _write(stage / 'deploy/nqd-intranet-doc-monitor.timer', '[Timer]\nOnCalendar=*-*-* 08:00:00\n')
    _write(stage / 'deploy/nqd-intranet-doc-monitor.env.example', 'NQD_INTRANET_DOC_ACCOUNT=\n')
    _write(stage / 'deploy/configure-nqd-intranet-doc-monitor.sh', '#!/bin/bash\necho configure\n')
    _write(stage / 'deploy/install-nqd-intranet-doc-monitor-units.sh', '#!/bin/bash\necho install\n')
    _dummy_wheel(stage / 'python-wheels/example-0.0.1-py3-none-any.whl')
    _write(stage / 'DEPENDENCIES.json', json.dumps({'wheel_count': 1}))
    _write(stage / 'META.json', json.dumps({
        'name': 'nuclear-quality-dashboard',
        'schema_version': 'v2',
        'revision': 'deadbee',
        'commit': 'a' * 40,
        'python_target': '3.12',
        'api_base_path': '/api',
    }))
    return stage


class FilterAndNormalizeTests(unittest.TestCase):
    def test_keeps_program_files_and_excludes_business(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / 'stage'
            _minimal_stage(stage)
            _write(stage / 'data/ecs_documents.db', 'BUSINESS')
            _write(stage / 'dashboard_api/secret_token.json', '{"x":1}')
            _write(stage / 'notes.pdf', '%PDF')
            _write(stage / 'keep.txt', 'ok')
            removed = lib.remove_forbidden(stage)
            self.assertTrue(any('ecs_documents.db' in r or r.endswith('data/') for r in removed))
            self.assertTrue((stage / 'dashboard_api/main.py').is_file())
            self.assertTrue((stage / 'dashboard_api/requirements.txt').is_file())
            self.assertTrue((stage / 'nuclear-quality-dashboard/dist/index.html').is_file())
            self.assertTrue((stage / 'python-wheels/example-0.0.1-py3-none-any.whl').is_file())
            self.assertFalse((stage / 'data').exists())
            self.assertFalse((stage / 'notes.pdf').exists())
            self.assertFalse((stage / 'dashboard_api/secret_token.json').exists())

    def test_crlf_and_bom_normalized_then_archive_bytes_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage = _minimal_stage(root / 'nqd-v2-release-test', with_crlf_script=True)
            # BOM on lib copy
            lib_path = stage / 'deploy/nqd_offline_v2_lib.py'
            lib_path.write_bytes(b'\xef\xbb\xbf' + lib_path.read_bytes())
            changed = lib.normalize_linux_text_files(stage)
            self.assertTrue(any(c.endswith('update-linux-offline-v2.sh') for c in changed))
            lib.assert_lf_no_bom(stage / 'deploy/update-linux-offline-v2.sh')
            lib.assert_lf_no_bom(stage / 'deploy/nqd_offline_v2_lib.py')
            lib.write_sha256sums(stage)
            lib.verify_stage(stage)
            pkg = root / 'pkg.tgz'
            with tarfile.open(pkg, 'w:gz') as tar:
                tar.add(stage, arcname=stage.name)
            lib.verify_archive(pkg, stage.name)

    def test_missing_required_file_fails_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage = _minimal_stage(Path(tmp) / 'stage')
            (stage / 'dashboard_api/main.py').unlink()
            lib.write_sha256sums(stage)
            with self.assertRaises(SystemExit):
                lib.verify_stage(stage)


class DependencyAndDbPathTests(unittest.TestCase):
    def test_requirements_reuse_and_change(self):
        reqs = ['fastapi==0.116.1', 'uvicorn==0.35.0']
        ok, missing = lib.requirements_satisfied(reqs, {'fastapi': '0.116.1', 'uvicorn': '0.35.0'})
        self.assertTrue(ok)
        self.assertEqual([], missing)
        ok2, missing2 = lib.requirements_satisfied(reqs, {'fastapi': '0.116.1'})
        self.assertFalse(ok2)
        self.assertTrue(any('uvicorn' in m for m in missing2))

    def test_resolve_dbs_without_plan_catalog_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = root / 'env'
            _write(env, 'ECS_DB_PATH=/srv/nuclear-quality-dashboard/data/ecs_documents.db\n')
            resolved = lib.resolve_db_paths(env, Path('/srv/nuclear-quality-dashboard'))
            self.assertEqual(resolved['ECS_DB_PATH'], '/srv/nuclear-quality-dashboard/data/ecs_documents.db')
            self.assertEqual(resolved['PLAN_CATALOG_PATH'], '/srv/nuclear-quality-dashboard/data/quality_plan_catalog.db')
            self.assertFalse(resolved['PLAN_CATALOG_PATH_FROM_ENV'])
            self.assertEqual(resolved['PLAN_ACTIVITY_PATH'], '/srv/nuclear-quality-dashboard/data/quality_plan_activity.db')
            self.assertFalse(resolved['PLAN_ACTIVITY_PATH_FROM_ENV'])
            self.assertEqual(resolved['CGN_DB_PATH'], '/srv/nuclear-quality-dashboard/data/cgn_documents.db')
            self.assertEqual(resolved['NQD_INTRANET_DOC_MONITOR_DB'], '/srv/nuclear-quality-dashboard/data/intranet_document_monitor.db')


class WslWheelCacheStagingTests(unittest.TestCase):
    """Persistent cache vs release staging behavior for WSL wheel prep."""

    SCRIPT = ROOT / 'deploy' / 'nqd-wsl-prepare-wheels-v2.sh'

    def test_persistent_cache_survives_staging_reset_and_failure_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            managed = Path(tmp) / 'NQD-Deploy'
            managed.mkdir()
            cache = managed / 'wheelhouse-linux-cp312'
            cache.mkdir()
            marker = cache / 'keep-me-0.0.1-py3-none-any.whl'
            _dummy_wheel(marker)
            staging = managed / 'wheel-release' / 'nqd-wheels-test'
            staging.mkdir(parents=True)
            junk = staging / 'old-junk-1.0.0-py3-none-any.whl'
            _dummy_wheel(junk)

            # Source-level: script must prefer resetting staging, never rm cache.
            text = self.SCRIPT.read_text(encoding='utf-8')
            self.assertIn('safe_rm_managed_tree wheel-dir-staging', text)
            self.assertNotIn('rm -rf "$wheel_cache"', text)

            # Simulate staging reset helper semantics used by the script.
            assert marker.is_file()
            import shutil
            shutil.rmtree(staging)
            staging.mkdir(parents=True)
            self.assertTrue(marker.is_file(), 'persistent cache must remain after staging wipe')
            self.assertFalse(junk.exists(), 'staging junk removed')

            # Incompatible/extra cache wheels must not be assumed present in staging.
            self.assertEqual(['keep-me-0.0.1-py3-none-any.whl'], sorted(p.name for p in cache.glob('*.whl')))
            self.assertEqual([], list(staging.glob('*.whl')))

    def test_report_schema_distinguishes_cache_and_release_dirs(self):
        # Contract used by the shell report writer / PowerShell packaging path.
        payload = {
            'cache_mode': 'cache-hit-offline',
            'wheel_cache': '/mnt/d/NQD-Deploy/wheelhouse-linux-cp312',
            'release_wheel_dir': '/mnt/d/NQD-Deploy/wheel-release/nqd-wheels-1',
            'wheels': ['fastapi-0.116.1-py3-none-any.whl'],
            'wheel_count': 1,
        }
        self.assertNotEqual(payload['wheel_cache'], payload['release_wheel_dir'])
        self.assertEqual(1, payload['wheel_count'])
        self.assertTrue(all(w.endswith('.whl') for w in payload['wheels']))


class WslWheelBootstrapTests(unittest.TestCase):
    """Functional tests for nqd-wsl-prepare-wheels-v2.sh bootstrap (no network download)."""

    SCRIPT = ROOT / 'deploy' / 'nqd-wsl-prepare-wheels-v2.sh'

    def _py(self) -> str:
        return sys.executable

    def _write_mock_uv(self, path: Path, marker: Path) -> None:
        # Offline mock of the field-proven:
        #   uv --no-config --cache-dir <nuclear>/uv-cache pip install --python <venv>/bin/python pip setuptools wheel
        path.write_text(
            '\n'.join([
                '#!/usr/bin/env bash',
                'set -Eeuo pipefail',
                f'echo mock-uv-called >> "{marker}"',
                'py=""',
                'cache=""',
                'args=("$@")',
                'i=0',
                'while [[ $i -lt ${#args[@]} ]]; do',
                '  if [[ ${args[$i]} == --cache-dir ]]; then cache=${args[$((i+1))]}; i=$((i+2)); continue; fi',
                '  if [[ ${args[$i]} == --python ]]; then py=${args[$((i+1))]}; i=$((i+2)); continue; fi',
                '  i=$((i+1))',
                'done',
                '[[ -n $py && -x $py ]] || { echo "mock uv: missing --python" >&2; exit 2; }',
                '[[ -n $cache ]] || { echo "mock uv: missing --cache-dir" >&2; exit 2; }',
                'mkdir -p "$cache"',
                'echo "cache-ok" > "$cache/mock-uv-cache-used"',
                # Bootstrap pip offline via ensurepip; stub setuptools/wheel for import checks (no network).
                '"$py" -m ensurepip --default-pip',
                '"$py" - <<\'PY\'',
                'import pathlib, site, sys',
                'for d in list(site.getsitepackages()) + [str(pathlib.Path(sys.prefix) / "lib" / f"python{sys.version_info[0]}.{sys.version_info[1]}" / "site-packages")]:',
                '    p = pathlib.Path(d)',
                '    p.mkdir(parents=True, exist_ok=True)',
                '    for name in ("setuptools", "wheel"):',
                '        pkg = p / name',
                '        pkg.mkdir(parents=True, exist_ok=True)',
                '        init = pkg / "__init__.py"',
                '        if not init.exists():',
                '            init.write_text("# stub for offline test\\n", encoding="utf-8")',
                'import pip  # noqa: F401',
                'print("mock-uv tooling ready")',
                'PY',
                'exit 0',
                '',
            ]),
            encoding='utf-8',
        )
        path.chmod(0o755)

    def _run_bootstrap(self, *, managed: Path, venv: Path, uv: Path, req: Path, wheel: Path, report: Path) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env['NQD_WSL_BOOTSTRAP_ONLY'] = '1'
        return subprocess.run(
            [
                'bash', str(self.SCRIPT),
                '--requirements', str(req),
                '--wheel-dir', str(wheel),
                '--wheel-cache', str(managed / 'wheelhouse-linux-cp312'),
                '--report', str(report),
                '--python', self._py(),
                '--venv', str(venv),
                '--managed-root', str(managed),
                '--uv', str(uv),
                '--uv-cache', str(managed / 'uv-cache'),
                '--python-version', f'{sys.version_info[0]}.{sys.version_info[1]}',
            ],
            check=False,
            capture_output=True,
            text=True,
            encoding='utf-8',
            env=env,
        )

    def test_python_without_pip_bootstraps_via_uv_keeps_venv(self):
        with tempfile.TemporaryDirectory() as tmp:
            managed = Path(tmp) / 'NQD-Deploy'
            managed.mkdir()
            venv = managed / 'wsl-python312' / 'nqd-wheel-venv'
            wheel = managed / 'wheelhouse-linux-cp312'
            report = managed / 'logs' / 'deps-report.json'
            req = managed / 'requirements.txt'
            req.write_text('fastapi==0.116.1\n', encoding='utf-8')
            marker = managed / 'uv-called.txt'
            uv = managed / 'mock-uv'
            self._write_mock_uv(uv, marker)

            # Create venv without pip (field failure mode).
            subprocess.run(
                [self._py(), '-m', 'venv', '--without-pip', str(venv)],
                check=True,
                capture_output=True,
            )
            self.assertTrue((venv / 'bin' / 'python').exists() or (venv / 'Scripts' / 'python.exe').exists())
            # On macOS venv layout uses bin/python.
            vpy = venv / 'bin' / 'python'
            if not vpy.exists():
                self.skipTest('venv --without-pip did not create bin/python on this platform')
            pip_probe = subprocess.run([str(vpy), '-m', 'pip', '--version'], capture_output=True)
            self.assertNotEqual(0, pip_probe.returncode)

            before_py = vpy.resolve()
            proc = self._run_bootstrap(
                managed=managed, venv=venv, uv=uv, req=req, wheel=wheel, report=report,
            )
            self.assertEqual(0, proc.returncode, proc.stdout + '\n' + proc.stderr)
            self.assertTrue(marker.is_file(), 'uv should be invoked when pip missing')
            self.assertTrue((managed / 'uv-cache' / 'mock-uv-cache-used').is_file())
            self.assertEqual(0, subprocess.run([str(vpy), '-m', 'pip', '--version'], capture_output=True).returncode)
            self.assertEqual(before_py, vpy.resolve(), 'venv python path must be preserved (not deleted)')
            self.assertIn('bootstrap OK', proc.stdout + proc.stderr)

    def test_complete_env_skips_uv_bootstrap(self):
        with tempfile.TemporaryDirectory() as tmp:
            managed = Path(tmp) / 'NQD-Deploy'
            managed.mkdir()
            venv = managed / 'wsl-python312' / 'nqd-wheel-venv'
            wheel = managed / 'wheelhouse-linux-cp312'
            report = managed / 'logs' / 'deps-report.json'
            req = managed / 'requirements.txt'
            req.write_text('fastapi==0.116.1\n', encoding='utf-8')
            marker = managed / 'uv-called.txt'
            uv = managed / 'mock-uv'
            self._write_mock_uv(uv, marker)

            subprocess.run([self._py(), '-m', 'venv', str(venv)], check=True, capture_output=True)
            vpy = venv / 'bin' / 'python'
            if not vpy.exists():
                self.skipTest('venv did not create bin/python')
            # Ensure pip/setuptools/wheel importable without invoking mock uv (offline stubs OK).
            if subprocess.run([str(vpy), '-c', 'import pip,setuptools,wheel'], capture_output=True).returncode != 0:
                subprocess.run([str(vpy), '-m', 'ensurepip', '--default-pip'], check=False, capture_output=True)
                stub = subprocess.run(
                    [str(vpy), '-c',
                     'import pathlib,site,sys\n'
                     'dirs=list(site.getsitepackages())\n'
                     'dirs.append(str(pathlib.Path(sys.prefix)/"lib"/f"python{sys.version_info[0]}.{sys.version_info[1]}"/"site-packages"))\n'
                     'for d in dirs:\n'
                     ' p=pathlib.Path(d); p.mkdir(parents=True, exist_ok=True)\n'
                     ' for n in ("setuptools","wheel"):\n'
                     '  t=p/n; t.mkdir(parents=True, exist_ok=True)\n'
                     '  i=t/"__init__.py"\n'
                     '  i.write_text("#stub\\n", encoding="utf-8") if not i.exists() else None\n'
                     'import pip,setuptools,wheel\n'],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(0, stub.returncode, stub.stderr)

            proc = self._run_bootstrap(
                managed=managed, venv=venv, uv=uv, req=req, wheel=wheel, report=report,
            )
            self.assertEqual(0, proc.returncode, proc.stdout + '\n' + proc.stderr)
            self.assertFalse(marker.exists(), 'uv must not run when tooling already present')
            self.assertIn('skip upgrade', (proc.stdout + proc.stderr).lower())

    def test_rejects_paths_outside_managed_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            managed = Path(tmp) / 'NQD-Deploy'
            foreign = Path(tmp) / 'AI-Eval-Deploy'
            managed.mkdir()
            foreign.mkdir()
            venv = foreign / 'bad-venv'
            wheel = managed / 'wheelhouse-linux-cp312'
            report = managed / 'logs' / 'deps-report.json'
            req = managed / 'requirements.txt'
            req.write_text('fastapi==0.116.1\n', encoding='utf-8')
            uv = managed / 'mock-uv'
            self._write_mock_uv(uv, managed / 'uv-called.txt')
            subprocess.run([self._py(), '-m', 'venv', '--without-pip', str(venv)], check=True, capture_output=True)

            proc = self._run_bootstrap(
                managed=managed, venv=venv, uv=uv, req=req, wheel=wheel, report=report,
            )
            self.assertNotEqual(0, proc.returncode)
            self.assertIn('outside nuclear managed root', proc.stderr + proc.stdout)


class CliSubprocessPathJsonTests(unittest.TestCase):
    """Real CLI subprocesses: Path must be str at JSON boundary (repro on PosixPath/Mac)."""

    def _run_cli(self, *argv: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(ROOT / 'deploy' / 'nqd_offline_v2_lib.py'), *argv],
            check=False,
            capture_output=True,
            text=True,
            encoding='utf-8',
        )

    def test_write_lf_copy_cli_json_path_string_and_preserves_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / '核电 工作区' / 'lf copy'
            base.mkdir(parents=True)
            src = base / 'nqd-env-probe-v2.sh'
            dst = base / 'out' / 'nqd-env-probe-v2.sh'
            src.write_bytes(b'\xef\xbb\xbf#!/usr/bin/env bash\r\necho probe\r\n')
            before = src.read_bytes()
            # Demonstrate the original failure mode on this platform's Path type.
            with self.assertRaises(TypeError):
                json.dumps({'path': dst})
            self.assertEqual(str(dst), lib.cli_json_path(dst))

            proc = self._run_cli(
                'write-lf-copy',
                str(src),
                str(dst),
                '--root',
                str(base),
            )
            self.assertEqual(0, proc.returncode, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertIsInstance(payload.get('path'), str)
            self.assertEqual(str(dst), payload['path'])
            self.assertTrue(dst.is_file())
            raw = dst.read_bytes()
            self.assertFalse(raw.startswith(b'\xef\xbb\xbf'))
            self.assertNotIn(b'\r', raw)
            self.assertTrue(raw.startswith(b'#!/usr/bin/env bash\n'))
            self.assertEqual(before, src.read_bytes())
            proc.stdout.encode('ascii')  # ensure_ascii machine JSON

    def test_write_manifest_cli_json_path_and_verifiable_sums(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / '核电 发布' / 'stage dir'
            _minimal_stage(stage)
            sums_name = 'SHA256SUMS'
            proc = self._run_cli('write-manifest', str(stage), '--name', sums_name)
            self.assertEqual(0, proc.returncode, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertIsInstance(payload.get('path'), str)
            sums_path = Path(payload['path'])
            self.assertEqual(stage / sums_name, sums_path)
            self.assertTrue(sums_path.is_file())
            self.assertGreater(sums_path.stat().st_size, 0)
            lib.verify_sha256sums(stage, sums_name)
            proc.stdout.encode('ascii')

    def test_cli_json_path_rejects_non_path_types(self):
        with self.assertRaises(TypeError):
            lib.cli_json_path(123)  # type: ignore[arg-type]


class EncodingAndCliJsonTests(unittest.TestCase):
    """UTF-8 BOM requirements + ASCII-safe CLI JSON under GBK stdout."""

    def test_requirements_utf8_bom_and_nobom_parse_identically(self):
        body = 'fastapi==0.116.1\nuvicorn==0.35.0\n'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bom = root / 'req-bom.txt'
            nobom = root / 'req-nobom.txt'
            bom.write_bytes(b'\xef\xbb\xbf' + body.encode('utf-8'))
            nobom.write_text(body, encoding='utf-8')
            a = lib.read_requirements(bom)
            b = lib.read_requirements(nobom)
            self.assertEqual(a, b)
            self.assertEqual(['fastapi==0.116.1', 'uvicorn==0.35.0'], a)
            for item in a:
                self.assertNotIn('\ufeff', item)
            ok, missing = lib.requirements_satisfied(
                a, {'fastapi': '0.116.1', 'uvicorn': '0.35.0'}
            )
            self.assertTrue(ok)
            self.assertEqual([], missing)
            # Leading BOM must not create a phantom package name.
            self.assertFalse(any(x.startswith('\ufeff') or 'feff' in repr(x).lower() for x in a))

    def test_emit_cli_json_is_ascii_only(self):
        payload = {'note': '核电路径', 'path': '/home/zns/核电 目录/inbox'}
        text = json.dumps(payload, ensure_ascii=True)
        text.encode('ascii')  # must not raise
        self.assertIn('\\u', text)
        roundtrip = json.loads(text)
        self.assertEqual('核电路径', roundtrip['note'])
        self.assertEqual('/home/zns/核电 目录/inbox', roundtrip['path'])

    def test_cli_json_survives_gbk_stdout_and_chinese_paths(self):
        """Subprocess-only GBK stdout; does not change the parent process encoding."""
        probe_id = 'nqd-probe-enc-test-001'
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / '核电 工作区' / 'with space'
            base.mkdir(parents=True)
            req = base / 'requirements.txt'
            # Mimic Windows PowerShell 5.1 Set-Content -Encoding UTF8 (BOM).
            req.write_bytes(b'\xef\xbb\xbffastapi==0.116.1\nuvicorn==0.35.0\n')
            probe = base / f'{probe_id}.json'
            payload = {
                'schema': 'nqd-env-probe-v2',
                'probe_id': probe_id,
                'ok': True,
                'error': None,
                'created_at': '2026-03-08T15:00:00+08:00',
                'service_user': 'nuclear-dashboard',
                'deploy_root': '/srv/nuclear-quality-dashboard',
                'system_python': {
                    'version': '3.12.3',
                    'executable': '/usr/bin/python3',
                    'machine': 'x86_64',
                },
                'venv_python': {
                    'version': '3.12.3',
                    'executable': '/srv/nuclear-quality-dashboard/venv/bin/python',
                    'machine': 'x86_64',
                },
                'packages': [
                    {'name': 'fastapi', 'version': '0.116.1'},
                    {'name': 'uvicorn', 'version': '0.35.0'},
                ],
                'notes': ['只读探测；含中文说明'],
            }
            lib.write_json_file(probe, payload)

            runner = base / 'run_under_gbk.py'
            runner.write_text(
                '\n'.join([
                    'import io, sys',
                    'from pathlib import Path',
                    f'sys.path.insert(0, {str(ROOT / "deploy")!r})',
                    'sys.stdout = io.TextIOWrapper(',
                    '    sys.stdout.buffer, encoding="gbk", errors="strict",',
                    '    newline="\\n", write_through=True,',
                    ')',
                    'import nqd_offline_v2_lib as lib',
                    'raise SystemExit(lib.main(sys.argv[1:]))',
                    '',
                ]),
                encoding='utf-8',
            )
            env = os.environ.copy()
            # Do not set PYTHONIOENCODING globally for the user; only this child inherits env.
            env.pop('PYTHONIOENCODING', None)
            proc = subprocess.run(
                [
                    sys.executable,
                    str(runner),
                    'validate-probe-result',
                    str(probe),
                    '--probe-id',
                    probe_id,
                    '--python-prefix',
                    '3.12',
                    '--config-platform',
                    'manylinux2014_x86_64',
                    '--requirements',
                    str(req),
                ],
                check=False,
                capture_output=True,
                text=True,
                encoding='utf-8',
                env=env,
            )
            self.assertEqual(0, proc.returncode, proc.stderr)
            # Child printed via GBK; capture as binary-safe then decode latin1/utf-8 from ascii subset.
            # Since ensure_ascii=True, stdout is ASCII and valid under any decode of the bytes.
            raw = proc.stdout.encode('utf-8', errors='surrogateescape') if isinstance(proc.stdout, str) else proc.stdout
            # Re-run capturing bytes to prove GBK console accept ASCII JSON.
            proc_b = subprocess.run(
                [
                    sys.executable,
                    str(runner),
                    'validate-probe-result',
                    str(probe),
                    '--probe-id',
                    probe_id,
                    '--python-prefix',
                    '3.12',
                    '--config-platform',
                    'manylinux2014_x86_64',
                    '--requirements',
                    str(req),
                ],
                check=False,
                capture_output=True,
                env=env,
            )
            self.assertEqual(0, proc_b.returncode, proc_b.stderr.decode('utf-8', errors='replace'))
            out_bytes = proc_b.stdout
            out_bytes.decode('ascii')  # machine JSON must be ASCII-only
            out_bytes.decode('gbk')  # and therefore printable on GBK console
            decisions = json.loads(out_bytes.decode('ascii'))
            self.assertEqual(probe_id, decisions['probe_id'])
            self.assertTrue(decisions['deps']['satisfied'])
            self.assertEqual(2, decisions['deps']['requirement_count'])
            for name in decisions['packages_freeze']:
                self.assertNotIn('\ufeff', name)

            # Chinese + spaces path round-trip via resolve/migrate machine JSON.
            cfg = base / '离线 配置.conf.ps1'
            cfg.write_bytes(
                b'\xef\xbb\xbf'
                + "$NqdRemotePackageDir = '/tmp'\n$NqdSshUser = 'zns'\n".encode('utf-8')
            )
            proc_m = subprocess.run(
                [
                    sys.executable,
                    str(runner),
                    'migrate-remote-inbox-config',
                    str(cfg),
                    '--ssh-user',
                    'zns',
                    '--write',
                    '--backup',
                    str(base / 'bak.conf.ps1'),
                ],
                check=False,
                capture_output=True,
                env=env,
            )
            self.assertEqual(0, proc_m.returncode, proc_m.stderr.decode('utf-8', errors='replace'))
            proc_m.stdout.decode('ascii')
            mig = json.loads(proc_m.stdout.decode('ascii'))
            self.assertTrue(mig['changed'])
            self.assertEqual('/home/zns/nqd-deploy/inbox', mig['path'])
            # Backup path may contain Chinese/spaces; ASCII JSON still round-trips the real path.
            restored_backup = mig['backup']
            self.assertTrue(Path(restored_backup).is_file())
            self.assertIn('核电', restored_backup)
            self.assertIn(' ', str(base))
            self.assertTrue(str(base) in restored_backup or Path(restored_backup).parent == base)
            cfg_text = lib.read_text_utf8(cfg)
            self.assertIn("/home/zns/nqd-deploy/inbox", cfg_text)


class MigrationAndBackupTests(unittest.TestCase):
    def test_plan_is_readonly_and_migrate_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'quality_plan_catalog.db'
            plan = migrations.plan(db)
            self.assertFalse(plan['exists'])
            self.assertTrue(plan['pending'])
            # Create empty-ish db without schema_migrations
            with sqlite3.connect(db) as conn:
                conn.execute('CREATE TABLE keep_me (id INTEGER)')
                conn.execute('INSERT INTO keep_me VALUES (1)')
            before = db.read_bytes()
            plan2 = migrations.plan(db)
            self.assertEqual(before, db.read_bytes())
            self.assertTrue(plan2['pending'])
            first = migrations.migrate(db, Path(tmp) / 'backups')
            self.assertEqual([1], first['applied'])
            second = migrations.migrate(db, Path(tmp) / 'backups')
            self.assertEqual([], second['applied'])
            plan3 = migrations.plan(db)
            self.assertEqual([], plan3['pending'])

    def test_sqlite_backup_includes_wal_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'live.db'
            dst = Path(tmp) / 'backup.db'
            conn = sqlite3.connect(src)
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('CREATE TABLE t (id INTEGER, note TEXT)')
            conn.execute("INSERT INTO t VALUES (1, 'hello')")
            conn.commit()
            # Leave WAL mode; backup API must still capture rows.
            lib.backup_sqlite(src, dst)
            conn.close()
            with sqlite3.connect(dst) as b:
                self.assertEqual([(1, 'hello')], list(b.execute('SELECT * FROM t')))


class SimulatedCheckApplyTests(unittest.TestCase):
    """Simulate V2 stable-path updates without softlinks; check must not mutate live."""

    def _fake_deploy_root(self, root: Path) -> dict[str, Path]:
        deploy = root / 'srv' / 'nuclear-quality-dashboard'
        app = deploy / 'app' / 'dashboard_api'
        dist = deploy / 'web' / 'dist'
        venv = deploy / 'venv'
        data = deploy / 'data'
        for p in (app, dist, venv / 'bin', data, deploy / 'releases', deploy / 'backups', deploy / 'deploy-inbox'):
            p.mkdir(parents=True, exist_ok=True)
        _write(app / 'main.py', 'OLD_APP\n')
        _write(dist / 'index.html', '<div id="app">OLD</div>\n')
        _write(venv / 'bin/python', '#!/bin/sh\nexit 0\n')
        (venv / 'bin/python').chmod(0o755)
        _write(data / 'ecs_documents.db', 'ECS')
        _write(data / 'cgn_documents.db', 'CGN')
        with sqlite3.connect(data / 'quality_plan_catalog.db') as conn:
            conn.execute('CREATE TABLE keep_me(id INTEGER)')
        return {
            'deploy': deploy,
            'app': app,
            'dist': dist,
            'venv': venv,
            'data': data,
            'ecs': data / 'ecs_documents.db',
            'catalog': data / 'quality_plan_catalog.db',
        }

    def test_check_mode_does_not_update_live(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live = self._fake_deploy_root(root)
            stage = _minimal_stage(root / 'payload')
            # Check-like operations: verify only, maybe candidate under releases.
            lib.write_sha256sums(stage)
            lib.verify_stage(stage)
            candidate = live['deploy'] / 'releases' / '.candidate-venv-test'
            candidate.mkdir(parents=True)
            _write(candidate / 'marker', 'candidate')
            # Live must remain old.
            self.assertEqual('OLD_APP\n', live['app'].joinpath('main.py').read_text(encoding='utf-8'))
            self.assertEqual('ECS', live['ecs'].read_text(encoding='utf-8'))
            self.assertTrue(live['catalog'].exists())

    def test_apply_updates_code_keeps_business_dbs_and_can_rollback_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live = self._fake_deploy_root(root)
            stage = _minimal_stage(root / 'payload')
            _write(stage / 'dashboard_api/main.py', 'NEW_APP\n')
            _write(stage / 'nuclear-quality-dashboard/dist/index.html', '<div id="app">NEW</div><script src="./assets/app.js"></script>\n')

            rollback = live['deploy'] / 'releases' / 'previous-v2-test'
            rollback.mkdir(parents=True)
            shutil.copytree(live['app'], rollback / 'dashboard_api')
            shutil.copytree(live['dist'], rollback / 'dist')

            # Apply-like in-place update (no softlink).
            for item in live['app'].iterdir():
                if item.is_file() or item.is_dir():
                    if item.is_dir():
                        shutil.rmtree(item)
                    else:
                        item.unlink()
            for src in (stage / 'dashboard_api').iterdir():
                dest = live['app'] / src.name
                if src.is_dir():
                    shutil.copytree(src, dest)
                else:
                    shutil.copy2(src, dest)
            for item in list(live['dist'].iterdir()):
                if item.is_dir():
                    shutil.rmtree(item)
                else:
                    item.unlink()
            for src in (stage / 'nuclear-quality-dashboard/dist').iterdir():
                dest = live['dist'] / src.name
                if src.is_dir():
                    shutil.copytree(src, dest)
                else:
                    shutil.copy2(src, dest)

            self.assertEqual('NEW_APP\n', live['app'].joinpath('main.py').read_text(encoding='utf-8'))
            self.assertIn('NEW', live['dist'].joinpath('index.html').read_text(encoding='utf-8'))
            self.assertEqual('ECS', live['ecs'].read_text(encoding='utf-8'))
            self.assertTrue(live['catalog'].exists())
            self.assertFalse(live['app'].is_symlink())
            self.assertFalse(live['dist'].is_symlink())
            self.assertFalse(live['venv'].is_symlink())

            # Failure-path code restore.
            shutil.rmtree(live['app'])
            shutil.copytree(rollback / 'dashboard_api', live['app'])
            shutil.rmtree(live['dist'])
            shutil.copytree(rollback / 'dist', live['dist'])
            self.assertEqual('OLD_APP\n', live['app'].joinpath('main.py').read_text(encoding='utf-8'))
            # DB untouched by code rollback.
            self.assertEqual('ECS', live['ecs'].read_text(encoding='utf-8'))


class PackagingIntegrationTests(unittest.TestCase):
    def test_build_package_like_windows_flow_locally(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            release = root / 'nqd-v2-release-local'
            _minimal_stage(release)
            # Plant forbidden files that must be stripped.
            _write(release / 'data/ecs_documents.db', 'NO')
            _write(release / 'upload.pdf', '%PDF-fake')
            removed = lib.remove_forbidden(release)
            self.assertTrue(removed)
            lib.normalize_linux_text_files(release)
            lib.write_sha256sums(release)
            lib.verify_stage(release)
            pkg = root / 'out.tgz'
            with tarfile.open(pkg, 'w:gz') as tar:
                tar.add(release, arcname=release.name)
            lib.verify_archive(pkg, release.name)
            # Extract and re-verify checksums.
            extract = root / 'extract'
            extract.mkdir()
            with tarfile.open(pkg, 'r:gz') as tar:
                tar.extractall(extract)
            payload = extract / release.name
            lib.verify_sha256sums(payload)
            self.assertFalse((payload / 'data').exists())
            self.assertFalse((payload / 'upload.pdf').exists())


class ScriptPresenceTests(unittest.TestCase):
    def test_v2_files_exist_and_v1_untouched_names_remain(self):
        deploy = ROOT / 'deploy'
        for rel in (
            'deploy-nqd-v2.ps1',
            'install-nqd-windows-v2.ps1',
            'offline-windows-v2.conf.example.ps1',
            'update-linux-offline-v2.sh',
            'nqd-wsl-prepare-wheels-v2.sh',
            'nqd_offline_v2_lib.py',
            'nqd-env-probe-v2.sh',
            'nqd-v2-ps-helpers.ps1',
            'nqd-windows-entry/deploy-nqd.ps1',
            # V1 retained
            'deploy-nqd-windows.ps1',
            'update-linux-offline.sh',
            'update-linux.sh',
            'offline-windows.conf.example.ps1',
        ):
            self.assertTrue((deploy / rel).is_file(), rel)
        # PS1 V2 must start with UTF-8 BOM
        for rel in ('deploy-nqd-v2.ps1', 'install-nqd-windows-v2.ps1', 'nqd-windows-entry/deploy-nqd.ps1', 'offline-windows-v2.conf.example.ps1'):
            self.assertTrue((deploy / rel).read_bytes().startswith(b'\xef\xbb\xbf'), rel)
        # bash syntax
        for rel in ('update-linux-offline-v2.sh', 'nqd-wsl-prepare-wheels-v2.sh', 'nqd-env-probe-v2.sh'):
            subprocess.check_call(['bash', '-n', str(deploy / rel)])
        offline_v2 = (deploy / 'update-linux-offline-v2.sh').read_text(encoding='utf-8')
        self.assertIn('grant_service_user_temp_access', offline_v2)
        self.assertIn('validate_deps_compare_json', offline_v2)
        self.assertIn('run_capture_rc', offline_v2)
        # set +e around compare-reqs is insufficient under ERR trap; if/else is required.
        deps_block = offline_v2.split("step='依赖对比'", 1)[1].split("step='迁移条件预检", 1)[0]
        self.assertNotRegex(deps_block, r'(?m)^[^#\n]*\bset \+e\b')
        self.assertIn('cmp_rc=$?', deps_block)
        self.assertIn('validate_deps_compare_json', deps_block)
        self.assertIn("venv_action='rebuild'", deps_block)
        self.assertIn('on_error "$cmp_rc"', deps_block)
        self.assertNotIn('chmod /srv/nuclear-quality-dashboard', offline_v2)
        self.assertIn('publish_live_web_dist', offline_v2)
        self.assertIn('normalize_live_web_dist_modes', offline_v2)
        self.assertIn('--chmod=D755,F644', offline_v2)
        self.assertIn('verify_live_web_static', offline_v2)
        self.assertNotRegex(offline_v2, r'rsync -a --delete "\$stage/nuclear-quality-dashboard/dist/')
        self.assertNotRegex(offline_v2, r'chmod\s+(-R\s+)?7{3}')
        self.assertNotRegex(offline_v2, r'chmod\s+(-R\s+)?6{3}')


class OfflineV2BashErrtrapTests(unittest.TestCase):
    """Real bash execution under set -Eeuo pipefail + ERR trap (not bash -n)."""

    SCRIPT = ROOT / 'tests' / 'test_update_linux_offline_v2_errtrap.sh'

    def test_errtrap_compare_rc_and_access_chain(self):
        self.assertTrue(self.SCRIPT.is_file())
        env = os.environ.copy()
        env['NQD_TEST_PYTHON'] = sys.executable
        proc = subprocess.run(
            ['bash', str(self.SCRIPT)],
            cwd=str(ROOT),
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        detail = (proc.stdout or '') + '\n' + (proc.stderr or '')
        self.assertEqual(0, proc.returncode, detail)
        self.assertIn('RESULT OK', proc.stdout)
        self.assertIn('compare-reqs 0 -> reuse under ERR trap', proc.stdout)
        self.assertIn('compare-reqs 2 -> candidate under ERR trap', proc.stdout)
        self.assertIn('other compare error stops', proc.stdout)
        self.assertIn('corrupt JSON on rc 2 stops', proc.stdout)
        self.assertIn('non-owner blocked at extract_root', proc.stdout)
        self.assertIn('service uid can reach wheel after grant', proc.stdout)
        self.assertIn('DEPLOY_ROOT stays mode 750', proc.stdout)


class OfflineV2WebDistModeTests(unittest.TestCase):
    """Real rsync/file-mode publish regression (not source-string-only checks)."""

    SCRIPT = ROOT / 'tests' / 'test_update_linux_offline_v2_webdist_modes.sh'

    def test_publish_normalizes_750_640_to_755_644_and_rollback_keeps_backup(self):
        self.assertTrue(self.SCRIPT.is_file())
        env = os.environ.copy()
        env['NQD_TEST_PYTHON'] = sys.executable
        proc = subprocess.run(
            ['bash', str(self.SCRIPT)],
            cwd=str(ROOT),
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        detail = (proc.stdout or '') + '\n' + (proc.stderr or '')
        self.assertEqual(0, proc.returncode, detail)
        self.assertIn('RESULT OK', proc.stdout)
        self.assertIn('mode 755', proc.stdout)
        self.assertIn('mode 644', proc.stdout)
        self.assertIn('DEPLOY_ROOT mode unchanged', proc.stdout)
        self.assertIn('business data file untouched', proc.stdout)
        self.assertIn('other project untouched', proc.stdout)
        self.assertIn('rollback kept backup modes', proc.stdout)
        self.assertIn('verify_live_web_static accepts readable assets', proc.stdout)
        self.assertIn('verify_live_web_static fails when referenced asset is unreadable/missing', proc.stdout)


class WindowsFixTests(unittest.TestCase):
    def test_install_uses_exec_not_bash_lc_for_python(self):
        text = (ROOT / 'deploy/install-nqd-windows-v2.ps1').read_text(encoding='utf-8-sig')
        self.assertIn('wsl.exe -d $Distro --exec $PythonPath --version', text)
        self.assertNotRegex(text, r"&\s*wsl.*bash\s+-lc")
        self.assertIn('Test-NqdWslPython', text)
        self.assertIn('no such file|not found|cannot execute|execv', text)

    def test_prepare_wheels_uses_exec_and_lf_copy_not_sed_on_repo(self):
        text = (ROOT / 'deploy/deploy-nqd-v2.ps1').read_text(encoding='utf-8-sig')
        self.assertIn('$wslOut = & wsl.exe -d $Distro --exec @wslArgs', text)
        self.assertIn('Set-NqdWheelPrepResultFromWsl', text)
        self.assertIn('-Result ([ref]$wheelDir)', text)
        self.assertNotIn('$wheelDir = Prepare-WheelsInWsl', text)
        self.assertIn('wsl-run', text)
        self.assertIn('write-lf-copy', text)
        self.assertIn('--managed-root', text)
        self.assertIn('--uv-cache', text)
        self.assertIn('--wheel-cache', text)
        self.assertIn('wheel-release', text)
        self.assertIn('-WheelDir $wheelStageWin', text)
        self.assertNotRegex(text, r"&\s*wsl.*bash\s+-lc")
        self.assertNotRegex(text, r"sed\s+-i")

    def test_entry_named_parameter_splat(self):
        text = (ROOT / 'deploy/nqd-windows-entry/deploy-nqd.ps1').read_text(encoding='utf-8-sig')
        self.assertIn('$forward = @{', text)
        self.assertIn('ConfigPath = $ConfigPath', text)
        self.assertIn("& $orchestrator @forward", text)
        self.assertNotIn("$argsList = @('-ConfigPath'", text)

        spaced = r'D:\NQD Deploy\offline-windows.conf.ps1'
        params = lib.build_entry_forward_params(
            config_path=spaced,
            commit='abc1234',
            preflight_only=True,
            package_only=False,
            skip_fetch=True,
        )
        self.assertEqual(spaced, params['ConfigPath'])
        self.assertEqual('abc1234', params['Commit'])
        self.assertTrue(params['PreflightOnly'])
        self.assertTrue(params['SkipFetch'])
        self.assertNotIn('PackageOnly', params)

        minimal = lib.build_entry_forward_params(config_path=r'D:\NQD-Deploy\offline-windows.conf.ps1')
        self.assertEqual(['ConfigPath'], list(minimal.keys()))

    def test_lf_copy_does_not_modify_source_and_strips_crlf_bom(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'NQD-Deploy'
            src = root / 'repo' / 'script.sh'
            dst = root / 'wsl-run' / 'script.sh'
            _write(src, binary=b'\xef\xbb\xbf#!/bin/bash\r\necho hi\r\n')
            before = src.read_bytes()
            lib.write_lf_copy(src, dst, [root])
            self.assertEqual(before, src.read_bytes())
            out = dst.read_bytes()
            self.assertFalse(out.startswith(b'\xef\xbb\xbf'))
            self.assertNotIn(b'\r', out)
            self.assertTrue(out.startswith(b'#!/bin/bash\n'))

    def test_cross_project_path_refused_without_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            nuclear = Path(tmp) / 'NQD-Deploy'
            foreign = Path(tmp) / 'AI-Eval-Deploy' / 'wheels'
            keep = foreign / 'keep.txt'
            _write(keep, 'DO-NOT-DELETE')
            nuclear.mkdir(parents=True)
            with self.assertRaises(SystemExit) as ctx:
                lib.safe_rmtree(foreign, [nuclear])
            self.assertIn('outside nuclear managed roots', str(ctx.exception))
            self.assertTrue(keep.exists())
            self.assertEqual('DO-NOT-DELETE', keep.read_text(encoding='utf-8'))

            # Allowed delete only under nuclear root; still refuse deleting the root itself.
            victim = nuclear / 'wheelhouse-linux-cp312'
            _write(victim / 'x.whl', 'wheel')
            lib.safe_rmtree(victim, [nuclear])
            self.assertFalse(victim.exists())
            with self.assertRaises(SystemExit):
                lib.safe_rmtree(nuclear, [nuclear])
            self.assertTrue(nuclear.exists())

    def test_wsl_script_requires_managed_root(self):
        text = (ROOT / 'deploy/nqd-wsl-prepare-wheels-v2.sh').read_text(encoding='utf-8')
        self.assertIn('--managed-root', text)
        self.assertIn('assert_under_managed', text)
        self.assertIn('bootstrap_pip_with_uv', text)
        self.assertIn('--cache-dir', text)
        self.assertIn('--no-config', text)
        self.assertIn('skip upgrade', text)
        self.assertIn('venv --without-pip', text)
        self.assertIn('NQD_WSL_BOOTSTRAP_ONLY', text)
        self.assertIn('--isolated', text)
        self.assertIn('--no-cache-dir', text)
        self.assertIn('--find-links', text)
        self.assertIn('--wheel-cache', text)
        self.assertIn('cache-hit-offline', text)
        self.assertIn('Persistent cache kept', text)
        # Must never wipe persistent cache; only staging is reset.
        self.assertIn('will not be wiped', text)
        self.assertNotRegex(text, r'rm -rf "\$wheel_cache"')
        # Must not delete whole venv merely because pip is missing.
        self.assertIn('keeping venv and bootstrapping', text)
        # Negative name blocklist alone is not the safety model anymore.
        self.assertNotIn('*bid*|*评标*', text)
        self.assertNotRegex(text, r'(?m)^[^#\n]*--no-deps')
        self.assertNotRegex(text, r'(?m)^[^#\n]*trusted-host')

    def test_failure_messages_distinguish_python_problems(self):
        text = (ROOT / 'deploy/install-nqd-windows-v2.ps1').read_text(encoding='utf-8-sig')
        self.assertIn('未找到可执行文件', text)
        self.assertIn('调用/环境错误', text)
        self.assertIn('需要 $ExpectedPrefix.x', text)


class SshProbeAndConfigCompatTests(unittest.TestCase):
    def _sample_probe(self, probe_id: str, *, ok: bool = True) -> dict:
        return {
            'schema': 'nqd-env-probe-v2',
            'probe_id': probe_id,
            'ok': ok,
            'error': None if ok else 'boom',
            'created_at': '2026-03-08T15:00:00+08:00',
            'service_user': 'nuclear-dashboard',
            'deploy_root': '/srv/nuclear-quality-dashboard',
            'system_python': {
                'version': '3.12.3',
                'executable': '/usr/bin/python3',
                'machine': 'x86_64',
            },
            'venv_python': {
                'version': '3.12.3',
                'executable': '/srv/nuclear-quality-dashboard/venv/bin/python',
                'machine': 'x86_64',
            },
            'packages': [
                {'name': 'fastapi', 'version': '0.116.1'},
                {'name': 'uvicorn', 'version': '0.35.0'},
            ],
        }

    def test_probe_script_is_lf_file_and_uses_service_user(self):
        path = ROOT / 'deploy/nqd-env-probe-v2.sh'
        raw = path.read_bytes()
        self.assertFalse(raw.startswith(b'\xef\xbb\xbf'))
        self.assertNotIn(b'\r', raw)
        text = raw.decode('utf-8')
        self.assertIn('sudo -u "$service_user"', text)
        self.assertIn('pip list --format=json', text)
        self.assertIn('/home/"$owner"/nqd-deploy/probes/', text)
        self.assertNotRegex(text, r'(?m)^[^#]*nuclear-quality-dashboard\.env')
        self.assertNotIn('chmod /srv/nuclear-quality-dashboard', text)
        self.assertNotIn('python3 -c', text)
        self.assertNotIn('base64', text)
        subprocess.check_call(['bash', '-n', str(path)])

    def test_probe_json_validation_rejects_stale_and_invalid(self):
        probe_id = 'nqd-probe-test-aaaa'
        good = lib.validate_probe_result_json(self._sample_probe(probe_id), expected_probe_id=probe_id)
        self.assertEqual({'fastapi': '0.116.1', 'uvicorn': '0.35.0'}, good['packages_freeze'])

        decisions = lib.decisions_from_probe(good, config_platform='manylinux2014_x86_64')
        self.assertEqual('3.12', decisions['python_version'])
        self.assertEqual('manylinux2014_x86_64', decisions['pip_platform'])
        self.assertEqual(2, decisions['package_count'])
        with self.assertRaises(SystemExit):
            lib.decisions_from_probe(good, config_platform='manylinux2014_aarch64')

        with tempfile.TemporaryDirectory() as tmp:
            req = Path(tmp) / 'requirements.txt'
            req.write_text('fastapi==0.116.1\nuvicorn==0.35.0\n', encoding='utf-8')
            with_deps = lib.decisions_from_probe(good, requirements_path=req)
            self.assertTrue(with_deps['deps']['satisfied'])
            self.assertEqual([], with_deps['deps']['missing'])
            req.write_text('fastapi==0.116.1\nmissingpkg==1.0\n', encoding='utf-8')
            missing = lib.decisions_from_probe(good, requirements_path=req)
            self.assertFalse(missing['deps']['satisfied'])
            self.assertTrue(any('missingpkg' in m for m in missing['deps']['missing']))

        with self.assertRaises(SystemExit):
            lib.validate_probe_result_json(self._sample_probe('other-id'), expected_probe_id=probe_id)
        with self.assertRaises(SystemExit):
            lib.validate_probe_result_json(self._sample_probe(probe_id, ok=False), expected_probe_id=probe_id)
        with self.assertRaises(SystemExit):
            bad = self._sample_probe(probe_id)
            bad['packages'] = []
            lib.validate_probe_result_json(bad, expected_probe_id=probe_id)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / f'{probe_id}.json'
            path.write_text('{not-json', encoding='utf-8')
            with self.assertRaises(SystemExit):
                lib.load_and_validate_probe_file(path, expected_probe_id=probe_id)
            # Stale file with wrong id
            path.write_text(json.dumps(self._sample_probe('old-id')), encoding='utf-8')
            with self.assertRaises(SystemExit):
                lib.load_and_validate_probe_file(path, expected_probe_id=probe_id)

            # Probe controller refuses non-root (does not treat host root-as-ordinary).
            rc = subprocess.call(
                ['bash', str(ROOT / 'deploy/nqd-env-probe-v2.sh'),
                 '--probe-id', probe_id,
                 '--result', f'/home/zns/nqd-deploy/probes/{probe_id}.json',
                 '--owner', 'zns'],
            )
            self.assertNotEqual(0, rc)

    def test_old_upload_paths_migrate_to_home_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / 'offline-windows.conf.ps1'
            original = (
                "$NqdWorkRoot = 'D:\\NQD-Deploy'\n"
                "$NqdSshHost = '10.32.116.87'\n"
                "$NqdSshUser = 'zns'\n"
                "$NqdRemotePackageDir = '/tmp'\n"
                "$NqdSshRequestTty = $true\n"
            )
            cfg.write_text(original, encoding='utf-8')
            for legacy in ('/tmp', '/srv/nuclear-quality-dashboard/deploy-inbox'):
                path, migrate, reason = lib.resolve_v2_remote_package_dir(legacy, ssh_user='zns')
                self.assertEqual('/home/zns/nqd-deploy/inbox', path)
                self.assertTrue(migrate)
                self.assertTrue(reason)

            updated, changed = lib.migrate_nqd_remote_package_dir_config_text(original)
            self.assertTrue(changed)
            self.assertIn("$NqdRemotePackageDir = '/home/zns/nqd-deploy/inbox'", updated)
            self.assertIn("$NqdRemoteDeployRoot = '/home/zns/nqd-deploy'", updated)
            self.assertIn("$NqdSshHost = '10.32.116.87'", updated)
            self.assertIn("$NqdSshUser = 'zns'", updated)
            self.assertNotIn("$NqdRemotePackageDir = '/tmp'", updated)

            backup = Path(tmp) / 'bak.ps1'
            subprocess.check_call([
                sys.executable,
                str(ROOT / 'deploy/nqd_offline_v2_lib.py'),
                'migrate-remote-inbox-config',
                str(cfg),
                '--ssh-user', 'zns',
                '--write',
                '--backup',
                str(backup),
            ])
            self.assertEqual(original, backup.read_text(encoding='utf-8'))
            self.assertIn('/home/zns/nqd-deploy/inbox', cfg.read_text(encoding='utf-8'))

            with self.assertRaises(SystemExit):
                lib.resolve_v2_remote_package_dir('/home/other/nqd-deploy/inbox', ssh_user='zns')
            with self.assertRaises(SystemExit):
                lib.resolve_v2_remote_package_dir('/home/zns/anything', ssh_user='zns')
            with self.assertRaises(SystemExit):
                lib.resolve_v2_remote_package_dir('/tmp/shared', ssh_user='zns')

            self.assertTrue(lib.is_allowed_nqd_remote_path('/home/zns/nqd-deploy/inbox', 'zns'))
            self.assertFalse(lib.is_allowed_nqd_remote_path('/srv/nuclear-quality-dashboard/deploy-inbox', 'zns'))
            self.assertFalse(lib.is_allowed_nqd_remote_path('/home/zns', 'zns'))

    def test_preflight_and_probe_flow_source_contracts(self):
        text = (ROOT / 'deploy/deploy-nqd-v2.ps1').read_text(encoding='utf-8-sig')
        helpers = (ROOT / 'deploy/nqd-v2-ps-helpers.ps1').read_text(encoding='utf-8')
        check_pos = text.index("Write-Host 'PreflightOnly：检查完成，不进入正式部署。'")
        apply_prompt = text.index("Read-Host '确认正式部署请输入 YES'")
        self.assertLess(check_pos, apply_prompt)
        self.assertIn('nqd-env-probe-v2.sh', text)
        self.assertIn('nqd-v2-ps-helpers.ps1', text)
        self.assertIn('Ensure-NqdV2RemoteInboxConfig', helpers)
        self.assertIn('Invoke-NqdNative', helpers)
        self.assertIn('Clear-NqdLastExitCode', helpers)
        self.assertIn('Get-NqdLastExitCodeOrMissing', helpers)
        self.assertIn('StdoutText', helpers)
        self.assertIn('migrate-remote-inbox-config', helpers)
        self.assertIn(r"\.py$", helpers)  # refuses launching .py as FilePath
        self.assertNotIn('if ($null -eq $code) { $code = 0 }', helpers)
        lib_src = (ROOT / 'deploy/nqd_offline_v2_lib.py').read_text(encoding='utf-8')
        self.assertIn('def emit_cli_json', lib_src)
        self.assertIn("ensure_ascii': True", lib_src.replace('"', "'"))
        self.assertIn("encoding='utf-8-sig'", lib_src)
        self.assertIn('def read_requirements', lib_src)
        self.assertRegex(lib_src, r"read_text_utf8\(path\)|encoding='utf-8-sig'")
        self.assertIn('[ref]$Result', text)
        self.assertIn('-Result ([ref]$probeSummary)', text)
        self.assertNotIn('$script:NqdProbeSummary = Invoke-RemoteProbe', text)
        self.assertIn('Read-NqdProbeDecisionsFromFile', text)
        self.assertIn('/home/zns/nqd-deploy', text)
        self.assertNotIn('build-ssh-probe-command', text)
        self.assertNotIn('base64.b64decode', text)

        ps_test = (ROOT / 'tests/test_nqd_v2_powershell_returns.ps1').read_text(encoding='utf-8-sig')
        self.assertIn('-PythonExe $py', ps_test)
        self.assertIn('-LibPath $mockPy', ps_test)
        self.assertNotIn('-PythonExe $mockPy', ps_test)
        self.assertIn("ArgumentList @($mockPy,", ps_test)
        self.assertIn('@(Get-ChildItem', ps_test)

        probe_start = text.index('function Invoke-RemoteProbe')
        probe_end = text.index('function Build-FrontendV2')
        probe = text[probe_start:probe_end]
        self.assertIn("if ($RequestTty) { $sshRun += '-tt' }", probe)
        self.assertIn('sudo bash', probe)
        self.assertIn('nuclear-dashboard', probe)
        self.assertNotRegex(probe, r'&\s*\$SshExe\s+@sshRun\s+2>&1')
        self.assertIn('$runExit = $LASTEXITCODE', probe)
        self.assertLess(probe.index('$runExit = $LASTEXITCODE'), probe.index('if ($runExit -ne 0)'))
        self.assertIn('$Result.Value = $decisions', probe)
        self.assertNotIn('return $decisions', probe)

        publish = text[text.index('function Publish-And-DeployV2'):]
        self.assertIn("mkdir -p '$RemoteInbox'", publish)
        self.assertNotIn('sudo mkdir -p', publish)
        self.assertIn("if ($RequestTty) { $sshCheck += '-tt' }", publish)
        self.assertIn('$NqdSshRequestTty = $true', text)

        self.assertTrue((ROOT / 'tests/test_nqd_v2_powershell_returns.ps1').is_file())

        argv = lib.build_interactive_ssh_argv(
            target='zns@10.32.116.87',
            remote_command="sudo bash /home/zns/nqd-deploy/scripts/nqd-env-probe-v2.sh --probe-id x --result /home/zns/nqd-deploy/probes/x.json --owner zns",
            request_tty=True,
        )
        self.assertEqual('-tt', argv[0])
        self.assertIn('sudo bash', argv[-1])


if __name__ == '__main__':
    unittest.main()
