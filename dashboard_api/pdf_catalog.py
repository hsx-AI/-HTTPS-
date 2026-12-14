"""Extract and retain PDF plan lists without changing the comparison baseline."""
from __future__ import annotations

import io
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from .catalog import MAX_ROWS, catalog_path

HEADERS = [
    '序号', '质量计划名称', '文件编号', '厂内编号', '质保分级', '版本号',
    '发布日期', '实际提交日期', '审批/实施状态', '批准函号', '负责单位',
]
TABLE_SETTINGS = (
    {'vertical_strategy': 'lines', 'horizontal_strategy': 'lines'},
    {'vertical_strategy': 'text', 'horizontal_strategy': 'text'},
)


def normalized(value: str | None) -> str:
    return ''.join((value or '').split())


def is_header(row: list) -> bool:
    return len(row) == len(HEADERS) and all(normalized(cell) == header for cell, header in zip(row, HEADERS))


def extract(payload: bytes) -> dict:
    if not payload.startswith(b'%PDF-'):
        raise ValueError('请上传有效的 PDF 文件')
    import pdfplumber

    rows, pages = [], []
    has_text = False
    try:
        with pdfplumber.open(io.BytesIO(payload)) as pdf:
            for page_number, page in enumerate(pdf.pages, 1):
                page_text = page.extract_text() or ''
                has_text |= bool(page_text.strip())
                matched = False
                for settings in TABLE_SETTINGS:
                    for table in page.find_tables(table_settings=settings):
                        extracted = table.extract()
                        header_positions = [i for i, row in enumerate(extracted) if is_header(row)]
                        if not header_positions:
                            continue
                        if matched:
                            raise ValueError(f'第 {page_number} 页发现多张指定表头的表格，请人工核对')
                        matched = True
                        start = header_positions[0] + 1
                        for row_number, row in enumerate(extracted[start:], start + 1):
                            if is_header(row):
                                continue
                            if len(row) != len(HEADERS) or any(cell is None for cell in row):
                                raise ValueError(f'第 {page_number} 页表格第 {row_number} 行无法可靠归入 11 列，请检查 PDF')
                            values = [cell.strip() for cell in row]
                            if not any(values):
                                continue
                            if len(rows) >= MAX_ROWS:
                                raise ValueError('清单最多支持 10000 条记录')
                            rows.append({'page': page_number, 'tableRow': row_number, 'values': values})
                    if matched:
                        break
                if matched:
                    pages.append(page_number)
                elif ''.join(HEADERS) in normalized(page_text):
                    raise ValueError(f'第 {page_number} 页有指定表头，但无法可靠识别 11 列表格，请检查 PDF')
            total_pages = len(pdf.pages)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError('PDF 读取失败，请检查文件是否损坏或加密') from exc
    if not pages:
        if not has_text:
            raise ValueError('PDF 没有可提取的文本层，扫描件需要 OCR；本轮暂不支持')
        raise ValueError('未找到指定的质量计划清单表格')
    if not rows:
        raise ValueError('找到指定表头，但表格没有数据行')
    return {'headers': HEADERS, 'rows': rows, 'matchedPages': pages, 'matchedPageCount': len(pages), 'totalPages': total_pages, 'rowCount': len(rows)}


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
    return ['' if cell is None else str(cell) for cell in values]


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
                    'values': json.loads(r['values_json']),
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
            values = json.loads(r['values_json'])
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
