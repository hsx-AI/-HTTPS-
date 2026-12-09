"""Sidebar health rules and latest-rename-per-file window."""
from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from dashboard_api.intranet_doc_monitor import status as health
from dashboard_api.intranet_doc_monitor import store
from dashboard_api.intranet_doc_monitor.store import FileRecord, NameChangeEvent
from dashboard_api.main import app

BEIJING = timezone(timedelta(hours=8))


class HealthStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / 'm.db'
        self.env = Path(self.tmp.name) / 'env'
        os.environ['NQD_INTRANET_DOC_MONITOR_DB'] = str(self.db)
        os.environ['NQD_INTRANET_DOC_MONITOR_ENV'] = str(self.env)
        os.environ['NQD_INTRANET_DOC_OVERDUE_GRACE_MINUTES'] = '60'

    def tearDown(self):
        for key in (
            'NQD_INTRANET_DOC_MONITOR_DB',
            'NQD_INTRANET_DOC_MONITOR_ENV',
            'NQD_INTRANET_DOC_OVERDUE_GRACE_MINUTES',
            'NQD_INTRANET_DOC_ACCOUNT',
            'NQD_INTRANET_DOC_PASSWORD',
        ):
            os.environ.pop(key, None)
        self.tmp.cleanup()

    def test_unconfigured_and_api_health_endpoint(self):
        client = TestClient(app)
        payload = client.get('/api/intranet-doc-monitor/health').json()
        self.assertFalse(payload['ok'])
        self.assertEqual('尚未配置', payload['reason'])
        self.assertNotIn('password', payload)

    def test_failure_beats_old_baseline(self):
        self.env.write_text(
            'NQD_INTRANET_DOC_ACCOUNT=u\nNQD_INTRANET_DOC_PASSWORD=p\n'
            'NQD_INTRANET_DOC_BASE_URL=https://db.hec-china.com:30179\n',
            encoding='utf-8',
        )
        store.ensure_migrated(self.db)
        conn = store.connect(self.db)
        now = datetime.now(BEIJING).isoformat(timespec='seconds')
        store.commit_successful_collect(
            conn,
            batch_id='base',
            files=[FileRecord('1', 'g', 'a.pdf', '28002', '体管通字（核电）', '', '', '', '')],
            folders=[],
            events=[],
            collected_at=now,
            baseline_ready=True,
            message='ok',
        )
        store.set_attempt(conn, status='error', message='登录失败：账号或密码错误')
        conn.commit()
        conn.close()
        with patch.object(health, '_systemctl_available', return_value=False):
            result = health.build_sidebar_status()
        self.assertFalse(result['ok'])
        self.assertEqual('登录失败', result['reason'])

    def test_overdue_after_schedule_plus_grace(self):
        self.env.write_text(
            'NQD_INTRANET_DOC_ACCOUNT=u\nNQD_INTRANET_DOC_PASSWORD=p\n'
            'NQD_INTRANET_DOC_BASE_URL=https://db.hec-china.com:30179\n',
            encoding='utf-8',
        )
        store.ensure_migrated(self.db)
        conn = store.connect(self.db)
        yesterday = (datetime.now(BEIJING) - timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0)
        store.commit_successful_collect(
            conn,
            batch_id='old',
            files=[FileRecord('1', 'g', 'a.pdf', '28002', '体管通字（核电）', '', '', '', '')],
            folders=[],
            events=[],
            collected_at=yesterday.isoformat(timespec='seconds'),
            baseline_ready=True,
            message='ok',
        )
        conn.close()
        fake_now = datetime.now(BEIJING).replace(hour=10, minute=0, second=0, microsecond=0)
        with patch.object(health, '_systemctl_available', return_value=False), patch.object(health, '_now_beijing', return_value=fake_now):
            result = health.build_sidebar_status()
        self.assertFalse(result['ok'])
        self.assertEqual('已超过应采集时间', result['reason'])

    def test_oneshot_inactive_not_failure_on_mac(self):
        self.env.write_text(
            'NQD_INTRANET_DOC_ACCOUNT=u\nNQD_INTRANET_DOC_PASSWORD=p\n'
            'NQD_INTRANET_DOC_BASE_URL=https://db.hec-china.com:30179\n',
            encoding='utf-8',
        )
        store.ensure_migrated(self.db)
        conn = store.connect(self.db)
        now = datetime.now(BEIJING).isoformat(timespec='seconds')
        store.commit_successful_collect(
            conn,
            batch_id='fresh',
            files=[FileRecord('1', 'g', 'a.pdf', '28002', '体管通字（核电）', '', '', '', '')],
            folders=[],
            events=[],
            collected_at=now,
            baseline_ready=True,
            message='ok',
        )
        conn.close()
        with patch.object(health, '_systemctl_available', return_value=False):
            result = health.build_sidebar_status()
        self.assertTrue(result['ok'])
        self.assertEqual('ok', result['state'])


class LatestRenameWindowTests(unittest.TestCase):
    def test_latest_per_file_and_independent_folders(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'm.db'
            store.ensure_migrated(db)
            conn = store.connect(db)
            t1 = (datetime.now(BEIJING) - timedelta(days=2)).isoformat(timespec='seconds')
            t2 = (datetime.now(BEIJING) - timedelta(days=1)).isoformat(timespec='seconds')
            files = [
                FileRecord('10', 'g1', '乙.pdf', '1', '体管通字（核电）/甲目录', '', '', '', ''),
                FileRecord('20', 'g2', '同名.pdf', '2', '体管通字（核电）/乙目录', '', '', '', ''),
            ]
            store.commit_successful_collect(
                conn,
                batch_id='b1',
                files=files,
                folders=[],
                events=[
                    NameChangeEvent(t1, '10', 'g1', '体管通字（核电）/甲目录', '甲.pdf', '乙.pdf', 'b1'),
                    NameChangeEvent(t1, '20', 'g2', '体管通字（核电）/乙目录', '旧同名.pdf', '同名.pdf', 'b1'),
                ],
                collected_at=t1,
                baseline_ready=True,
                message='ok',
            )
            store.commit_successful_collect(
                conn,
                batch_id='b2',
                files=[
                    FileRecord('10', 'g1', '丙.pdf', '1', '体管通字（核电）/甲目录', '', '', '', ''),
                    files[1],
                ],
                folders=[],
                events=[NameChangeEvent(t2, '10', 'g1', '体管通字（核电）/甲目录', '乙.pdf', '丙.pdf', 'b2')],
                collected_at=t2,
                baseline_ready=True,
                message='ok',
            )
            recent = store.list_recent_events(conn)
            conn.close()
            by_file = {item['fileId']: item for item in recent}
            self.assertEqual('乙.pdf', by_file['10']['oldName'])
            self.assertEqual('丙.pdf', by_file['10']['newName'])
            self.assertEqual('体管通字（核电）/甲目录', by_file['10']['folderPath'])
            self.assertEqual('体管通字（核电）/乙目录', by_file['20']['folderPath'])
            self.assertEqual(2, len(recent))


if __name__ == '__main__':
    unittest.main()
