"""Isolated-dir simulation of V2 packaging → install paths for intranet monitor helpers.

Does not claim a real Ubuntu deploy succeeded.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys_path_deploy = ROOT / 'deploy'

import sys

sys.path.insert(0, str(sys_path_deploy))
import nqd_offline_v2_lib as lib  # noqa: E402


def _copy_real_monitor_assets(stage: Path) -> None:
    api_src = ROOT / 'dashboard_api' / 'intranet_doc_monitor'
    api_dst = stage / 'dashboard_api' / 'intranet_doc_monitor'
    api_dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(api_src, api_dst, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    (stage / 'dashboard_api').mkdir(exist_ok=True)
    for name in ('main.py', 'requirements.txt', 'migrations.py'):
        shutil.copy2(ROOT / 'dashboard_api' / name, stage / 'dashboard_api' / name)
    dist = stage / 'nuclear-quality-dashboard' / 'dist'
    dist.mkdir(parents=True)
    (dist / 'index.html').write_text('<div id="app"></div>\n', encoding='utf-8')
    deploy = stage / 'deploy'
    deploy.mkdir(parents=True)
    for name in (
        'update-linux-offline-v2.sh',
        'nqd_offline_v2_lib.py',
        'nuclear-quality-dashboard-api.service',
        'nuclear-quality-dashboard.nginx.conf',
        'nqd-intranet-doc-monitor.service',
        'nqd-intranet-doc-monitor.timer',
        'nqd-intranet-doc-monitor.env.example',
        'configure-nqd-intranet-doc-monitor.sh',
        'install-nqd-intranet-doc-monitor-units.sh',
    ):
        shutil.copy2(ROOT / 'deploy' / name, deploy / name)
    wheels = stage / 'python-wheels'
    wheels.mkdir()
    import zipfile
    with zipfile.ZipFile(wheels / 'example-0.0.1-py3-none-any.whl', 'w') as zf:
        zf.writestr('hello/PKG-INFO', 'Name: hello\nVersion: 0.0.1\n')
    (stage / 'DEPENDENCIES.json').write_text('{"wheel_count":1}\n', encoding='utf-8')
    (stage / 'META.json').write_text(
        '{"name":"nuclear-quality-dashboard","schema_version":"v2","revision":"testrev","commit":"%s","python_target":"3.12","api_base_path":"/api"}\n'
        % ('a' * 40),
        encoding='utf-8',
    )


class PackagingInstallPathTests(unittest.TestCase):
    def test_package_contains_assets_lf_and_installs_to_documented_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage = root / 'nqd-v2-release-testpack'
            _copy_real_monitor_assets(stage)
            # Inject CRLF into a script then normalize like Windows packaging.
            script = stage / 'deploy' / 'configure-nqd-intranet-doc-monitor.sh'
            script.write_bytes(script.read_bytes().replace(b'\n', b'\r\n'))
            lib.normalize_linux_text_files(stage)
            lib.assert_lf_no_bom(script)
            lib.assert_lf_no_bom(stage / 'deploy' / 'nqd-intranet-doc-monitor.service')
            lib.assert_lf_no_bom(stage / 'deploy' / 'nqd-intranet-doc-monitor.timer')
            lib.write_sha256sums(stage)
            lib.verify_stage(stage)

            pkg = root / 'pkg.tgz'
            with tarfile.open(pkg, 'w:gz') as tar:
                tar.add(stage, arcname=stage.name)
            lib.verify_archive(pkg, stage.name)

            # Simulate Ubuntu extract + install into an isolated DEPLOY_ROOT.
            extract = root / 'extract'
            extract.mkdir()
            with tarfile.open(pkg, 'r:gz') as tar:
                tar.extractall(extract)
            payload = extract / stage.name
            fake_root = root / 'srv' / 'nuclear-quality-dashboard'
            unit_dir = root / 'etc' / 'systemd' / 'system'
            helper_dir = fake_root / 'app' / 'deploy'
            (fake_root / 'app').mkdir(parents=True)
            (fake_root / 'data').mkdir(parents=True)
            unit_dir.mkdir(parents=True)

            env = os.environ.copy()
            env.update({
                'DEPLOY_ROOT': str(fake_root),
                'DEPLOY_SERVICE_USER': os.environ.get('USER', 'nobody'),
                'NQD_SYSTEMD_UNIT_DIR': str(unit_dir),
                'NQD_INTRANET_HELPER_DIR': str(helper_dir),
                'NQD_SKIP_SYSTEMCTL': '1',
            })
            proc = subprocess.run(
                ['bash', str(payload / 'deploy' / 'install-nqd-intranet-doc-monitor-units.sh')],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)

            configure = helper_dir / 'configure-nqd-intranet-doc-monitor.sh'
            self.assertTrue(configure.is_file(), 'configure script missing at documented helper path')
            self.assertTrue(helper_dir.joinpath('nqd-intranet-doc-monitor.env.example').is_file())
            self.assertTrue(helper_dir.joinpath('nqd-intranet-doc-monitor.service').is_file())
            self.assertTrue(helper_dir.joinpath('nqd-intranet-doc-monitor.timer').is_file())
            self.assertTrue((unit_dir / 'nqd-intranet-doc-monitor.service').is_file())
            self.assertTrue((unit_dir / 'nqd-intranet-doc-monitor.timer').is_file())

            mode = stat.S_IMODE(configure.stat().st_mode)
            self.assertTrue(mode & stat.S_IXUSR, f'configure script not executable: {oct(mode)}')
            # LF preserved after install copy.
            self.assertNotIn(b'\r', configure.read_bytes())

            unit_text = (unit_dir / 'nqd-intranet-doc-monitor.service').read_text(encoding='utf-8')
            self.assertIn('User=nuclear-dashboard', unit_text)
            self.assertIn('WorkingDirectory=/srv/nuclear-quality-dashboard/app', unit_text)
            self.assertIn('EnvironmentFile=-/etc/nqd-intranet-doc-monitor.env', unit_text)
            self.assertIn('ExecStart=/srv/nuclear-quality-dashboard/venv/bin/python -m dashboard_api.intranet_doc_monitor --once', unit_text)

            # Documented operator path matches installed helper (stable app/deploy, not release stage only).
            documented = fake_root / 'app' / 'deploy' / 'configure-nqd-intranet-doc-monitor.sh'
            self.assertEqual(configure.resolve(), documented.resolve())


if __name__ == '__main__':
    unittest.main()
