"""Extract and retain PDF plan lists without changing the comparison baseline."""
from __future__ import annotations

import io
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from .catalog import MAX_ROWS, catalog_path

HEADERS = [
    '序号', '质量计划名称', '文件编号', '厂内编号', '质保分级', '版本号',
    '发布日期', '实际提交日期', '审批/实施状态', '批准函号', '负责单位',
]
TARGET_COL_COUNT = len(HEADERS)
FILE_CODE_COL = 2
TABLE_SETTINGS = (
    {'vertical_strategy': 'lines', 'horizontal_strategy': 'lines'},
    {'vertical_strategy': 'lines', 'horizontal_strategy': 'text'},
    {'vertical_strategy': 'text', 'horizontal_strategy': 'text'},
)

_HEADER_PUNCT_RE = re.compile(r'[\s/\\()（）:：、\-_—–.。,，·;；"\'“”【】\[\]<>《》]+')
_FILE_CODE_WS_RE = re.compile(r'[\s\u00a0\u3000\u200b\u200c\u200d\ufeff]+')
_PURE_NUMBER_RE = re.compile(r'^\d+(?:\.\d+)?$')
_DATE_VALUE_RE = re.compile(r'(?:19|20)\d{2}[-/.年]\d{1,2}(?:[-/.月]\d{1,2})?')
_DOC_CODE_RE = re.compile(r'^(?=.*\d)[A-Za-z0-9][A-Za-z0-9\-_/.]{2,}$')

# Synonyms per standard column (already normalized without whitespace/punctuation).
COLUMN_HEADER_KEYWORDS: tuple[tuple[str, ...], ...] = (
    ('序号', '项次', '项号', '序', 'NO', 'NUM', 'SN'),
    ('质量计划名称', '计划名称', '文件名称', '文档名称', '项目名称', '计划标题', '文件标题', '质量计划', '名称'),
    ('文件编号', '计划编号', '文档编号', '质量计划编号', '文件编码', '计划编码', '文件号', '图号', '编码'),
    ('厂内编号', '内部编号', '厂内图号', '厂内编码', '内部编码', '内部图号', '自编号', '企业编号', '供方编号', '制造厂编号', '公司编号'),
    ('质保分级', '质保等级', '质量分级', '质量等级', '核安全级别', '安全分级', 'QA分级', 'QA等级', '质保级别', '分级', '等级'),
    ('版本号', '版本', '版次', '修订号', 'REV', 'VERSION'),
    ('发布日期', '发布时间', '计划提交日期', '计划日期', '计划发布日期', '编制日期', '生效日期', '计划完成日期', '计划时间'),
    ('实际提交日期', '提交日期', '实际日期', '报审日期', '提交时间', '实际完成日期', '上传日期', '报送日期', '实交日期'),
    ('审批实施状态', '审批状态', '实施状态', '审查状态', '当前状态', '执行状态', '文件状态', '计划状态', '审批情况', '状态'),
    ('批准函号', '批复函号', '审批函号', '批复文号', '批准文号', '发文号', '回函号', '审查意见单', '意见单号', '审批单号', '函号', '文号'),
    ('负责单位', '责任单位', '编制单位', '制造单位', '承制单位', '供货单位', '责任部门', '负责部门', '承办单位', '供方', '单位', '部门'),
)
_GENERIC_HEADER_TERMS = (
    '序', '项', '名称', '标题', '编号', '编码', '图号', '分级', '等级', '级别',
    '版本', '版次', '日期', '时间', '状态', '情况', '函号', '文号', '单位', '部门', '供方',
)
_CRITICAL_ORDER_COLS = {1, 2}


def normalized(value: str | None) -> str:
    return ''.join((value or '').split())


def normalize_file_code(value: str | None) -> str:
    """Strip internal line breaks, spaces, tabs, and fullwidth spaces from a single file-code cell."""
    if value is None:
        return ''
    return _FILE_CODE_WS_RE.sub('', str(value))


def _normalize_loaded_values(values: list) -> list:
    if isinstance(values, list) and len(values) > FILE_CODE_COL:
        out = list(values)
        out[FILE_CODE_COL] = normalize_file_code(out[FILE_CODE_COL])
        return out
    return values


def _normalize_header_token(value: str | None) -> str:
    return _HEADER_PUNCT_RE.sub('', value or '').upper()


def _clean_cell_text(value: str | None) -> str:
    if not value:
        return ''
    lines = [line.strip() for line in str(value).splitlines()]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return '\n'.join(lines)


def _match_column_indices(token: str) -> list[int]:
    if not token or len(token) > 24 or _PURE_NUMBER_RE.match(token) or _DATE_VALUE_RE.search(token):
        return []
    exact = [
        idx for idx, keywords in enumerate(COLUMN_HEADER_KEYWORDS)
        if token in keywords
    ]
    if exact:
        return exact
    best_len = 0
    matched: list[int] = []
    for idx, keywords in enumerate(COLUMN_HEADER_KEYWORDS):
        hit_len = max((len(kw) for kw in keywords if len(kw) >= 2 and kw in token), default=0)
        if hit_len > best_len:
            best_len = hit_len
            matched = [idx]
        elif hit_len > 0 and hit_len == best_len:
            matched.append(idx)
    return matched


def is_header(row: list, known_headers: set[tuple[str, ...]] | None = None, row_index: int = 0) -> bool:
    if len(row) != TARGET_COL_COUNT:
        return False
    tokens = tuple(_normalize_header_token(cell) for cell in row)
    if not any(tokens):
        return False

    if known_headers:
        if tokens in known_headers:
            return True
        for prev in known_headers:
            same = sum(1 for a, b in zip(tokens, prev) if a and a == b)
            non_empty = sum(1 for b in prev if b)
            if non_empty >= 6 and same >= max(non_empty - 2, 7):
                return True

    # Strong data-row signals: never mistake a business row (e.g. headerless continuation) for a header.
    if tokens[0] and _PURE_NUMBER_RE.match(tokens[0]):
        return False
    if any(_DATE_VALUE_RE.search(str(cell or '')) for cell in row):
        return False
    code_raw = normalized(row[2])
    if code_raw and _DOC_CODE_RE.match(code_raw) and not _match_column_indices(tokens[2]):
        return False

    matched_cols = sum(1 for token in tokens if _match_column_indices(token))
    if matched_cols >= 4:
        return True

    if row_index <= 1:
        non_empty = [token for token in tokens if token]
        if len(non_empty) >= 7 and all(len(t) <= 16 and not any(ch.isdigit() for ch in t) for t in non_empty):
            generic_hits = sum(1 for t in non_empty if any(term in t for term in _GENERIC_HEADER_TERMS))
            if generic_hits >= 5:
                return True
    return False


def _detect_column_order_mismatches(header_row: list[str]) -> list[dict]:
    mismatches = []
    for idx, raw_cell in enumerate(header_row):
        token = _normalize_header_token(raw_cell)
        if not token:
            continue
        candidates = _match_column_indices(token)
        if candidates and idx not in candidates:
            suggested = candidates[0]
            mismatches.append({
                'columnIndex': idx + 1,
                'expectedHeader': HEADERS[idx],
                'actualHeader': _clean_cell_text(raw_cell).replace('\n', ''),
                'suggestedColumnIndex': suggested + 1,
                'suggestedHeader': HEADERS[suggested],
            })
    if len(mismatches) >= 2 or any((m['columnIndex'] - 1) in _CRITICAL_ORDER_COLS for m in mismatches):
        return mismatches
    return []


def _is_full_width_banner(raw_row: list, row_cells: list | None, table_bbox: tuple | None) -> bool:
    non_none = [i for i, cell in enumerate(raw_row) if cell is not None]
    if len(non_none) != 1:
        return False
    only_idx = non_none[0]
    text = _clean_cell_text(raw_row[only_idx])
    if not text:
        return True
    if row_cells and table_bbox and only_idx < len(row_cells) and row_cells[only_idx] is not None:
        table_width = max(1.0, float(table_bbox[2]) - float(table_bbox[0]))
        cell_width = float(row_cells[only_idx][2]) - float(row_cells[only_idx][0])
        if cell_width >= table_width * 0.65:
            return True
    return False


def _resolve_table_rows(table, page_number: int, known_headers: set[tuple[str, ...]]) -> tuple[list[dict], list[dict]]:
    extracted = table.extract() or []
    table_rows = getattr(table, 'rows', None) or []
    table_bbox = getattr(table, 'bbox', None)
    active_vspans: list[tuple[float, str, bool] | None] = [None] * TARGET_COL_COUNT
    rows_out: list[dict] = []
    order_mismatches: list[dict] = []

    for r_idx, raw_row in enumerate(extracted):
        if len(raw_row) != TARGET_COL_COUNT:
            continue
        row_cells = table_rows[r_idx].cells if r_idx < len(table_rows) else None
        if _is_full_width_banner(raw_row, row_cells, table_bbox):
            continue

        row_top: float | None = None
        if row_cells:
            valid_bboxes = [b for b in row_cells if b is not None]
            if valid_bboxes:
                row_top = min(float(b[1]) for b in valid_bboxes)

        # Resolve with header-aware vertical spans first (to classify multi-row merged headers).
        resolved_for_header: list[str] = []
        resolved_for_data: list[str] = []
        for c_idx, raw_cell in enumerate(raw_row):
            if raw_cell is not None:
                text = _clean_cell_text(raw_cell)
                resolved_for_header.append(text)
                resolved_for_data.append(text)
            else:
                span = active_vspans[c_idx]
                if span is not None and row_top is not None and span[0] > row_top + 1.0:
                    span_text, from_header = span[1], span[2]
                    resolved_for_header.append(span_text)
                    resolved_for_data.append('' if from_header else span_text)
                else:
                    # Horizontal merge or empty spanned slot: keep column position intact.
                    resolved_for_header.append('')
                    resolved_for_data.append('')

        row_is_header = is_header(resolved_for_header, known_headers=known_headers, row_index=r_idx)

        # Update vertical span tracking using this row's actual cell bboxes.
        for c_idx, raw_cell in enumerate(raw_row):
            if raw_cell is not None and row_cells and c_idx < len(row_cells) and row_cells[c_idx] is not None:
                active_vspans[c_idx] = (float(row_cells[c_idx][3]), _clean_cell_text(raw_cell), row_is_header)
            elif active_vspans[c_idx] is not None and row_top is not None and active_vspans[c_idx][0] <= row_top + 1.0:
                active_vspans[c_idx] = None

        if row_is_header:
            known_headers.add(tuple(_normalize_header_token(c) for c in resolved_for_header))
            mismatches = _detect_column_order_mismatches(resolved_for_header)
            if mismatches:
                order_mismatches.append({
                    'page': page_number,
                    'detectedHeaders': [_clean_cell_text(c).replace('\n', '') for c in resolved_for_header],
                    'mismatches': mismatches,
                })
            continue

        if not any(resolved_for_data):
            continue

        resolved_for_data[FILE_CODE_COL] = normalize_file_code(resolved_for_data[FILE_CODE_COL])
        rows_out.append({
            'page': page_number,
            'tableRow': r_idx + 1,
            'values': resolved_for_data,
        })

    return rows_out, order_mismatches


def _find_target_tables(page) -> list:
    """Find all 11-column target tables on a page."""
    for s_idx, settings in enumerate(TABLE_SETTINGS):
        tables = page.find_tables(table_settings=settings) or []
        matched = []
        for table in tables:
            extracted = table.extract() or []
            if not extracted:
                continue
            col_counts = {len(r) for r in extracted}
            if col_counts == {TARGET_COL_COUNT}:
                # For pure text fallback, require at least 2 rows or a recognizable header to avoid paragraph noise.
                if s_idx == len(TABLE_SETTINGS) - 1 and len(extracted) < 2 and not is_header(extracted[0]):
                    continue
                matched.append(table)
        if matched:
            matched.sort(key=lambda t: (float(t.bbox[1]) if getattr(t, 'bbox', None) else 0.0))
            return matched
    return []


def _consolidate_order_warnings(raw_warnings: list[dict]) -> list[dict]:
    grouped: dict[tuple, dict] = {}
    for item in raw_warnings:
        sig = tuple((m['columnIndex'], m['actualHeader'], m['suggestedColumnIndex']) for m in item['mismatches'])
        if sig not in grouped:
            grouped[sig] = {
                'pages': [item['page']],
                'detectedHeaders': item['detectedHeaders'],
                'mismatches': item['mismatches'],
            }
        elif item['page'] not in grouped[sig]['pages']:
            grouped[sig]['pages'].append(item['page'])
    result = []
    for entry in grouped.values():
        pages_str = '、'.join(str(p) for p in entry['pages'])
        details = '，'.join(
            f'第 {m["columnIndex"]} 列为“{m["actualHeader"]}”（标准列为“{m["expectedHeader"]}”）'
            for m in entry['mismatches'][:4]
        )
        if len(entry['mismatches']) > 4:
            details += f' 等共 {len(entry["mismatches"])} 列'
        result.append({
            'pages': entry['pages'],
            'detectedHeaders': entry['detectedHeaders'],
            'mismatches': entry['mismatches'],
            'message': f'第 {pages_str} 页表头列顺序疑似变化（{details}），请人工核对字段对应关系',
        })
    return result


def extract(payload: bytes) -> dict:
    if not payload.startswith(b'%PDF-'):
        raise ValueError('请上传有效的 PDF 文件')
    import pdfplumber

    rows: list[dict] = []
    pages: list[int] = []
    raw_order_warnings: list[dict] = []
    known_headers: set[tuple[str, ...]] = set()
    has_text = False
    try:
        with pdfplumber.open(io.BytesIO(payload)) as pdf:
            for page_number, page in enumerate(pdf.pages, 1):
                page_text = page.extract_text() or ''
                has_text |= bool(page_text.strip())
                matched_tables = _find_target_tables(page)
                if matched_tables:
                    page_rows = []
                    for table in matched_tables:
                        t_rows, t_order_warnings = _resolve_table_rows(table, page_number, known_headers)
                        page_rows.extend(t_rows)
                        raw_order_warnings.extend(t_order_warnings)
                    if len(rows) + len(page_rows) > MAX_ROWS:
                        raise ValueError('清单最多支持 10000 条记录')
                    rows.extend(page_rows)
                    pages.append(page_number)
            total_pages = len(pdf.pages)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError('PDF 读取失败，请检查文件是否损坏或加密') from exc

    if not pages:
        if not has_text:
            raise ValueError('PDF 没有可提取的文本层，扫描件需要 OCR；本轮暂不支持')
        raise ValueError('未识别到质量计划清单，请检查上传文件')
    if not rows:
        raise ValueError('识别到 11 列表格，但没有可导入的数据行')

    column_order_warnings = _consolidate_order_warnings(raw_order_warnings)
    warnings = [item['message'] for item in column_order_warnings]
    return {
        'headers': HEADERS,
        'rows': rows,
        'matchedPages': pages,
        'matchedPageCount': len(pages),
        'totalPages': total_pages,
        'rowCount': len(rows),
        'columnOrderWarnings': column_order_warnings,
        'warnings': warnings,
    }


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute('''CREATE TABLE IF NOT EXISTS pdf_catalog_batches (
        id INTEGER PRIMARY KEY, filename TEXT NOT NULL, imported_at TEXT NOT NULL,
        matched_pages TEXT NOT NULL, total_pages INTEGER NOT NULL, row_count INTEGER NOT NULL)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS pdf_catalog_rows (
        batch_id INTEGER NOT NULL, row_index INTEGER NOT NULL, page_number INTEGER NOT NULL,
        table_row INTEGER NOT NULL, values_json TEXT NOT NULL,
        PRIMARY KEY (batch_id, row_index),
        FOREIGN KEY (batch_id) REFERENCES pdf_catalog_batches(id))''')


def _normalize_row_values(values) -> list[str]:
    if not isinstance(values, list) or len(values) != len(HEADERS):
        raise ValueError('每行必须包含完整的 11 列')
    normalized_values = ['' if cell is None else str(cell) for cell in values]
    normalized_values[FILE_CODE_COL] = normalize_file_code(normalized_values[FILE_CODE_COL])
    return normalized_values


def _validate_editable_values(values: list[str]) -> list[str]:
    normalized_values = _normalize_row_values(values)
    name = normalized_values[1].strip()
    code = normalized_values[2].strip()
    if not name and not code:
        raise ValueError('请至少填写质量计划名称或文件编号')
    return normalized_values


def _page_fields(page_number, table_row) -> dict:
    """Manual rows store page_number=0; never expose a fabricated PDF page."""
    try:
        page = int(page_number or 0)
    except (TypeError, ValueError):
        page = 0
    try:
        table = int(table_row or 0)
    except (TypeError, ValueError):
        table = 0
    manual = page <= 0
    return {
        'page': None if manual else page,
        'tableRow': None if manual else table,
        'manual': manual,
    }


def save(extracted: dict, filename: str) -> dict:
    """Persist an extract() result as a new batch (re-parse path; prefer save_from_preview for edits)."""
    return save_from_preview({
        'filename': filename,
        'headers': extracted.get('headers') or HEADERS,
        'rows': extracted['rows'],
        'matchedPages': extracted['matchedPages'],
        'totalPages': extracted['totalPages'],
    })


def save_from_preview(payload: dict) -> dict:
    """Save user-confirmed (possibly edited) preview rows as a new independent batch."""
    filename = Path(str(payload.get('filename') or '清单.pdf')).name[:255]
    rows_in = payload.get('rows') or []
    if not rows_in:
        raise ValueError('PDF 清单数据不完整')
    matched_pages = payload.get('matchedPages') or []
    try:
        total_pages = int(payload.get('totalPages') or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError('PDF 页数无效') from exc
    prepared = []
    for i, row in enumerate(rows_in, 1):
        if not isinstance(row, dict):
            raise ValueError(f'第 {i} 行格式无效')
        values = _normalize_row_values(row.get('values'))
        try:
            page = int(row.get('page') or 0)
            table_row = int(row.get('tableRow') or i)
        except (TypeError, ValueError) as exc:
            raise ValueError(f'第 {i} 行页码无效') from exc
        prepared.append((i, page, table_row, values))
    if len(prepared) > MAX_ROWS:
        raise ValueError('清单最多支持 10000 条记录')

    path = catalog_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    imported_at = datetime.now().astimezone().isoformat(timespec='seconds')
    with closing(sqlite3.connect(path)) as conn, conn:
        ensure_schema(conn)
        cursor = conn.execute(
            'INSERT INTO pdf_catalog_batches (filename, imported_at, matched_pages, total_pages, row_count) VALUES (?, ?, ?, ?, ?)',
            (filename, imported_at, json.dumps(matched_pages), total_pages, len(prepared)),
        )
        batch_id = cursor.lastrowid
        conn.executemany(
            'INSERT INTO pdf_catalog_rows (batch_id, row_index, page_number, table_row, values_json) VALUES (?, ?, ?, ?, ?)',
            [(batch_id, idx, page, table_row, json.dumps(values, ensure_ascii=False)) for idx, page, table_row, values in prepared],
        )
    return {
        'batchId': batch_id,
        'importedAt': imported_at,
        'rowCount': len(prepared),
        'matchedPages': matched_pages,
        'filename': filename,
    }


def list_batches() -> dict:
    path = catalog_path()
    empty = {'batches': [], 'total': 0}
    if not path.exists():
        return empty
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='pdf_catalog_batches'").fetchone():
            return empty
        rows = conn.execute(
            'SELECT id, filename, imported_at, matched_pages, total_pages, row_count FROM pdf_catalog_batches ORDER BY id DESC'
        ).fetchall()
        batches = [
            {
                'id': int(row['id']),
                'batchId': int(row['id']),
                'filename': row['filename'],
                'importedAt': row['imported_at'],
                'matchedPages': json.loads(row['matched_pages']),
                'totalPages': int(row['total_pages']),
                'rowCount': int(row['row_count']),
            }
            for row in rows
        ]
        return {'batches': batches, 'total': len(batches)}


def latest(page: int = 1, page_size: int = 50) -> dict:
    batches = list_batches()['batches']
    if not batches:
        return {'headers': HEADERS, 'batch': None, 'rows': [], 'total': 0, 'page': page, 'pageSize': page_size}
    return get_batch(batches[0]['id'], page=page, page_size=page_size)


def get_batch(batch_id: int, page: int = 1, page_size: int = 50) -> dict:
    empty = {'headers': HEADERS, 'batch': None, 'rows': [], 'total': 0, 'page': page, 'pageSize': page_size}
    path = catalog_path()
    if not path.exists():
        return empty
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        batch = conn.execute('SELECT * FROM pdf_catalog_batches WHERE id=?', (int(batch_id),)).fetchone()
        if batch is None:
            return empty
        rows = conn.execute(
            'SELECT row_index, page_number, table_row, values_json FROM pdf_catalog_rows WHERE batch_id=? ORDER BY row_index LIMIT ? OFFSET ?',
            (batch['id'], page_size, (page - 1) * page_size),
        ).fetchall()
        return {
            'headers': HEADERS,
            'batch': {
                'id': batch['id'],
                'batchId': batch['id'],
                'filename': batch['filename'],
                'importedAt': batch['imported_at'],
                'matchedPages': json.loads(batch['matched_pages']),
                'totalPages': batch['total_pages'],
                'rowCount': batch['row_count'],
            },
            'rows': [
                {
                    'index': r['row_index'],
                    'rowIndex': r['row_index'],
                    'rowId': f"{batch['id']}:{r['row_index']}",
                    **_page_fields(r['page_number'], r['table_row']),
                    'values': _normalize_loaded_values(json.loads(r['values_json'])),
                }
                for r in rows
            ],
            'total': batch['row_count'],
            'page': page,
            'pageSize': page_size,
        }


def load_all_rows_for_batches(batch_ids: list[int]) -> tuple[list[dict], list[dict]]:
    """Return (batch metas in request order, all mine rows). No silent row cap."""
    if not batch_ids:
        return [], []
    path = catalog_path()
    if not path.exists():
        return [], []
    unique_ids = []
    seen = set()
    for raw in batch_ids:
        bid = int(raw)
        if bid not in seen:
            seen.add(bid)
            unique_ids.append(bid)
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        placeholders = ','.join('?' for _ in unique_ids)
        batch_rows = conn.execute(
            f'SELECT * FROM pdf_catalog_batches WHERE id IN ({placeholders})',
            unique_ids,
        ).fetchall()
        by_id = {int(row['id']): row for row in batch_rows}
        batches = []
        for bid in unique_ids:
            row = by_id.get(bid)
            if not row:
                continue
            batches.append({
                'id': int(row['id']),
                'batchId': int(row['id']),
                'filename': row['filename'],
                'importedAt': row['imported_at'],
                'matchedPages': json.loads(row['matched_pages']),
                'totalPages': int(row['total_pages']),
                'rowCount': int(row['row_count']),
            })
        if not batches:
            return [], []
        found_ids = [b['id'] for b in batches]
        ph = ','.join('?' for _ in found_ids)
        data_rows = conn.execute(
            f'''SELECT batch_id, row_index, page_number, table_row, values_json
                FROM pdf_catalog_rows WHERE batch_id IN ({ph}) ORDER BY batch_id, row_index''',
            found_ids,
        ).fetchall()
        filename_by_id = {b['id']: b['filename'] for b in batches}
        mine = []
        for r in data_rows:
            values = _normalize_loaded_values(json.loads(r['values_json']))
            bid = int(r['batch_id'])
            mine.append({
                'batchId': bid,
                'filename': filename_by_id.get(bid, ''),
                'index': int(r['row_index']),
                'rowIndex': int(r['row_index']),
                'rowId': f"{bid}:{r['row_index']}",
                **_page_fields(r['page_number'], r['table_row']),
                'values': values,
            })
        return batches, mine


def add_row(batch_id: int, values: list) -> dict:
    """Append a manual row to an existing batch. No PDF page is invented."""
    normalized_values = _validate_editable_values(values)
    path = catalog_path()
    if not path.exists():
        raise ValueError('清单不存在')
    with closing(sqlite3.connect(path)) as conn, conn:
        ensure_schema(conn)
        conn.row_factory = sqlite3.Row
        batch = conn.execute(
            'SELECT id, filename, row_count FROM pdf_catalog_batches WHERE id=?',
            (int(batch_id),),
        ).fetchone()
        if batch is None:
            raise ValueError('清单不存在')
        current_count = int(batch['row_count'] or 0)
        if current_count >= MAX_ROWS:
            raise ValueError('清单最多支持 10000 条记录')
        max_index = conn.execute(
            'SELECT COALESCE(MAX(row_index), 0) AS max_index FROM pdf_catalog_rows WHERE batch_id=?',
            (int(batch_id),),
        ).fetchone()['max_index']
        row_index = int(max_index) + 1
        # page_number/table_row = 0 marks a manual row (serialized as null, never a fake PDF page).
        conn.execute(
            'INSERT INTO pdf_catalog_rows (batch_id, row_index, page_number, table_row, values_json) VALUES (?, ?, 0, 0, ?)',
            (int(batch_id), row_index, json.dumps(normalized_values, ensure_ascii=False)),
        )
        new_count = current_count + 1
        conn.execute(
            'UPDATE pdf_catalog_batches SET row_count=? WHERE id=?',
            (new_count, int(batch_id)),
        )
        filename = batch['filename']
    return {
        'ok': True,
        'batchId': int(batch_id),
        'rowIndex': row_index,
        'rowId': f'{int(batch_id)}:{row_index}',
        'values': normalized_values,
        'page': None,
        'tableRow': None,
        'manual': True,
        'rowCount': new_count,
        'filename': filename,
    }


def update_row(batch_id: int, row_index: int, values: list) -> dict:
    normalized_values = _validate_editable_values(values)
    path = catalog_path()
    if not path.exists():
        raise ValueError('清单不存在')
    with closing(sqlite3.connect(path)) as conn, conn:
        ensure_schema(conn)
        conn.row_factory = sqlite3.Row
        batch = conn.execute('SELECT id, filename FROM pdf_catalog_batches WHERE id=?', (int(batch_id),)).fetchone()
        if batch is None:
            raise ValueError('清单不存在')
        existing = conn.execute(
            'SELECT page_number, table_row FROM pdf_catalog_rows WHERE batch_id=? AND row_index=?',
            (int(batch_id), int(row_index)),
        ).fetchone()
        if existing is None:
            raise ValueError('行不存在')
        conn.execute(
            'UPDATE pdf_catalog_rows SET values_json=? WHERE batch_id=? AND row_index=?',
            (json.dumps(normalized_values, ensure_ascii=False), int(batch_id), int(row_index)),
        )
        filename = batch['filename']
        page_meta = _page_fields(existing['page_number'], existing['table_row'])
    return {
        'ok': True,
        'batchId': int(batch_id),
        'rowIndex': int(row_index),
        'rowId': f'{int(batch_id)}:{int(row_index)}',
        'values': normalized_values,
        'filename': filename,
        **page_meta,
    }


def delete_batch(batch_id: int) -> dict:
    path = catalog_path()
    if not path.exists():
        raise ValueError('清单不存在')
    with closing(sqlite3.connect(path)) as conn:
        ensure_schema(conn)
        conn.row_factory = sqlite3.Row
        batch = conn.execute('SELECT * FROM pdf_catalog_batches WHERE id=?', (int(batch_id),)).fetchone()
        if batch is None:
            raise ValueError('清单不存在')
        meta = {
            'batchId': int(batch['id']),
            'filename': batch['filename'],
            'rowCount': int(batch['row_count']),
            'importedAt': batch['imported_at'],
        }
        try:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('DELETE FROM pdf_catalog_rows WHERE batch_id=?', (int(batch_id),))
            conn.execute('DELETE FROM pdf_catalog_batches WHERE id=?', (int(batch_id),))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {'ok': True, **meta}
