import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import Workbook

from cgn_import import import_excel
from dashboard_api import pdf_catalog
from dashboard_api.main import app
from test_dashboard_feedback import create_snapshot
from test_pdf_catalog import make_pdf


class PdfComparisonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.ae, self.cgn, self.catalog = root / 'ae.db', root / 'cgn.db', root / 'catalog.db'
        create_snapshot(self.ae)
        with sqlite3.connect(self.ae) as conn:
            conn.execute('DELETE FROM documents')
            columns = [r[1] for r in conn.execute('PRAGMA table_info(documents)')]
            for code in ('A', 'B', 'C', 'D', 'O', ''):
                values = {name: '' for name in columns}
                values.update({'文件编号': code, '文件名称': f'AE-{code}', '文件版本': 'V1', '流程状态': '完成', 'fetched_at': '2026-11-25'})
                conn.execute('INSERT INTO documents (' + ','.join('"'+c+'"' for c in columns) + ') VALUES (' + ','.join('?' for _ in columns) + ')', [values[c] for c in columns])
        book = Workbook(); sheet = book.active
        sheet.append(['质量计划名称', '质量计划编码', '版本', '状态'])
        sheet.append(['广核A', 'A', 'V2', '审查中'])
        sheet.append(['广核A新版', 'A', 'V3', '审批中'])
        sheet.append(['广核B', 'B', 'V2', '审查中'])
        sheet.append(['广核B新版', 'B', 'V3', '审批中'])
        source = root / 'cgn.xlsx'; book.save(source); book.close()
        import_excel(self.cgn, source)
        self.env = patch.dict(os.environ, {'ECS_DB_PATH': str(self.ae), 'CGN_DB_PATH': str(self.cgn), 'PLAN_CATALOG_PATH': str(self.catalog)})
        self.env.start()
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close(); self.env.stop(); self.tmp.cleanup()

    def save_pdf(self, codes):
        data = pdf_catalog.extract(make_pdf(first=5, second=len(codes)-5))
        for row, code in zip(data['rows'], codes):
            row['values'][2] = code
            row['values'][5] = 'A' if code == 'X-A' else 'V1'
        pdf_catalog.save(data, '虚构清单.pdf')

    def test_group_relations_and_missing_codes(self):
        self.assertFalse(self.client.get('/api/catalog/pdf/comparison').json()['hasPdf'])
        self.save_pdf(['A', 'A', 'B', 'C', 'C', 'D', 'M', '', 'X-A'])
        result = self.client.get('/api/catalog/pdf/comparison', params={'source': 'ae'}).json()
        self.assertTrue(result['hasPdf'])
        self.assertEqual(9, result['total'])  # Six numbered PDF groups, owner-only O, two separate missing-code groups.
        groups = {g['matchCode']: g for g in result['groups'] if g['matchCode']}
        self.assertEqual((3, 2, '多对多'), (groups['A']['ownerCount'], groups['A']['mineCount'], groups['A']['relation']))
        self.assertEqual({'ae', 'cgn'}, {r['source'] for r in groups['A']['owners']})
        self.assertTrue(next(r for r in groups['A']['owners'] if r['source'] == 'cgn')['recordKey'].startswith('cgn:'))
        self.assertEqual('A', next(r for r in groups['A']['owners'] if r['source'] == 'cgn')['originalCode'])
        self.assertEqual((3, 1, '一对多'), (groups['B']['ownerCount'], groups['B']['mineCount'], groups['B']['relation']))
        self.assertEqual((1, 2, '多对一'), (groups['C']['ownerCount'], groups['C']['mineCount'], groups['C']['relation']))
        self.assertEqual('一对一', groups['D']['relation'])
        self.assertEqual('仅我方有', groups['M']['category'])
        self.assertEqual('仅业主有', groups['O']['category'])
        self.assertEqual('待核对', groups['X-A']['category'])
        self.assertEqual(2, sum(not g['matchCode'] for g in result['groups']))
        self.assertEqual(2, len([g for g in result['groups'] if g['category'] == '待核对' and not g['matchCode']]))
        self.assertEqual(3, groups['M']['mine'][0]['page'])
        self.assertEqual('B', self.client.get('/api/catalog/pdf/comparison', params={'q': 'B'}).json()['groups'][0]['matchCode'])
        self.assertEqual(1, self.client.get('/api/catalog/pdf/comparison', params={'view': '仅业主有'}).json()['total'])
        self.assertEqual(3, self.client.get('/api/catalog/pdf/comparison', params={'view': '待核对'}).json()['total'])
        self.assertEqual(0, self.client.get('/api/catalog/pdf/comparison', params={'view': '双方都有', 'q': 'O'}).json()['total'])
        sections = self.client.get('/api/catalog/pdf/comparison/sections').json()['sections']
        self.assertEqual(['B', 'D'], [g['matchCode'] for g in sections['oneToMany']['groups']])
        self.assertEqual(2, sections['oneToMany']['total'])
        self.assertEqual(['一对多', '一对一'], [g['relation'] for g in sections['oneToMany']['groups']])
        self.assertEqual({'A', 'C'}, {g['matchCode'] for g in sections['otherMatched']['groups']})
        self.assertEqual(2, sections['otherMatched']['total'])
        self.assertEqual(['M'], [g['matchCode'] for g in sections['mineOnly']['groups']])
        self.assertEqual(['O'], [g['matchCode'] for g in sections['ownerOnly']['groups']])
        self.assertEqual(3, sections['review']['total'])
        self.assertEqual((1, 3), (sections['oneToMany']['groups'][0]['mineCount'], sections['oneToMany']['groups'][0]['ownerCount']))
        self.assertEqual((1, 1), (sections['oneToMany']['groups'][1]['mineCount'], sections['oneToMany']['groups'][1]['ownerCount']))
        # Searching by file code covers both 1-to-1 and 1-to-many inside the first box.
        q_d = self.client.get('/api/catalog/pdf/comparison/sections', params={'q': 'D'}).json()['sections']
        self.assertEqual(['D'], [g['matchCode'] for g in q_d['oneToMany']['groups']])
        self.assertEqual(0, q_d['otherMatched']['total'])
        q_b = self.client.get('/api/catalog/pdf/comparison/sections', params={'q': 'B'}).json()['sections']
        self.assertEqual(['B'], [g['matchCode'] for g in q_b['oneToMany']['groups']])
        self.assertEqual(0, q_b['otherMatched']['total'])

    def test_all_pdf_rows_beyond_first_page_and_fifty(self):
        data = pdf_catalog.extract(make_pdf())
        pdf_catalog.save(data, '长清单.pdf')
        for endpoint in ('/api/health', '/api/filters', '/api/overview', '/api/documents', '/api/catalog', '/api/catalog/pdf/latest'):
            response = self.client.get(endpoint)
            self.assertEqual(200, response.status_code, endpoint + ': ' + response.text[:100])
        result = self.client.get('/api/catalog/pdf/comparison', params={'page': 3}).json()
        self.assertEqual(61, result['total'])  # 55 PDF codes plus five AE and one blank AE code.
        self.assertIn('00A-055', [g['matchCode'] for g in result['groups']])

    def test_section_pages_are_independent_and_cover_full_result(self):
        data = pdf_catalog.extract(make_pdf())
        pdf_catalog.save(data, '分页虚构清单.pdf')
        first = self.client.get('/api/catalog/pdf/comparison/sections', params={'pageSize': 10, 'mineOnlyPage': 1}).json()
        mine = first['sections']['mineOnly']
        self.assertEqual(10, mine['pageSize'])
        self.assertGreaterEqual(mine['total'], 11)
        self.assertEqual(10, len(mine['groups']))
        self.assertEqual(1, mine['page'])
        self.assertEqual((mine['total'] + 9) // 10, mine['pageCount'])
        page2 = self.client.get(
            '/api/catalog/pdf/comparison/sections',
            params={'pageSize': 10, 'mineOnlyPage': 2, 'oneToManyPage': 1, 'ownerOnlyPage': 1},
        ).json()['sections']
        self.assertEqual(2, page2['mineOnly']['page'])
        self.assertEqual(1, page2['oneToMany']['page'])
        self.assertNotEqual(
            {g['matchCode'] for g in mine['groups']},
            {g['matchCode'] for g in page2['mineOnly']['groups']},
        )
        # Out-of-range page clamps instead of returning an empty slice past the end.
        clamped = self.client.get(
            '/api/catalog/pdf/comparison/sections',
            params={'pageSize': 10, 'mineOnlyPage': 999},
        ).json()['sections']['mineOnly']
        self.assertEqual(clamped['pageCount'], clamped['page'])
        self.assertTrue(clamped['groups'])
        # Groups stay intact: mine and owners for a one-to-many group travel together.
        for group in first['sections']['oneToMany']['groups']:
            self.assertEqual(group['mineCount'], len(group['mine']))
            self.assertEqual(group['ownerCount'], len(group['owners']))

    def test_manual_row_participates_in_comparison(self):
        self.env.stop()
        self.env = patch.dict(os.environ, {
            'ECS_DB_PATH': str(self.ae),
            'CGN_DB_PATH': str(self.cgn),
            'PLAN_CATALOG_PATH': str(self.catalog),
            'DASHBOARD_ADMIN_TOKEN': 'test-admin',
        })
        self.env.start()
        self.client.close()
        self.client = TestClient(app)
        self.save_pdf(['KEEP-1', 'KEEP-2', 'KEEP-3', 'KEEP-4', 'KEEP-5', 'KEEP-6'])
        batch_id = self.client.get('/api/catalog/pdf/batches').json()['batches'][0]['batchId']
        added = self.client.post(
            f'/api/catalog/pdf/batches/{batch_id}/rows',
            headers={'Authorization': 'Bearer test-admin'},
            json={'values': ['7', '手工对比计划', 'MANUAL-CMP-001', 'IN-M', '', 'A', '', '', '', '', '虚构单位']},
        )
        self.assertEqual(200, added.status_code, added.text)
        self.assertIsNone(added.json()['page'])
        sections = self.client.get(
            '/api/catalog/pdf/comparison/sections',
            params={'batchIds': str(batch_id), 'pageSize': 50},
        ).json()['sections']
        mine_codes = {g['matchCode'] for g in sections['mineOnly']['groups']}
        self.assertIn('MANUAL-CMP-001', mine_codes)
        manual_group = next(g for g in sections['mineOnly']['groups'] if g['matchCode'] == 'MANUAL-CMP-001')
        self.assertEqual(1, manual_group['mineCount'])
        self.assertIsNone(manual_group['mine'][0]['page'])

    def test_multiline_file_code_matches_ae_and_cgn_including_legacy_batch(self):
        import json as _json
        code_ae = 'HYT-MS80-VQH-YHPE5001'
        code_cgn = 'HYT-MS80-VQH-YHPE00037'
        # Add target codes to temporary AE and CGN snapshots
        with sqlite3.connect(self.ae) as conn:
            columns = [r[1] for r in conn.execute('PRAGMA table_info(documents)')]
            values = {name: '' for name in columns}
            values.update({'文件编号': code_ae, '文件名称': 'AE-主泵计划', '文件版本': 'V1', '流程状态': '完成', 'fetched_at': '2026-12-18'})
            conn.execute('INSERT INTO documents (' + ','.join('"' + c + '"' for c in columns) + ') VALUES (' + ','.join('?' for _ in columns) + ')', [values[c] for c in columns])

        book = Workbook()
        sheet = book.active
        sheet.append(['质量计划名称', '质量计划编码', '版本', '状态'])
        sheet.append(['广核稳压器计划', code_cgn, 'V2', '审查中'])
        cgn_xlsx = Path(self.tmp.name) / 'cgn_extra.xlsx'
        book.save(cgn_xlsx)
        book.close()
        import_excel(self.cgn, cgn_xlsx)

        # Insert a legacy batch containing raw newlines/spaces directly in SQLite (simulating already-imported history)
        with sqlite3.connect(self.catalog) as conn:
            pdf_catalog.ensure_schema(conn)
            conn.execute(
                'INSERT INTO pdf_catalog_batches (id, filename, imported_at, matched_pages, total_pages, row_count) VALUES (77, ?, ?, ?, ?, ?)',
                ('历史换行编号.pdf', '2026-11-10T00:00:00+08:00', '[1]', 1, 2),
            )
            r1 = ['1', '主泵计划', 'HYT-MS80-VQ\nH-YHPE5001', '', 'Q1', 'V1', '', '', '待审批', '', '单位甲']
            r2 = ['2', '稳压器计划', 'HYT-MS80-VQ \u3000\nH-YHPE00037', '', 'Q1', 'V2', '', '', '待审批', '', '单位乙']
            conn.execute('INSERT INTO pdf_catalog_rows VALUES (77, 1, 1, 2, ?)', (_json.dumps(r1, ensure_ascii=False),))
            conn.execute('INSERT INTO pdf_catalog_rows VALUES (77, 2, 1, 3, ?)', (_json.dumps(r2, ensure_ascii=False),))

        res = self.client.get('/api/catalog/pdf/comparison', params={'batchIds': '77', 'pageSize': 100}).json()
        groups = {g['matchCode']: g for g in res['groups']}
        self.assertIn(code_ae, groups)
        self.assertIn(code_cgn, groups)
        self.assertEqual(('双方都有', '一对一', 1, 1), (groups[code_ae]['category'], groups[code_ae]['relation'], groups[code_ae]['mineCount'], groups[code_ae]['ownerCount']))
        self.assertEqual(('双方都有', '一对一', 1, 1), (groups[code_cgn]['category'], groups[code_cgn]['relation'], groups[code_cgn]['mineCount'], groups[code_cgn]['ownerCount']))
        self.assertEqual(code_ae, groups[code_ae]['mine'][0]['originalCode'])
        self.assertEqual(code_cgn, groups[code_cgn]['mine'][0]['originalCode'])


if __name__ == '__main__':
    unittest.main()
