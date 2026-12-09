"""Multi-PDF batch manage, edit, delete, and selected-batch comparison."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.platypus import PageBreak, SimpleDocTemplate, Table, TableStyle

from dashboard_api import pdf_catalog, pdf_comparison
from dashboard_api.main import app

pdfmetrics.registerFont(UnicodeCIDFont('STSong-Light'))


def make_pdf(codes):
    stream = io.BytesIO()
    document = SimpleDocTemplate(stream, pagesize=(950, 750), leftMargin=25, rightMargin=25, topMargin=25, bottomMargin=25)
    header = ['序\n号', '质量计划名称', '文件编号', '厂内编号', '质保分\n级', '版本号', '发布日期', '实际提交\n日期', '审批/实施\n状态', '批准函号', '负责单位']
    widths = [40, 110, 95, 90, 60, 55, 85, 85, 90, 90, 90]
    rows = [[str(i + 1), f'计划{i}', code, f'0{i:03}', 'Q1', 'A01', '2026-11-01', '2026-11-02', '待审批', f'函{i}', '虚构单位'] for i, code in enumerate(codes)]
    style = TableStyle([('GRID', (0, 0), (-1, -1), .5, colors.black), ('FONTNAME', (0, 0), (-1, -1), 'STSong-Light'), ('FONTSIZE', (0, 0), (-1, -1), 7)])
    story = [Table([header, *rows], colWidths=widths, style=style), PageBreak()]
    document.build(story)
    return stream.getvalue()


class MultiPdfBatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'catalog.db'
        self.env = patch.dict(os.environ, {'PLAN_CATALOG_PATH': str(self.path), 'DASHBOARD_ADMIN_TOKEN': 'test-admin'})
        self.env.start()
        self.client = TestClient(app)
        self.auth = {'Authorization': 'Bearer test-admin'}

    def tearDown(self):
        self.client.close()
        self.env.stop()
        self.tmp.cleanup()

    def _commit(self, filename, codes, edits=None):
        pdf = make_pdf(codes)
        preview = self.client.post('/api/catalog/pdf/preview', content=pdf, headers=self.auth).json()
        rows = preview['rows']
        if edits:
            for index, values in edits.items():
                rows[index]['values'] = values
        payload = {
            'filename': filename,
            'headers': preview['headers'],
            'rows': rows,
            'matchedPages': preview['matchedPages'],
            'totalPages': preview['totalPages'],
        }
        return self.client.post('/api/catalog/pdf/commit', headers={**self.auth, 'Content-Type': 'application/json'}, content=json.dumps(payload, ensure_ascii=False)).json()

    def test_multi_import_edit_delete_and_selection(self):
        first = self._commit('清单甲.pdf', ['CODE-A', 'CODE-B'])
        second = self._commit('清单甲.pdf', ['CODE-A', 'CODE-C'])  # same filename, new batch
        self.assertNotEqual(first['batchId'], second['batchId'])
        batches = self.client.get('/api/catalog/pdf/batches').json()['batches']
        self.assertEqual(2, len(batches))

        # Preview edit retained on commit
        edited_values = ['1', '计划改', 'CODE-EDIT', '0007', 'Q1', 'A01', '2026-11-01', '', '待审批', '', '单位']
        third = self._commit('清单乙.pdf', ['CODE-X'], edits={0: edited_values})
        detail = self.client.get(f"/api/catalog/pdf/batches/{third['batchId']}").json()
        self.assertEqual('CODE-EDIT', detail['rows'][0]['values'][2])
        self.assertEqual('0007', detail['rows'][0]['values'][3])
        self.assertEqual('', detail['rows'][0]['values'][7])

        # Update one row only
        updated = self.client.put(
            f"/api/catalog/pdf/batches/{third['batchId']}/rows/1",
            headers={**self.auth, 'Content-Type': 'application/json'},
            content=json.dumps({'values': ['1', '计划改2', 'CODE-EDIT2', '0007', 'Q1', 'A01', '2026-11-01', '', '待审批', '', '单位']}),
        )
        self.assertEqual(200, updated.status_code)
        again = self.client.get(f"/api/catalog/pdf/batches/{third['batchId']}").json()
        self.assertEqual('CODE-EDIT2', again['rows'][0]['values'][2])
        self.assertEqual('0007', again['rows'][0]['values'][3])

        # Unauthorized delete rejected
        self.assertEqual(401, self.client.delete(f"/api/catalog/pdf/batches/{first['batchId']}").status_code)
        self.assertEqual(2, len([b for b in self.client.get('/api/catalog/pdf/batches').json()['batches'] if b['batchId'] in (first['batchId'], second['batchId'])]))

        # Delete one batch leaves the other
        deleted = self.client.delete(f"/api/catalog/pdf/batches/{first['batchId']}", headers=self.auth)
        self.assertEqual(200, deleted.status_code)
        remaining = {b['batchId'] for b in self.client.get('/api/catalog/pdf/batches').json()['batches']}
        self.assertNotIn(first['batchId'], remaining)
        self.assertIn(second['batchId'], remaining)

        # Explicit empty selection does not fall back to latest
        empty = self.client.get('/api/catalog/pdf/comparison/sections', params={'batchIds': ''}).json()
        self.assertFalse(empty['hasPdf'])
        self.assertTrue(empty['selectionRequired'])
        self.assertIn('请选择至少一份清单', empty['message'])

        # Selected batches only
        only_second = self.client.get('/api/catalog/pdf/comparison/sections', params={'batchIds': str(second['batchId'])}).json()
        self.assertTrue(only_second['hasPdf'])
        self.assertEqual(1, only_second['selectedCount'] if 'selectedCount' in only_second else len(only_second['selectedBatches']))

    def test_multi_batch_duplicate_codes_keep_sources(self):
        a = self._commit('A.pdf', ['DUP-1'])
        b = self._commit('B.pdf', ['DUP-1'])
        result = pdf_comparison.compare(batch_ids_raw=f"{a['batchId']},{b['batchId']}")
        matched = [g for g in result['groups'] if g['matchCode'] == 'DUP-1']
        self.assertEqual(1, len(matched))
        self.assertEqual(2, matched[0]['mineCount'])
        filenames = {item['filename'] for item in matched[0]['mine']}
        self.assertEqual({'A.pdf', 'B.pdf'}, filenames)


if __name__ == '__main__':
    unittest.main()
