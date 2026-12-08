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
            self.assertEqual(resolved['CGN_DB_PATH'], '/srv/nuclear-quality-dashboard/data/cgn_documents.db')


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
        for rel in ('update-linux-offline-v2.sh', 'nqd-wsl-prepare-wheels-v2.sh'):
            subprocess.check_call(['bash', '-n', str(deploy / rel)])


class WindowsFixTests(unittest.TestCase):
    def test_install_uses_exec_not_bash_lc_for_python(self):
        text = (ROOT / 'deploy/install-nqd-windows-v2.ps1').read_text(encoding='utf-8-sig')
        self.assertIn('wsl.exe -d $Distro --exec $PythonPath --version', text)
        self.assertNotRegex(text, r"&\s*wsl.*bash\s+-lc")
        self.assertIn('Test-NqdWslPython', text)
        self.assertIn('no such file|not found|cannot execute|execv', text)

    def test_prepare_wheels_uses_exec_and_lf_copy_not_sed_on_repo(self):
        text = (ROOT / 'deploy/deploy-nqd-v2.ps1').read_text(encoding='utf-8-sig')
        self.assertIn('wsl.exe -d $Distro --exec /bin/bash $script', text)
        self.assertIn('wsl-run', text)
        self.assertIn('write-lf-copy', text)
        self.assertIn('--managed-root', text)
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
        # Negative name blocklist alone is not the safety model anymore.
        self.assertNotIn('*bid*|*评标*', text)

    def test_failure_messages_distinguish_python_problems(self):
        text = (ROOT / 'deploy/install-nqd-windows-v2.ps1').read_text(encoding='utf-8-sig')
        self.assertIn('未找到可执行文件', text)
        self.assertIn('调用/环境错误', text)
        self.assertIn('需要 $ExpectedPrefix.x', text)


class SshProbeAndConfigCompatTests(unittest.TestCase):
    def test_encoded_ssh_command_round_trip_and_argv_shape(self):
        script = lib.nuclear_server_probe_script()
        command = lib.build_ssh_encoded_bash_command(script)
        # One remote argv: no multiline script dumped beside destination.
        self.assertTrue(command.startswith('/usr/bin/python3 -c '))
        self.assertNotIn('\n', command)
        decoded = lib.decode_ssh_encoded_bash_command(command)
        expected = lib.to_lf_text(script)
        if not expected.endswith('\n'):
            expected += '\n'
        self.assertEqual(expected, lib.to_lf_text(decoded))
        self.assertIn('/srv/nuclear-quality-dashboard/venv/bin/python', decoded)
        self.assertIn('pip list --format=freeze', decoded)
        self.assertNotIn('nuclear-quality-dashboard.env', decoded)
        self.assertNotIn('token', decoded.lower())
        self.assertNotIn('password', decoded.lower())

        # Simulate what OpenSSH receives: destination + ONE command string.
        ssh_argv = ['ssh', '-tt', 'zns@10.32.116.87', command]
        self.assertEqual(4, len(ssh_argv))
        self.assertEqual(command, ssh_argv[-1])
        self.assertNotEqual('bash -s', ssh_argv[-1])

        # Decode+exec failure must surface non-zero (local python semantics of the same command form).
        fail_cmd = lib.build_ssh_encoded_bash_command("set -e\necho NQD_VENV_MISSING\nexit 2\n")
        proc = subprocess.run(['bash', '-lc', fail_cmd], capture_output=True, text=True)
        self.assertEqual(2, proc.returncode, msg=proc.stdout + proc.stderr)
        self.assertIn('NQD_VENV_MISSING', proc.stdout)
    def test_cli_build_ssh_probe_command_verify(self):
        out = subprocess.check_output(
            [sys.executable, str(ROOT / 'deploy/nqd_offline_v2_lib.py'), 'build-ssh-probe-command', '--verify'],
            text=True,
        ).strip()
        decoded = lib.decode_ssh_encoded_bash_command(out)
        self.assertIn('set -euo pipefail', decoded)

    def test_old_tmp_config_migrates_only_inbox_line(self):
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
            path, migrate, reason = lib.resolve_v2_remote_package_dir('/tmp')
            self.assertEqual(lib.NQD_V2_REMOTE_INBOX, path)
            self.assertTrue(migrate)
            self.assertIn('/tmp', reason)

            updated, changed = lib.migrate_nqd_remote_package_dir_config_text(original)
            self.assertTrue(changed)
            self.assertIn("$NqdRemotePackageDir = '/srv/nuclear-quality-dashboard/deploy-inbox'", updated)
            self.assertIn("$NqdSshHost = '10.32.116.87'", updated)
            self.assertIn("$NqdSshUser = 'zns'", updated)
            self.assertIn("$NqdWorkRoot = 'D:\\NQD-Deploy'", updated)
            self.assertNotIn("$NqdRemotePackageDir = '/tmp'", updated)

            backup = Path(tmp) / 'bak.ps1'
            subprocess.check_call([
                sys.executable,
                str(ROOT / 'deploy/nqd_offline_v2_lib.py'),
                'migrate-remote-inbox-config',
                str(cfg),
                '--write',
                '--backup',
                str(backup),
            ])
            self.assertEqual(original, backup.read_text(encoding='utf-8'))
            self.assertIn("deploy-inbox", cfg.read_text(encoding='utf-8'))

            with self.assertRaises(SystemExit):
                lib.resolve_v2_remote_package_dir('/var/tmp/other-project')

    def test_preflight_only_returns_before_apply_prompt(self):
        text = (ROOT / 'deploy/deploy-nqd-v2.ps1').read_text(encoding='utf-8-sig')
        check_pos = text.index("Write-Host 'PreflightOnly：检查完成，不进入正式部署。'")
        apply_prompt = text.index("Read-Host '确认正式部署请输入 YES'")
        apply_step = text.index("Write-Step '远端 --apply'")
        self.assertLess(check_pos, apply_prompt)
        self.assertLess(check_pos, apply_step)
        # CheckOnly branch returns before YES / apply.
        self.assertIn('if ($CheckOnly) {', text)
        self.assertIn('build-ssh-probe-command --verify', text)
        self.assertIn('Ensure-NqdV2RemoteInboxConfig', text)
        self.assertNotRegex(text, r'&\s*\$SshExe\s+@sshArgs\s+\$remote\b')

    def test_ps_probe_uses_single_remote_command_not_bash_s_stdin(self):
        text = (ROOT / 'deploy/deploy-nqd-v2.ps1').read_text(encoding='utf-8-sig')
        self.assertIn('$sshArgs += @($Target, $remoteCmd)', text)
        self.assertNotIn('"bash -s"', text)
        self.assertIn('exit=$probeExit', text)

    def test_ssh_stage_tty_and_output_handling_split(self):
        text = (ROOT / 'deploy/deploy-nqd-v2.ps1').read_text(encoding='utf-8-sig')
        # Probe function body: fixed -T, no 2>&1, exit saved before Fail/logging side effects.
        probe_start = text.index('function Invoke-RemoteProbe')
        probe_end = text.index('function Ensure-NqdV2RemoteInboxConfig')
        probe = text[probe_start:probe_end]
        self.assertIn("$sshArgs = @('-T')", probe)
        self.assertIn('Get-NqdSshExtraArgsWithoutTty', probe)
        self.assertIn('$output = & $SshExe @sshArgs', probe)
        self.assertNotRegex(probe, r'&\s*\$SshExe\s+@sshArgs\s+2>&1')
        self.assertNotIn('[bool]$RequestTty', probe)
        self.assertIn('$probeExit = $LASTEXITCODE', probe)
        self.assertLess(probe.index('$probeExit = $LASTEXITCODE'), probe.index('if ($probeExit -ne 0)'))
        self.assertLess(probe.index('if ($probeExit -ne 0)'), probe.index('Set-Content -LiteralPath $OutFile'))

        # Sudo stages keep -tt and do not capture interactive streams.
        publish_start = text.index('function Publish-And-DeployV2')
        publish = text[publish_start:]
        self.assertIn("if ($RequestTty) { $sshMk += '-tt' }", publish)
        self.assertIn("if ($RequestTty) { $sshCheck += '-tt' }", publish)
        self.assertIn("if ($RequestTty) { $sshApply += '-tt' }", publish)
        self.assertNotRegex(publish, r'&\s*\$SshExe\s+@ssh\w+\s+2>&1')
        self.assertRegex(publish, r'&\s*\$SshExe\s+@sshMk\b')
        self.assertRegex(publish, r'&\s*\$SshExe\s+@sshCheck\b')
        self.assertRegex(publish, r'&\s*\$SshExe\s+@sshApply\b')
        self.assertIn('$NqdSshRequestTty = $true', text)

        # Contract helpers: probe strips tty-enabling extras; sudo keeps -tt.
        cmd = lib.build_ssh_encoded_bash_command('echo ok\n')
        probe_argv = lib.build_readonly_probe_ssh_argv(
            target='zns@10.32.116.87',
            remote_command=cmd,
            extra_args=['-tt', '-o', 'RequestTTY=force', '-i', r'C:\keys\nqd'],
        )
        self.assertEqual('-T', probe_argv[0])
        self.assertNotIn('-tt', probe_argv)
        self.assertNotIn('RequestTTY=force', probe_argv)
        self.assertIn('-i', probe_argv)
        self.assertEqual(cmd, probe_argv[-1])

        sudo_argv = lib.build_sudo_stage_ssh_argv(
            target='zns@10.32.116.87',
            remote_command="sudo bash /x --check /y",
            request_tty=True,
            extra_args=['-i', r'C:\keys\nqd'],
        )
        self.assertEqual('-tt', sudo_argv[0])
        self.assertIn('-i', sudo_argv)


if __name__ == '__main__':
    unittest.main()
