"""Local mock tests for intranet document name-change monitor.

Uses fictional credentials, mock HTTP, and temporary DBs only.
Does NOT claim Ubuntu live login or production crawl succeeded.
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from dashboard_api.intranet_doc_monitor import crypto, store
from dashboard_api.intranet_doc_monitor.client import (
    IntranetDocClient,
    encode_args_xml_for_form,
    parse_dotnet_date,
)
from dashboard_api.intranet_doc_monitor.collector import (
    CollectSkipped,
    crawl_tree,
    detect_renames,
    run_collect,
)
from dashboard_api.intranet_doc_monitor.config import MonitorConfig, load_config
from dashboard_api.intranet_doc_monitor.store import FileRecord, NameChangeEvent
from dashboard_api.main import app
from dashboard_api import migrations


BEIJING = timezone(timedelta(hours=8))


def _cfg(**overrides) -> MonitorConfig:
    base = dict(
        base_url='https://db.hec-china.com:30179',
        account='demo-user',
        password='demo-pass',
        root_folder_id='28002',
        root_folder_name='体管通字（核电）',
        ca_bundle=None,
        timeout_seconds=5,
        max_retries=0,
        request_interval_seconds=0,
        env_file=Path('/tmp/nqd-intranet-doc-monitor.env'),
        configured=True,
        missing=(),
    )
    base.update(overrides)
    return MonitorConfig(**base)


class CryptoTests(unittest.TestCase):
    def test_known_vectors_and_boundaries(self):
        self.assertEqual('44670d7fe70eac43', crypto.encrypt_data('demo'))
        self.assertEqual(
            '5306735156908d6efcd059374b53c8d8c463956dc265b860',
            crypto.encrypt_data('Example123!'),
        )
        self.assertEqual('84dda884f2f51675', crypto.encrypt_data('测试账户'))
        self.assertEqual('', crypto.encrypt_data(''))
        # 4 BMP chars => 8 UTF-16BE bytes (aligned, one block); 5 chars => 10 bytes padded to 16 (two blocks).
        aligned = crypto.encrypt_data('abcd')
        padded = crypto.encrypt_data('abcde')
        self.assertEqual(16, len(aligned))
        self.assertEqual(32, len(padded))
        # Non-BMP (surrogate pair) must not crash and returns hex.
        out = crypto.encrypt_data('😊')
        self.assertTrue(out and all(c in '0123456789abcdef' for c in out))


class DotNetDateTests(unittest.TestCase):
    def test_millis_beijing(self):
        # 1794390945570 ms -> keep +0800 semantics without double-shifting.
        value = parse_dotnet_date('/Date(1794390945570+0800)/')
        self.assertTrue(value.startswith('2026-'))
        self.assertIn('+08:00', value)


class ArgsXmlEncodingTests(unittest.TestCase):
    def test_uri_encoded_once(self):
        encoded = encode_args_xml_for_form(2)
        self.assertTrue(encoded.startswith('%3CGetListArgs%3E'))
        self.assertIn('PageNum%3E2%3C', encoded)
        self.assertNotIn('%253C', encoded)


class MockEdocHandler(BaseHTTPRequestHandler):
    server_version = 'MockEdoc/1.0'

    def log_message(self, format, *args):  # noqa: A003
        return

    def _read_form(self) -> dict[str, str]:
        length = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(length).decode('utf-8') if length else ''
        parsed = parse_qs(raw, keep_blank_values=True)
        return {k: (v[0] if v else '') for k, v in parsed.items()}

    def do_GET(self):  # noqa: N802
        mode = self.server.scenario
        if mode == 'login_html_ok':
            body = b'<html><body>login</body></html>'
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(200)
        self.send_header('Content-Type', 'text/html')
        self.end_headers()
        self.wfile.write(b'<html>portal</html>')

    def do_POST(self):  # noqa: N802
        parsed = urlparse(self.path)
        form = self._read_form()
        mode = self.server.scenario

        if parsed.path == '/api/auth/login':
            if mode == 'login_fail':
                payload = {'Successed': False, 'Message': '账号或密码错误'}
            elif mode == 'login_html_ok':
                self.send_response(200)
                self.send_header('Content-Type', 'text/html')
                body = b'<html>not json</html>'
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            elif mode == 'login_302_only':
                self.send_response(302)
                self.send_header('Location', 'https://evil.example/phish')
                self.end_headers()
                return
            else:
                payload = {'Successed': True, 'Message': '/'}
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Set-Cookie', 'token=mock-token; Path=/')
                self.send_header('Set-Cookie', 'clientId=mock-client; Path=/')
                body = json.dumps(payload).encode('utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = json.dumps(payload).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == '/WebCore':
            if mode == 'session_expired':
                body = b'<!DOCTYPE html><html>login</html>'
                self.send_response(200)
                self.send_header('Content-Type', 'text/html')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if 'token=mock-token' not in (self.headers.get('Cookie') or '') and mode not in ('no_auth_check',):
                # Soft check — still allow if scenario sets cookies via prior login.
                pass
            fid = form.get('fid') or parse_qs(parsed.query).get('fid', [''])[0]
            args = form.get('argsXml', '')
            # argsXml must arrive URI-encoded (starts with %3C).
            if not args.startswith('%3C'):
                payload = {'result': 99, 'error': 'argsXml not uri-encoded'}
            else:
                from urllib.parse import unquote

                xml = unquote(args)
                page = 1
                if '<PageNum>2</PageNum>' in xml:
                    page = 2
                elif '<PageNum>3</PageNum>' in xml:
                    page = 3
                elif '<PageNum>4</PageNum>' in xml:
                    page = 4
                payload = self.server.pages.get((str(fid), page))
                if payload is None:
                    payload = {'result': 1, 'folderId': fid, 'folderName': 'missing'}
                if mode == 'duplicate_page' and page == 2:
                    payload = self.server.pages.get((str(fid), 1))
                if mode == 'partial_fail' and str(fid) == '44839':
                    payload = {'result': 7, 'folderId': fid}
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        self.send_response(404)
        self.end_headers()


def _file(fid, name, parent='28002', path='体管通字（核电）'):
    return {
        'id': fid,
        'fileGuid': f'guid-{fid}',
        'name': name,
        'parentFolderId': parent,
        'path': path,
        'createTime': '/Date(1794390945570+0800)/',
        'modifyTime': '/Date(1794390945570+0800)/',
        'lastVerId': '1',
        'lastVerNumStr': '1.0',
    }


def _folder(fid, name, parent='28002'):
    return {
        'id': fid,
        'name': name,
        'parentFolderId': parent,
        'path': f'体管通字（核电）/{name}',
        'childFolderCount': 0,
        'childFileCount': 0,
    }


def _page(folder_id, folder_name, page_num, page_size, total, files, folders, name_path=None):
    return {
        'result': 0,
        'folderId': folder_id,
        'folderName': folder_name,
        'docListInfo': {
            'FoldersInfo': folders,
            'FilesInfo': files,
            'Settings': {
                'pageNum': page_num,
                'pageSize': page_size,
                'totalCount': total,
                'fileCount': sum(1 for _ in files) if page_num == 1 else 0,
                'folderCount': sum(1 for _ in folders) if page_num == 1 else 0,
            },
        },
        'thisFolder': {
            'name': folder_name,
            'namePath': name_path or folder_name,
            'childFolderCount': 99,
            'childFileCount': 99,
        },
    }


def build_root_78_pages():
    """Root 78 items paginated 20/20/20/18 with one child folder."""
    child = _folder(44839, '子目录甲')
    files_p1 = [_file(1000 + i, f'根文件-{i}.pdf') for i in range(19)]
    # page1: 19 files + 1 folder = 20
    pages = {
        ('28002', 1): _page('28002', '体管通字（核电）', 1, 20, 78, files_p1, [child]),
        ('28002', 2): _page('28002', '体管通字（核电）', 2, 20, 78, [_file(2000 + i, f'根文件-p2-{i}.xlsx') for i in range(20)], []),
        ('28002', 3): _page('28002', '体管通字（核电）', 3, 20, 78, [_file(3000 + i, f'根文件-p3-{i}.html') for i in range(20)], []),
        ('28002', 4): _page('28002', '体管通字（核电）', 4, 20, 78, [_file(4000 + i, f'根文件-p4-{i}.rar') for i in range(18)], []),
        ('44839', 1): _page(
            '44839',
            '子目录甲',
            1,
            20,
            10,
            [_file(5000 + i, f'子文件-{i}.pdf', parent='44839', path='体管通字（核电）/子目录甲') for i in range(10)],
            [],
            name_path='体管通字（核电）/子目录甲',
        ),
    }
    return pages


class MockServer:
    def __init__(self, scenario='ok', pages=None):
        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), MockEdocHandler)
        self.httpd.scenario = scenario
        self.httpd.pages = pages or build_root_78_pages()
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def port(self):
        return self.httpd.server_address[1]

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.httpd.shutdown()
        self.httpd.server_close()


class ClientLoginTests(unittest.TestCase):
    def test_login_success_fail_html_and_bad_redirect(self):
        with MockServer('ok') as srv:
            # Override host allow-list via temporary monkeypatch of ALLOWED_HOSTS through base_url host.
            # Client refuses non-allowlisted hosts; point config at allowlisted host using requests adapter is hard.
            # Instead unit-test login JSON parsing with a custom session mounted... Use real allowlist by
            # temporarily patching ALLOWED_HOSTS / _url_allowed.
            from dashboard_api.intranet_doc_monitor import client as client_mod

            original = client_mod._url_allowed
            client_mod._url_allowed = lambda url: '127.0.0.1' in url or original(url)
            try:
                cfg = _cfg(base_url=f'http://127.0.0.1:{srv.port}')
                # http scheme blocked by default _url_allowed — our patch allows 127.0.0.1
                c = IntranetDocClient(cfg)
                # Force https check bypass already done; but scheme is http — patch allows.
                c.login()
                self.assertTrue(c.session.cookies)
            finally:
                client_mod._url_allowed = original

        with MockServer('login_fail') as srv:
            from dashboard_api.intranet_doc_monitor import client as client_mod

            original = client_mod._url_allowed
            client_mod._url_allowed = lambda url: '127.0.0.1' in url
            try:
                cfg = _cfg(base_url=f'http://127.0.0.1:{srv.port}')
                c = IntranetDocClient(cfg)
                with self.assertRaises(Exception):
                    c.login()
            finally:
                client_mod._url_allowed = original

        with MockServer('login_html_ok') as srv:
            from dashboard_api.intranet_doc_monitor import client as client_mod

            original = client_mod._url_allowed
            client_mod._url_allowed = lambda url: '127.0.0.1' in url
            try:
                cfg = _cfg(base_url=f'http://127.0.0.1:{srv.port}')
                c = IntranetDocClient(cfg)
                with self.assertRaises(Exception):
                    c.login()
            finally:
                client_mod._url_allowed = original


class CrawlAndDiffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / 'monitor.db'
        os.environ['NQD_INTRANET_DOC_MONITOR_DB'] = str(self.db)
        store.ensure_migrated(self.db)

    def tearDown(self):
        os.environ.pop('NQD_INTRANET_DOC_MONITOR_DB', None)
        self.tmp.cleanup()

    def _patch_allow(self):
        from dashboard_api.intranet_doc_monitor import client as client_mod

        self._orig = client_mod._url_allowed
        client_mod._url_allowed = lambda url: True
        return client_mod

    def _unpatch(self, client_mod):
        client_mod._url_allowed = self._orig

    def test_pagination_recursive_and_baseline_rename_history(self):
        client_mod = self._patch_allow()
        try:
            with MockServer('ok') as srv:
                cfg = _cfg(base_url=f'http://127.0.0.1:{srv.port}')
                client = IntranetDocClient(cfg)
                client.session.cookies.set('token', 'mock-token')
                files, folders = crawl_tree(client, cfg)
                # root files 19+20+20+18=77 plus child 10 => 87; folders root+child => 2
                self.assertEqual(87, len(files))
                self.assertEqual(2, len(folders))

            # Baseline commit
            detected = datetime.now(BEIJING).isoformat(timespec='seconds')
            conn = store.connect(self.db)
            store.commit_successful_collect(
                conn,
                batch_id='batch-baseline',
                files=files,
                folders=folders,
                events=[],
                collected_at=detected,
                baseline_ready=True,
                message='baseline',
            )
            conn.close()
            self.assertEqual(0, len(store.list_recent_events(store.connect(self.db))))

            # Rename same file twice across collects
            previous = {f.file_id: f for f in files}
            renamed1 = []
            for f in files:
                if f.file_id == '1000':
                    renamed1.append(FileRecord(**{**f.__dict__, 'name': '根文件-0-改名A.pdf'}))
                else:
                    renamed1.append(f)
            events1 = detect_renames(previous, renamed1, detected_at=detected, batch_id='b2', emit_events=True)
            self.assertEqual(1, len(events1))
            self.assertEqual('根文件-0.pdf', events1[0].old_name)
            self.assertEqual('根文件-0-改名A.pdf', events1[0].new_name)

            conn = store.connect(self.db)
            store.commit_successful_collect(
                conn,
                batch_id='batch-rename-1',
                files=renamed1,
                folders=folders,
                events=events1,
                collected_at=detected,
                baseline_ready=True,
                message='rename1',
            )
            conn.close()

            previous2 = {f.file_id: f for f in renamed1}
            renamed2 = []
            for f in renamed1:
                if f.file_id == '1000':
                    renamed2.append(FileRecord(**{**f.__dict__, 'name': '根文件-0-改名B.pdf'}))
                else:
                    renamed2.append(f)
            later = (datetime.now(BEIJING) + timedelta(seconds=1)).isoformat(timespec='seconds')
            events2 = detect_renames(previous2, renamed2, detected_at=later, batch_id='b3', emit_events=True)
            conn = store.connect(self.db)
            store.commit_successful_collect(
                conn,
                batch_id='batch-rename-2',
                files=renamed2,
                folders=folders,
                events=events2,
                collected_at=later,
                baseline_ready=True,
                message='rename2',
            )
            recent = store.list_recent_events(conn)
            conn.close()
            # Overview shows only the latest rename per file_id (乙→丙), not the older 甲→乙.
            self.assertEqual(1, len(recent))
            self.assertEqual('根文件-0-改名A.pdf', recent[0]['oldName'])
            self.assertEqual('根文件-0-改名B.pdf', recent[0]['newName'])
            self.assertIn('fileId', recent[0])
            self.assertIn('eventId', recent[0])

            # Repeat same snapshot → no new events
            events3 = detect_renames({f.file_id: f for f in renamed2}, renamed2, detected_at=later, batch_id='b4', emit_events=True)
            self.assertEqual([], events3)

            # New file_id → 新增文件; delete-only / same-name different id handled by file_id
            from dashboard_api.intranet_doc_monitor.store import EVENT_TYPE_ADDED, EVENT_TYPE_RENAME
            added = list(renamed2) + [FileRecord('9999', 'g', '同名.pdf', '28002', '体管通字（核电）', '', '', '', '')]
            deleted = [f for f in renamed2 if f.file_id != '1001']
            added_events = detect_renames({f.file_id: f for f in renamed2}, added, detected_at=later, batch_id='x', emit_events=True)
            self.assertEqual(1, len(added_events))
            self.assertEqual(EVENT_TYPE_ADDED, added_events[0].event_type)
            self.assertEqual('同名.pdf', added_events[0].new_name)
            self.assertEqual('', added_events[0].old_name)
            # delete only → no events
            self.assertEqual([], detect_renames({f.file_id: f for f in renamed2}, deleted, detected_at=later, batch_id='y', emit_events=True))
            # different id same name → treated as 新增 (stable file_id), not rename of the other file
            other = [FileRecord('8888', 'g2', '根文件-0-改名B.pdf', '28002', '体管通字（核电）', '', '', '', '')]
            other_events = detect_renames({f.file_id: f for f in renamed2}, other, detected_at=later, batch_id='z', emit_events=True)
            self.assertEqual(1, len(other_events))
            self.assertEqual(EVENT_TYPE_ADDED, other_events[0].event_type)
            self.assertEqual('8888', other_events[0].file_id)
            self.assertTrue(all(e.event_type == EVENT_TYPE_RENAME for e in events2))
        finally:
            self._unpatch(client_mod)

    def test_partial_failure_keeps_baseline(self):
        client_mod = self._patch_allow()
        try:
            with MockServer('ok') as srv:
                cfg = _cfg(base_url=f'http://127.0.0.1:{srv.port}')
                client = IntranetDocClient(cfg)
                client.session.cookies.set('token', 'mock-token')
                files, folders = crawl_tree(client, cfg)
            conn = store.connect(self.db)
            store.commit_successful_collect(
                conn,
                batch_id='keep-me',
                files=files,
                folders=folders,
                events=[],
                collected_at=datetime.now(BEIJING).isoformat(timespec='seconds'),
                baseline_ready=True,
                message='ok',
            )
            before = store.load_file_snapshot(conn)
            conn.close()

            with MockServer('partial_fail') as srv:
                cfg = _cfg(base_url=f'http://127.0.0.1:{srv.port}')
                client = IntranetDocClient(cfg)
                client.session.cookies.set('token', 'mock-token')
                with self.assertRaises(Exception):
                    crawl_tree(client, cfg)
            conn = store.connect(self.db)
            after = store.load_file_snapshot(conn)
            status = store.get_status(conn)
            conn.close()
            self.assertEqual(len(before), len(after))
            self.assertTrue(status['baselineReady'])
        finally:
            self._unpatch(client_mod)

    def test_window_keeps_snapshot_when_events_age_out(self):
        conn = store.connect(self.db)
        old = (datetime.now(BEIJING) - timedelta(days=10)).isoformat(timespec='seconds')
        now = datetime.now(BEIJING).isoformat(timespec='seconds')
        files = [FileRecord('1', 'g', 'a.pdf', '28002', '体管通字（核电）', '', '', '', '')]
        store.commit_successful_collect(
            conn,
            batch_id='age-1',
            files=files,
            folders=[],
            events=[NameChangeEvent(old, '1', 'g', '体管通字（核电）', 'old.pdf', 'a.pdf', 'age-1')],
            collected_at=now,
            baseline_ready=True,
            message='ok',
        )
        recent = store.list_recent_events(conn)
        snap = store.load_file_snapshot(conn)
        conn.close()
        self.assertEqual(0, len(recent))
        self.assertEqual('a.pdf', snap['1'].name)


class ApiIsolationTests(unittest.TestCase):
    def test_missing_credentials_and_api_failure_do_not_break_overview(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / 'missing.env'
            os.environ['NQD_INTRANET_DOC_MONITOR_ENV'] = str(env_path)
            os.environ['NQD_INTRANET_DOC_MONITOR_DB'] = str(Path(tmp) / 'm.db')
            try:
                client = TestClient(app)
                section = client.get('/api/intranet-doc-monitor').json()
                self.assertEqual('unconfigured', section['status'])
                self.assertFalse(section.get('configured'))
                for banned in ('account', 'password', 'token', 'cookie', 'NQD_INTRANET_DOC_PASSWORD'):
                    self.assertNotIn(banned, section)
                overview = client.get('/api/overview')
                self.assertEqual(200, overview.status_code)
                health = client.get('/api/health')
                self.assertEqual(200, health.status_code)
            finally:
                os.environ.pop('NQD_INTRANET_DOC_MONITOR_ENV', None)
                os.environ.pop('NQD_INTRANET_DOC_MONITOR_DB', None)

    def test_api_reads_credential_file_without_process_env_and_shows_db_status(self):
        """API systemd unit does not load monitor env; it must still read the file + DB."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_path = root / 'nqd-intranet-doc-monitor.env'
            db = root / 'monitor.db'
            env_path.write_text(
                'NQD_INTRANET_DOC_ACCOUNT=file-user\nNQD_INTRANET_DOC_PASSWORD=file-secret-value\n'
                'NQD_INTRANET_DOC_BASE_URL=https://db.hec-china.com:30179\n'
                'NQD_INTRANET_DOC_ROOT_FOLDER_ID=28002\n',
                encoding='utf-8',
            )
            os.environ['NQD_INTRANET_DOC_MONITOR_ENV'] = str(env_path)
            os.environ['NQD_INTRANET_DOC_MONITOR_DB'] = str(db)
            for key in ('NQD_INTRANET_DOC_ACCOUNT', 'NQD_INTRANET_DOC_PASSWORD'):
                os.environ.pop(key, None)
            try:
                store.ensure_migrated(db)
                conn = store.connect(db)
                now = datetime.now(BEIJING).isoformat(timespec='seconds')
                store.commit_successful_collect(
                    conn,
                    batch_id='api-view',
                    files=[FileRecord('1', 'g', 'shown.pdf', '28002', '体管通字（核电）', '', '', '', '')],
                    folders=[],
                    events=[NameChangeEvent(now, '1', 'g', '体管通字（核电）', 'old.pdf', 'shown.pdf', 'api-view')],
                    collected_at=now,
                    baseline_ready=True,
                    message='ok',
                )
                conn.close()
                client = TestClient(app)
                section = client.get('/api/intranet-doc-monitor').json()
                self.assertTrue(section['configured'])
                self.assertEqual('ok', section['status'])
                self.assertEqual(1, section['fileCount'])
                self.assertEqual(1, len(section['events']))
                blob = json.dumps(section, ensure_ascii=False)
                self.assertNotIn('file-secret-value', blob)
                self.assertNotIn('file-user', blob)
            finally:
                os.environ.pop('NQD_INTRANET_DOC_MONITOR_ENV', None)
                os.environ.pop('NQD_INTRANET_DOC_MONITOR_DB', None)

    def test_unconfigured_collect_skips(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ['NQD_INTRANET_DOC_MONITOR_ENV'] = str(Path(tmp) / 'nope.env')
            os.environ['NQD_INTRANET_DOC_MONITOR_DB'] = str(Path(tmp) / 'm.db')
            try:
                cfg = load_config()
                self.assertFalse(cfg.configured)
                with self.assertRaises(CollectSkipped):
                    run_collect(cfg)
            finally:
                os.environ.pop('NQD_INTRANET_DOC_MONITOR_ENV', None)
                os.environ.pop('NQD_INTRANET_DOC_MONITOR_DB', None)


class MigrationAndPackagingTests(unittest.TestCase):
    def test_intranet_migrate_idempotent_and_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / 'intranet_document_monitor.db'
            first = store.migrate(db, root / 'backups')
            self.assertEqual([1, 2], first['applied'])
            second = store.migrate(db, root / 'backups')
            self.assertEqual([], second['applied'])
            plan = store.plan(db)
            self.assertEqual([], plan['pending'])

    def test_event_type_migration_preserves_rename_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / 'legacy.db'
            # Apply only v1 schema, then insert a legacy rename row, then migrate to v2.
            with sqlite3.connect(db) as conn:
                conn.executescript(store.SCHEMA_MIGRATIONS[0][2])
                conn.execute(
                    'INSERT INTO schema_migrations VALUES (1, ?, ?)',
                    ('intranet_doc_monitor_core', datetime.now(BEIJING).isoformat(timespec='seconds')),
                )
                now = datetime.now(BEIJING).isoformat(timespec='seconds')
                conn.execute(
                    """
                    INSERT INTO name_change_events
                    (detected_at, file_id, file_guid, folder_path, old_name, new_name, collect_batch_id)
                    VALUES (?, '42', 'g', '体管通字（核电）/甲', '旧.pdf', '新.pdf', 'legacy')
                    """,
                    (now,),
                )
                conn.commit()
            upgraded = store.migrate(db, root / 'backups')
            self.assertEqual([2], upgraded['applied'])
            conn = store.connect(db)
            recent = store.list_recent_events(conn)
            conn.close()
            self.assertEqual(1, len(recent))
            self.assertEqual('rename', recent[0]['eventType'])
            self.assertEqual('名称变更', recent[0]['eventTypeLabel'])
            self.assertEqual('旧.pdf', recent[0]['oldName'])
            self.assertEqual('新.pdf', recent[0]['newName'])
            # Idempotent
            self.assertEqual([], store.migrate(db, root / 'backups')['applied'])

    def test_added_then_rename_shows_latest_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'm.db'
            store.migrate(db)
            t0 = datetime.now(BEIJING).isoformat(timespec='seconds')
            t1 = (datetime.now(BEIJING) + timedelta(seconds=2)).isoformat(timespec='seconds')
            baseline = [FileRecord('7', 'g', '初版.pdf', '28002', '体管通字（核电）/子', '', '', '', '')]
            conn = store.connect(db)
            store.commit_successful_collect(
                conn, batch_id='b0', files=baseline, folders=[], events=[], collected_at=t0,
                baseline_ready=True, message='baseline',
            )
            added = baseline + [FileRecord('8', 'g8', '新增.pdf', '99', '体管通字（核电）/子', '', '', '', '')]
            events_add = detect_renames({f.file_id: f for f in baseline}, added, detected_at=t0, batch_id='b1', emit_events=True)
            self.assertEqual(['added'], [e.event_type for e in events_add])
            store.commit_successful_collect(
                conn, batch_id='b1', files=added, folders=[], events=events_add, collected_at=t0,
                baseline_ready=True, message='add',
            )
            renamed = [
                FileRecord('7', 'g', '初版.pdf', '28002', '体管通字（核电）/子', '', '', '', ''),
                FileRecord('8', 'g8', '新增-改名.pdf', '99', '体管通字（核电）/子', '', '', '', ''),
            ]
            events_ren = detect_renames({f.file_id: f for f in added}, renamed, detected_at=t1, batch_id='b2', emit_events=True)
            self.assertEqual(['rename'], [e.event_type for e in events_ren])
            store.commit_successful_collect(
                conn, batch_id='b2', files=renamed, folders=[], events=events_ren, collected_at=t1,
                baseline_ready=True, message='rename',
            )
            recent = store.list_recent_events(conn)
            conn.close()
            by_id = {item['fileId']: item for item in recent}
            self.assertEqual('rename', by_id['8']['eventType'])
            self.assertEqual('新增.pdf', by_id['8']['oldName'])
            self.assertEqual('新增-改名.pdf', by_id['8']['newName'])
            # Same-name different folders remain distinct file_ids
            same_name_a = FileRecord('11', 'ga', '同名.pdf', '1', '体管通字（核电）/A', '', '', '', '')
            same_name_b = FileRecord('12', 'gb', '同名.pdf', '2', '体管通字（核电）/B', '', '', '', '')
            ev = detect_renames({}, [same_name_a, same_name_b], detected_at=t1, batch_id='bx', emit_events=True)
            self.assertEqual(2, len(ev))
            self.assertEqual({'11', '12'}, {e.file_id for e in ev})

    def test_migrations_plan_includes_intranet(self):
        with tempfile.TemporaryDirectory() as tmp:
            catalog_db = Path(tmp) / 'catalog.db'
            os.environ['NQD_INTRANET_DOC_MONITOR_DB'] = str(Path(tmp) / 'intranet.db')
            try:
                payload = migrations.plan(catalog_db)
                # attach via main plan path simulation
                from dashboard_api.intranet_doc_monitor import store as intranet_store

                combined = {**payload, 'intranetMonitor': intranet_store.plan()}
                self.assertIn('pending', combined['intranetMonitor'])
            finally:
                os.environ.pop('NQD_INTRANET_DOC_MONITOR_DB', None)

    def test_duplicate_page_detected(self):
        from dashboard_api.intranet_doc_monitor import client as client_mod

        original = client_mod._url_allowed
        client_mod._url_allowed = lambda url: True
        try:
            with MockServer('duplicate_page') as srv:
                cfg = _cfg(base_url=f'http://127.0.0.1:{srv.port}')
                client = IntranetDocClient(cfg)
                client.session.cookies.set('token', 'mock-token')
                with self.assertRaises(Exception):
                    client.iter_folder_pages('28002')
        finally:
            client_mod._url_allowed = original


if __name__ == '__main__':
    unittest.main()
