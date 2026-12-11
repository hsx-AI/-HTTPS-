"""Runtime bootstrap: service-owned DBs init; AE/CGN snapshots stay absent."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from dashboard_api import bootstrap, migrations, pdf_catalog
from dashboard_api.main import app
from tests.test_pdf_catalog import make_pdf


class BootstrapRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ae = self.root / 'ecs_documents.db'
        self.cgn = self.root / 'cgn_documents.db'
        self.catalog = self.root / 'quality_plan_catalog.db'
        self.activity = self.root / 'quality_plan_activity.db'
        self.intranet = self.root / 'intranet_document_monitor.db'
        self.env = patch.dict(
            os.environ,
            {
                'ECS_DB_PATH': str(self.ae),
                'CGN_DB_PATH': str(self.cgn),
                'PLAN_CATALOG_PATH': str(self.catalog),
                'PLAN_ACTIVITY_PATH': str(self.activity),
                'NQD_INTRANET_DOC_MONITOR_DB': str(self.intranet),
                'DASHBOARD_ADMIN_TOKEN': 'test-admin',
                'NQD_SKIP_RUNTIME_DB_INIT': '',
            },
            clear=False,
        )
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_bootstrap_creates_service_dbs_not_snapshots(self):
        result = bootstrap.initialize_service_databases()
        self.assertFalse(result['skipped'])
        self.assertTrue(self.catalog.exists())
        self.assertTrue(self.activity.exists())
        self.assertTrue(self.intranet.exists())
        self.assertFalse(self.ae.exists())
        self.assertFalse(self.cgn.exists())
        with sqlite3.connect(self.catalog) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({'plans', 'document_notes', 'pdf_catalog_batches', 'schema_migrations'} <= tables)
            self.assertEqual(0, conn.execute('SELECT COUNT(*) FROM plans').fetchone()[0])
        with sqlite3.connect(self.activity) as conn:
            self.assertEqual(0, conn.execute('SELECT COUNT(*) FROM plan_activity').fetchone()[0])
        again = bootstrap.initialize_service_databases()
        self.assertEqual([], again['catalog']['applied'])
        self.assertEqual([], again['activity']['applied'])
        self.assertEqual([], again['intranetMonitor']['applied'])

    def test_import_does_not_create_dbs(self):
        # Import path already happened at module load; ensure helper is not auto-run.
        self.assertFalse(self.catalog.exists())
        self.assertFalse(self.activity.exists())
        self.assertFalse(self.intranet.exists())

    def test_migrations_plan_is_readonly(self):
        plan = migrations.plan_all()
        self.assertFalse(self.catalog.exists())
        self.assertFalse(self.activity.exists())
        self.assertTrue(plan['catalog']['pending'])
        self.assertTrue(plan['activity']['pending'])

    def test_pdf_survives_restart_via_persistent_catalog(self):
        bootstrap.initialize_service_databases()
        auth = {'Authorization': 'Bearer test-admin'}
        with TestClient(app) as client:
            pdf = make_pdf(first=3, second=2)
            saved = client.post('/api/catalog/pdf/import?filename=演示重启清单.pdf', content=pdf, headers=auth)
            self.assertEqual(200, saved.status_code, saved.text)
            batch_id = saved.json()['batchId']
            edited = client.put(
                f'/api/catalog/pdf/batches/{batch_id}/rows/1',
                headers=auth,
                json={'values': ['1', '【演示】重启后仍在', '00A-001', '0B001', 'Q1', 'A01', '2026-11-01', '', '待审批', '', '虚构单位']},
            )
            self.assertEqual(200, edited.status_code, edited.text)
        # New client / process boundary: data must come from catalog file, not memory.
        with TestClient(app) as client:
            batches = client.get('/api/catalog/pdf/batches').json()
            self.assertEqual(1, batches['total'])
            detail = client.get(f'/api/catalog/pdf/batches/{batch_id}').json()
            self.assertEqual('【演示】重启后仍在', detail['rows'][0]['values'][1])
            # Confirm extracted table rows are stored; original PDF bytes are not archived.
            self.assertTrue(self.catalog.exists())
            self.assertFalse(any(self.root.glob('*.pdf')))


if __name__ == '__main__':
    unittest.main()
