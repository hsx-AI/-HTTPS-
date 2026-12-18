import io
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.platypus import SimpleDocTemplate, PageBreak, Paragraph, Table, TableStyle

from dashboard_api import pdf_catalog
from dashboard_api.main import app


pdfmetrics.registerFont(UnicodeCIDFont('STSong-Light'))


def make_pdf(first=28, second=27, target=True, text_layer=True):
    stream = io.BytesIO()
    document = SimpleDocTemplate(stream, pagesize=(950, 750), leftMargin=25, rightMargin=25, topMargin=25, bottomMargin=25)
    styles = getSampleStyleSheet()
    story = []
    if text_layer:
        story.append(Paragraph('封面', styles['Title']))
    story.append(PageBreak())
    story.append(Table([['无关表格', '文件编号'], ['忽略', 'X-1']], colWidths=[100, 100], style=TableStyle([('GRID', (0, 0), (-1, -1), .5, colors.black)])))
    if target:
        header = ['序\n号', '质量计划名称', '文件编号', '厂内编号', '质保分\n级', '版本号', '发布日期', '实际提交\n日期', '审批/实施\n状态', '批准函号', '负责单位']
        widths = [40, 110, 95, 90, 60, 55, 85, 85, 90, 90, 90]
        def plan_rows(start, count):
            return [[str(i), '计划\n甲' if i == 1 else f'计划{i}', f'00A-{i:03}', f'0B{i:03}', 'Q1', 'A01', '2026-11-01', '' if i == 1 else '2026-11-02', '待审批', '' if i == 1 else f'函{i}', '虚构单位'] for i in range(start, start + count)]
        style = TableStyle([('GRID', (0, 0), (-1, -1), .5, colors.black), ('FONTNAME', (0, 0), (-1, -1), 'STSong-Light'), ('FONTSIZE', (0, 0), (-1, -1), 7), ('VALIGN', (0, 0), (-1, -1), 'TOP')])
        story.append(Table([header, *plan_rows(1, first)], colWidths=widths, rowHeights=[30, 27, *([19] * (first - 1))], style=style))
        story.append(PageBreak())
        story.append(Table([header, *plan_rows(first + 1, second)], colWidths=widths, rowHeights=[30, *([19] * second)], style=style))
    document.build(story)
    return stream.getvalue()


class PdfCatalogTests(unittest.TestCase):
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

    def test_preview_import_and_latest_pagination(self):
        pdf = make_pdf()
        preview = self.client.post('/api/catalog/pdf/preview', content=pdf, headers=self.auth)
        self.assertEqual(200, preview.status_code, preview.text)
        data = preview.json()
        self.assertEqual([2, 3], data['matchedPages'])
        self.assertEqual(55, data['rowCount'])
        self.assertEqual(pdf_catalog.HEADERS, data['headers'])
        self.assertEqual(11, len(data['rows'][0]['values']))
        self.assertEqual('00A-001', data['rows'][0]['values'][2])
        self.assertEqual('', data['rows'][0]['values'][7])
        self.assertEqual('', data['rows'][0]['values'][9])
        self.assertIn('计划', data['rows'][0]['values'][1])
        self.assertEqual('6', data['rows'][5]['values'][0])
        self.assertEqual('00A-006', data['rows'][5]['values'][2])
        self.assertEqual('29', data['rows'][28]['values'][0])
        self.assertEqual(3, data['rows'][28]['page'])
        self.assertEqual('55', data['rows'][-1]['values'][0])
        self.assertEqual('00A-055', data['rows'][-1]['values'][2])
        self.assertFalse(self.path.exists())

        saved = self.client.post('/api/catalog/pdf/import?filename=虚构清单.pdf', content=pdf, headers=self.auth)
        self.assertEqual(200, saved.status_code, saved.text)
        self.assertEqual(55, saved.json()['rowCount'])
        self.client.close()
        self.client = TestClient(app)  # Simulates re-entering after a page refresh.
        first = self.client.get('/api/catalog/pdf/latest?page=1&pageSize=50').json()
        last = self.client.get('/api/catalog/pdf/latest?page=2&pageSize=50').json()
        self.assertEqual(55, first['total'])
        self.assertEqual(50, len(first['rows']))
        self.assertEqual(5, len(last['rows']))
        self.assertEqual('55', last['rows'][-1]['values'][0])
        self.assertEqual('00A-055', last['rows'][-1]['values'][2])
        self.assertEqual('虚构清单.pdf', first['batch']['filename'])

        # A failed import must leave the last committed batch visible.
        failed = self.client.post('/api/catalog/pdf/import?filename=错误.pdf', content=make_pdf(target=False), headers=self.auth)
        self.assertEqual(400, failed.status_code)
        self.assertIn('未识别到质量计划清单，请检查上传文件', failed.json()['detail'])
        self.assertEqual(55, self.client.get('/api/catalog/pdf/latest').json()['total'])

        # A database error halfway through row insertion rolls the new batch back.
        with sqlite3.connect(self.path) as conn:
            conn.execute("CREATE TRIGGER reject_pdf_row BEFORE INSERT ON pdf_catalog_rows WHEN NEW.row_index=2 BEGIN SELECT RAISE(ABORT, 'test failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            pdf_catalog.save(pdf_catalog.extract(pdf), '失败批次.pdf')
        self.assertEqual(55, self.client.get('/api/catalog/pdf/latest').json()['total'])

    def test_closing_preview_without_confirming_does_not_save(self):
        preview = self.client.post('/api/catalog/pdf/preview', content=make_pdf(), headers=self.auth)
        self.assertEqual(200, preview.status_code, preview.text)
        self.assertEqual(55, len(preview.json()['rows']))
        # Closing the browser preview sends no import request.
        self.assertFalse(self.path.exists())
        self.assertIsNone(self.client.get('/api/catalog/pdf/latest').json()['batch'])

    def test_no_text_layer_and_auth(self):
        self.assertEqual(401, self.client.post('/api/catalog/pdf/preview', content=make_pdf()).status_code)
        scanned = self.client.post('/api/catalog/pdf/preview', content=make_pdf(target=False, text_layer=False), headers=self.auth)
        # The unrelated table contains text; a truly image-only PDF is checked separately.
        self.assertIn('未识别到质量计划清单，请检查上传文件', scanned.json()['detail'])
        blank = io.BytesIO()
        SimpleDocTemplate(blank).build([PageBreak()])
        response = self.client.post('/api/catalog/pdf/preview', content=blank.getvalue(), headers=self.auth)
        self.assertEqual(400, response.status_code)
        self.assertIn('没有可提取的文本层', response.json()['detail'])

    def test_auth_verify_endpoint(self):
        self.assertEqual(401, self.client.post('/api/catalog/auth/verify').status_code)
        self.assertEqual(401, self.client.post('/api/catalog/auth/verify', headers={'Authorization': 'Bearer wrong'}).status_code)
        ok = self.client.post('/api/catalog/auth/verify', headers=self.auth)
        self.assertEqual(200, ok.status_code, ok.text)
        self.assertEqual({'ok': True}, ok.json())
        # Write endpoints still require auth even after a successful verify call.
        self.assertEqual(401, self.client.post('/api/catalog/pdf/batches/1/rows', json={'values': [''] * 11}).status_code)

    def test_manual_add_row_persist_and_no_fake_page(self):
        saved = self.client.post('/api/catalog/pdf/import?filename=手工验证.pdf', content=make_pdf(first=2, second=1), headers=self.auth)
        self.assertEqual(200, saved.status_code, saved.text)
        batch_id = saved.json()['batchId']
        before = self.client.get(f'/api/catalog/pdf/batches/{batch_id}').json()
        self.assertEqual(3, before['total'])
        max_index = max(row['rowIndex'] for row in before['rows'])

        empty = self.client.post(
            f'/api/catalog/pdf/batches/{batch_id}/rows',
            headers=self.auth,
            json={'values': [''] * 11},
        )
        self.assertEqual(400, empty.status_code)
        self.assertIn('质量计划名称或文件编号', empty.json()['detail'])

        unauthorized = self.client.post(
            f'/api/catalog/pdf/batches/{batch_id}/rows',
            json={'values': ['99', '手工计划', 'MANUAL-UI-001', 'IN-99', '', 'A', '', '', '', '', '虚构单位']},
        )
        self.assertEqual(401, unauthorized.status_code)

        added = self.client.post(
            f'/api/catalog/pdf/batches/{batch_id}/rows',
            headers=self.auth,
            json={'values': ['99', '手工计划', 'MANUAL-UI-001', 'IN-99', 'Q1', 'A', '2026-12-11', '', '待审批', '', '虚构单位']},
        )
        self.assertEqual(200, added.status_code, added.text)
        body = added.json()
        self.assertTrue(body['manual'])
        self.assertIsNone(body['page'])
        self.assertIsNone(body['tableRow'])
        self.assertEqual(max_index + 1, body['rowIndex'])
        self.assertEqual(4, body['rowCount'])
        self.assertEqual(f'{batch_id}:{body["rowIndex"]}', body['rowId'])

        # Simulate restart: new client against same temp catalog path.
        self.client.close()
        self.client = TestClient(app)
        batches = self.client.get('/api/catalog/pdf/batches').json()['batches']
        self.assertEqual(1, len(batches))
        self.assertEqual(4, batches[0]['rowCount'])
        loaded = self.client.get(f'/api/catalog/pdf/batches/{batch_id}?pageSize=500').json()
        manual = next(row for row in loaded['rows'] if row['values'][2] == 'MANUAL-UI-001')
        self.assertTrue(manual['manual'])
        self.assertIsNone(manual['page'])
        self.assertEqual(body['rowIndex'], manual['rowIndex'])

        edited = self.client.put(
            f'/api/catalog/pdf/batches/{batch_id}/rows/{manual["rowIndex"]}',
            headers=self.auth,
            json={'values': ['99', '手工计划-已改', 'MANUAL-UI-001', 'IN-99', 'Q1', 'B', '2026-12-11', '', '待审批', '', '虚构单位']},
        )
        self.assertEqual(200, edited.status_code, edited.text)
        self.assertEqual('手工计划-已改', edited.json()['values'][1])
        self.assertIsNone(edited.json()['page'])

    def test_variant_headers_repeated_and_headerless_continuation(self):
        stream = io.BytesIO()
        doc = SimpleDocTemplate(stream, pagesize=(950, 750), leftMargin=25, rightMargin=25, topMargin=25, bottomMargin=25)
        variant_header = [
            '项\n次', '计划 名称（核电）', '文档/编号', '内部-编号', '质保\n等级', '版次:',
            '计划发布\n日期', '提交 日期', '当前/审批状态', '批复文号', '责任\n单位',
        ]
        widths = [40, 110, 95, 90, 60, 55, 85, 85, 90, 90, 90]
        style = TableStyle([
            ('GRID', (0, 0), (-1, -1), 0.5, colors.black),
            ('FONTNAME', (0, 0), (-1, -1), 'STSong-Light'),
            ('FONTSIZE', (0, 0), (-1, -1), 7),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ])

        def make_rows(start, count):
            return [
                [str(i), f'变体计划{i}', f'VAR-{i:03}', f'IN-{i:03}', 'Q1', 'B0', '2026-12-01', '2026-12-02', '已批准', f'批复{i}', '承制甲']
                for i in range(start, start + count)
            ]

        story = [
            Table([variant_header, *make_rows(1, 3)], colWidths=widths, style=style),
            PageBreak(),
            # Page 2: repeated variant header
            Table([variant_header, *make_rows(4, 3)], colWidths=widths, style=style),
            PageBreak(),
            # Page 3: headerless continuation page — first row (7) must NOT be dropped
            Table(make_rows(7, 3), colWidths=widths, style=style),
        ]
        doc.build(story)

        res = self.client.post('/api/catalog/pdf/preview', content=stream.getvalue(), headers=self.auth)
        self.assertEqual(200, res.status_code, res.text)
        data = res.json()
        self.assertEqual([1, 2, 3], data['matchedPages'])
        self.assertEqual(9, data['rowCount'])
        self.assertEqual([], data['columnOrderWarnings'])
        self.assertEqual([], data['warnings'])
        self.assertEqual([f'VAR-{i:03}' for i in range(1, 10)], [r['values'][2] for r in data['rows']])
        self.assertEqual('7', data['rows'][6]['values'][0])
        self.assertEqual('变体计划7', data['rows'][6]['values'][1])
        self.assertEqual(3, data['rows'][6]['page'])

    def test_empty_cells_merged_cells_and_multiline_no_column_shift(self):
        stream = io.BytesIO()
        doc = SimpleDocTemplate(stream, pagesize=(950, 750), leftMargin=25, rightMargin=25, topMargin=25, bottomMargin=25)
        header = ['序号', '质量计划名称', '文件编号', '厂内编号', '质保分级', '版本号', '发布日期', '实际提交日期', '审批状态', '批准函号', '负责单位']
        widths = [40, 110, 95, 90, 60, 55, 85, 85, 90, 90, 90]
        rows = [
            header,
            ['1', '多行\n质量计划一', 'MERGE-001', '', 'Q1', 'A', '2026-12-01', '', '编制中', '', '合并单位甲'],
            ['2', '质量计划二', 'MERGE-002', 'IN-002', '', 'B', '', '2026-12-05', '待审批', '函-002', ''],
            ['3', '全空中间列', 'MERGE-003', '', '', '', '', '', '', '', '独立单位乙'],
        ]
        style = TableStyle([
            ('GRID', (0, 0), (-1, -1), 0.5, colors.black),
            ('FONTNAME', (0, 0), (-1, -1), 'STSong-Light'),
            ('FONTSIZE', (0, 0), (-1, -1), 7),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('SPAN', (4, 1), (4, 2)),    # vertically merged 质保分级 across rows 1-2
            ('SPAN', (10, 1), (10, 2)),  # vertically merged 负责单位 across rows 1-2
        ])
        doc.build([Table(rows, colWidths=widths, style=style)])

        res = self.client.post('/api/catalog/pdf/preview', content=stream.getvalue(), headers=self.auth)
        self.assertEqual(200, res.status_code, res.text)
        data = res.json()
        self.assertEqual(3, data['rowCount'])
        self.assertEqual([], data['warnings'])

        r1, r2, r3 = [r['values'] for r in data['rows']]
        self.assertEqual('多行\n质量计划一', r1[1])
        self.assertEqual('MERGE-001', r1[2])
        self.assertEqual('', r1[3])
        self.assertEqual('Q1', r1[4])
        self.assertEqual('', r1[7])
        self.assertEqual('', r1[9])
        self.assertEqual('合并单位甲', r1[10])

        # Row 2 inherits vertically merged Q1 and 合并单位甲 without shifting other columns
        self.assertEqual('MERGE-002', r2[2])
        self.assertEqual('IN-002', r2[3])
        self.assertEqual('Q1', r2[4])
        self.assertEqual('B', r2[5])
        self.assertEqual('', r2[6])
        self.assertEqual('2026-12-05', r2[7])
        self.assertEqual('函-002', r2[9])
        self.assertEqual('合并单位甲', r2[10])

        # Row 3 keeps all empty middle columns in place; col 10 stays 独立单位乙
        self.assertEqual('MERGE-003', r3[2])
        self.assertEqual(['', '', '', '', '', '', ''], r3[3:10])
        self.assertEqual('独立单位乙', r3[10])

    def test_non_11_col_pages_skipped_silently_without_stitching(self):
        stream = io.BytesIO()
        doc = SimpleDocTemplate(stream, pagesize=(950, 750), leftMargin=25, rightMargin=25, topMargin=25, bottomMargin=25)
        header11 = ['序号', '计划名称', '文件编号', '厂内编号', '质保分级', '版本号', '发布日期', '实际提交日期', '审批状态', '批准函号', '负责单位']
        widths11 = [40, 110, 95, 90, 60, 55, 85, 85, 90, 90, 90]
        style = TableStyle([
            ('GRID', (0, 0), (-1, -1), 0.5, colors.black),
            ('FONTNAME', (0, 0), (-1, -1), 'STSong-Light'),
            ('FONTSIZE', (0, 0), (-1, -1), 7),
        ])
        page1_rows = [header11, ['1', '正常一', 'ABN-001', 'I1', 'Q1', 'A', '2026-12-01', '', '待审批', '', '单位A']]
        # Page 2: non-target 9-column approval/other table — skipped silently without stitching
        other_rows = [
            ['序号', '计划名称', '文件编号', '质保分级', '版本号', '发布日期', '审批状态', '批准函号', '负责单位'],
            ['2', '非目标表不应拼凑', 'ABN-BAD', 'Q1', 'A', '2026-12-02', '待审批', '', '单位B'],
        ]
        page3_rows = [header11, ['3', '正常三', 'ABN-003', 'I3', 'Q1', 'A', '2026-12-03', '', '已批准', '函3', '单位C']]

        doc.build([
            Table(page1_rows, colWidths=widths11, style=style),
            PageBreak(),
            Table(other_rows, colWidths=[40, 120, 100, 70, 60, 90, 90, 90, 90], style=style),
            PageBreak(),
            Table(page3_rows, colWidths=widths11, style=style),
        ])

        res = self.client.post('/api/catalog/pdf/preview', content=stream.getvalue(), headers=self.auth)
        self.assertEqual(200, res.status_code, res.text)
        data = res.json()
        self.assertEqual([1, 3], data['matchedPages'])
        self.assertEqual(3, data['totalPages'])
        self.assertEqual(2, data['rowCount'])
        self.assertEqual(['ABN-001', 'ABN-003'], [r['values'][2] for r in data['rows']])
        self.assertNotIn('abnormalPages', data)
        self.assertEqual([], data['warnings'])

    def test_swapped_column_order_triggers_warning(self):
        stream = io.BytesIO()
        doc = SimpleDocTemplate(stream, pagesize=(950, 750), leftMargin=25, rightMargin=25, topMargin=25, bottomMargin=25)
        # Swapped col 1 (文件编号) and col 2 (质量计划名称)
        swapped_header = ['序号', '文件编号', '质量计划名称', '厂内编号', '质保分级', '版本号', '发布日期', '实际提交日期', '审批状态', '批准函号', '负责单位']
        widths = [40, 110, 95, 90, 60, 55, 85, 85, 90, 90, 90]
        style = TableStyle([
            ('GRID', (0, 0), (-1, -1), 0.5, colors.black),
            ('FONTNAME', (0, 0), (-1, -1), 'STSong-Light'),
            ('FONTSIZE', (0, 0), (-1, -1), 7),
        ])
        doc.build([Table([
            swapped_header,
            ['1', 'SWAP-001', '互换列计划', 'IN-1', 'Q1', 'A', '2026-12-01', '', '待审批', '', '单位甲'],
        ], colWidths=widths, style=style)])

        res = self.client.post('/api/catalog/pdf/preview', content=stream.getvalue(), headers=self.auth)
        self.assertEqual(200, res.status_code, res.text)
        data = res.json()
        self.assertEqual(1, data['rowCount'])
        self.assertEqual(1, len(data['columnOrderWarnings']))
        self.assertEqual([1], data['columnOrderWarnings'][0]['pages'])
        self.assertIn('列顺序', data['columnOrderWarnings'][0]['message'])

    def test_two_row_merged_header_not_imported_as_data(self):
        stream = io.BytesIO()
        doc = SimpleDocTemplate(stream, pagesize=(950, 750), leftMargin=25, rightMargin=25, topMargin=25, bottomMargin=25)
        rows = [
            ['序号', '质量计划名称', '文件编号', '厂内编号', '质保分级', '版本号', '日期信息', '', '审批状态', '批准函号', '负责单位'],
            ['', '', '', '', '', '', '发布日期', '实际提交日期', '', '', ''],
            ['1', '双行表头计划', 'TWO-001', 'IN-1', 'Q1', 'A', '2026-12-01', '2026-12-02', '待审批', '', '单位甲'],
        ]
        widths = [40, 110, 95, 90, 60, 55, 85, 85, 90, 90, 90]
        style = TableStyle([
            ('GRID', (0, 0), (-1, -1), 0.5, colors.black),
            ('FONTNAME', (0, 0), (-1, -1), 'STSong-Light'),
            ('FONTSIZE', (0, 0), (-1, -1), 7),
            ('SPAN', (0, 0), (0, 1)),
            ('SPAN', (1, 0), (1, 1)),
            ('SPAN', (2, 0), (2, 1)),
            ('SPAN', (3, 0), (3, 1)),
            ('SPAN', (4, 0), (4, 1)),
            ('SPAN', (5, 0), (5, 1)),
            ('SPAN', (6, 0), (7, 0)),
            ('SPAN', (8, 0), (8, 1)),
            ('SPAN', (9, 0), (9, 1)),
            ('SPAN', (10, 0), (10, 1)),
        ])
        doc.build([Table(rows, colWidths=widths, style=style)])

        res = self.client.post('/api/catalog/pdf/preview', content=stream.getvalue(), headers=self.auth)
        self.assertEqual(200, res.status_code, res.text)
        data = res.json()
        self.assertEqual(1, data['rowCount'])
        self.assertEqual('TWO-001', data['rows'][0]['values'][2])
        self.assertEqual('2026-12-01', data['rows'][0]['values'][6])
        self.assertEqual('2026-12-02', data['rows'][0]['values'][7])
        self.assertEqual('单位甲', data['rows'][0]['values'][10])

    def test_multiline_file_code_extraction_save_and_legacy_read(self):
        stream = io.BytesIO()
        doc = SimpleDocTemplate(stream, pagesize=(950, 750), leftMargin=25, rightMargin=25, topMargin=25, bottomMargin=25)
        header = ['序号', '质量计划名称', '文件编号', '厂内编号', '质保分级', '版本号', '发布日期', '实际提交日期', '审批状态', '批准函号', '负责单位']
        # Deliberately narrow code column with wrapped multi-line codes + spaces/tabs/fullwidth spaces
        rows = [
            header,
            ['1', '主泵质量计划\n第一行', 'HYT-MS80-VQ\nH-YHPE5001', 'IN-001', 'Q1', 'A', '2026-12-01', '', '待审批', '', '单位甲'],
            ['2', '稳压器质量计划\n第二行', 'HYT-MS80-VQ \t\u3000\nH-YHPE00037', 'IN-002', 'Q1', 'B', '2026-12-02', '', '已批准', '函02', '单位乙'],
        ]
        widths = [40, 110, 95, 90, 60, 55, 85, 85, 90, 90, 90]
        style = TableStyle([
            ('GRID', (0, 0), (-1, -1), 0.5, colors.black),
            ('FONTNAME', (0, 0), (-1, -1), 'STSong-Light'),
            ('FONTSIZE', (0, 0), (-1, -1), 7),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ])
        doc.build([Table(rows, colWidths=widths, style=style)])

        # 1. Preview returns joined continuous file codes, preserves multiline name, keeps two distinct rows
        preview_res = self.client.post('/api/catalog/pdf/preview', content=stream.getvalue(), headers=self.auth)
        self.assertEqual(200, preview_res.status_code, preview_res.text)
        preview = preview_res.json()
        self.assertEqual(2, preview['rowCount'])
        self.assertEqual('HYT-MS80-VQH-YHPE5001', preview['rows'][0]['values'][2])
        self.assertEqual('HYT-MS80-VQH-YHPE00037', preview['rows'][1]['values'][2])
        self.assertEqual('主泵质量计划\n第一行', preview['rows'][0]['values'][1])
        self.assertEqual('稳压器质量计划\n第二行', preview['rows'][1]['values'][1])

        # 2. Commit & DB persistence store continuous file codes
        saved = self.client.post(
            '/api/catalog/pdf/commit',
            headers=self.auth,
            json={
                'filename': '换行编号清单.pdf',
                'headers': preview['headers'],
                'rows': preview['rows'],
                'matchedPages': preview['matchedPages'],
                'totalPages': preview['totalPages'],
            },
        )
        self.assertEqual(200, saved.status_code, saved.text)
        batch_id = saved.json()['batchId']
        loaded = self.client.get(f'/api/catalog/pdf/batches/{batch_id}').json()
        self.assertEqual('HYT-MS80-VQH-YHPE5001', loaded['rows'][0]['values'][2])
        self.assertEqual('HYT-MS80-VQH-YHPE00037', loaded['rows'][1]['values'][2])

        # 3. Historical DB row with raw newline/spaces is normalized on read without mutating SQLite
        import json as _json
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                'INSERT INTO pdf_catalog_batches (id, filename, imported_at, matched_pages, total_pages, row_count) VALUES (99, ?, ?, ?, ?, ?)',
                ('历史清单.pdf', '2026-11-01T00:00:00+08:00', '[1]', 1, 2),
            )
            legacy1 = ['1', '历史\n计划1', 'HYT-MS80-VQ\nH-YHPE5001', '', 'Q1', 'A', '', '', '', '', '旧单位']
            legacy2 = ['2', '历史\n计划2', 'HYT-MS80-VQ\u3000\n H-YHPE00037', '', 'Q1', 'A', '', '', '', '', '旧单位']
            conn.execute('INSERT INTO pdf_catalog_rows VALUES (99, 1, 1, 2, ?)', (_json.dumps(legacy1, ensure_ascii=False),))
            conn.execute('INSERT INTO pdf_catalog_rows VALUES (99, 2, 1, 3, ?)', (_json.dumps(legacy2, ensure_ascii=False),))

        legacy_loaded = self.client.get('/api/catalog/pdf/batches/99').json()
        self.assertEqual('HYT-MS80-VQH-YHPE5001', legacy_loaded['rows'][0]['values'][2])
        self.assertEqual('HYT-MS80-VQH-YHPE00037', legacy_loaded['rows'][1]['values'][2])
        self.assertEqual('历史\n计划1', legacy_loaded['rows'][0]['values'][1])
        # Verify raw historical DB row was NOT mutated
        with sqlite3.connect(self.path) as conn:
            raw_json = conn.execute('SELECT values_json FROM pdf_catalog_rows WHERE batch_id=99 AND row_index=1').fetchone()[0]
        self.assertIn('\\n', raw_json)


if __name__ == '__main__':
    unittest.main()
