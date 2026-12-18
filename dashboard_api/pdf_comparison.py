"""Read-only grouping of selected PDF list batches and both source snapshots by business code."""
from __future__ import annotations

import json
import sqlite3
from collections import OrderedDict
from contextlib import closing

from .db import SOURCES, resolve_db_path
from .pdf_catalog import latest, load_all_rows_for_batches, normalize_file_code


def clean(value) -> str:
    return str(value or '').strip()


def uncertain_suffix(code: str, version: str) -> bool:
    return bool(code and version and any(code.endswith(separator + version) and len(code) > len(separator + version) for separator in ('/', '_', '-', '.')))


def owner_rows() -> list[dict]:
    result = []
    for source, label in SOURCES.items():
        path = resolve_db_path(source)
        if not path.exists():
            continue
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            columns = {row[1] for row in conn.execute('PRAGMA table_info(documents)')}
            optional = ', display_code, raw_data' if {'display_code', 'raw_data'} <= columns else ", '' AS display_code, '' AS raw_data"
            for row in conn.execute('SELECT "文件编号", "文件名称", "文件版本", "流程状态"' + optional + ' FROM documents ORDER BY rowid'):
                item = dict(row)
                record_key = clean(item['文件编号'])
                version = clean(item['文件版本'])
                if source == 'ae':
                    code = record_key
                else:
                    code = clean(item['display_code'])
                    if not code:
                        try:
                            fields = json.loads(item['raw_data'] or '[]')
                            code = next((clean(field.get('value')) for field in fields if field.get('name') == '质量计划编码'), '')
                        except (ValueError, TypeError):
                            pass
                result.append({
                    'source': source, 'sourceLabel': label, 'recordKey': record_key,
                    'name': clean(item['文件名称']), 'originalCode': code, 'version': version,
                    'status': clean(item['流程状态']), 'matchCode': code,
                    'needsReview': not code or (source == 'ae' and uncertain_suffix(code, version)),
                })
    return result


def parse_batch_ids(raw: str | None) -> tuple[list[int] | None, bool]:
    """Return (ids, selection_explicit).

    - raw is None → legacy client: fall back to latest batch
    - raw is '' or whitespace → explicit empty selection
    - raw is '1,2,3' → those batches
    """
    if raw is None:
        return None, False
    text = str(raw).strip()
    if not text:
        return [], True
    ids: list[int] = []
    seen: set[int] = set()
    for part in text.split(','):
        part = part.strip()
        if not part:
            continue
        try:
            value = int(part)
        except ValueError as exc:
            raise ValueError(f'无效的清单编号：{part}') from exc
        if value not in seen:
            seen.add(value)
            ids.append(value)
    return ids, True


def compare(q: str = '', view: str = '全部', page: int = 1, page_size: int = 20, batch_ids_raw: str | None = None) -> dict:
    try:
        batch_ids, explicit = parse_batch_ids(batch_ids_raw)
    except ValueError as exc:
        return {
            'hasPdf': False, 'selectionRequired': True, 'selectedBatches': [], 'batches': [],
            'message': str(exc), 'groups': [], 'total': 0, 'page': page, 'pageSize': page_size,
        }

    if explicit and not batch_ids:
        return {
            'hasPdf': False,
            'selectionRequired': True,
            'selectedBatches': [],
            'batches': [],
            'message': '请选择至少一份清单参与对比',
            'groups': [],
            'total': 0,
            'page': page,
            'pageSize': page_size,
        }

    if batch_ids is None:
        # Legacy: latest single batch, full rows (no 10000 hard cut for compare input).
        pdf = latest(1, 10_000_000)
        if not pdf['batch']:
            return {
                'hasPdf': False, 'selectionRequired': False, 'selectedBatches': [], 'batches': [],
                'batch': None, 'groups': [], 'total': 0, 'page': page, 'pageSize': page_size,
                'message': '请先导入 PDF 清单',
            }
        mine_rows = [
            {
                **row,
                'batchId': pdf['batch']['id'],
                'filename': pdf['batch']['filename'],
                'rowId': f"{pdf['batch']['id']}:{row['index']}",
            }
            for row in pdf['rows']
        ]
        selected = [pdf['batch']]
    else:
        selected, mine_rows = load_all_rows_for_batches(batch_ids)
        if not selected:
            return {
                'hasPdf': False,
                'selectionRequired': True,
                'selectedBatches': [],
                'batches': [],
                'message': '所选清单不存在或已被删除',
                'groups': [],
                'total': 0,
                'page': page,
                'pageSize': page_size,
            }

    groups: OrderedDict[str, dict] = OrderedDict()

    def add(code: str, side: str, row: dict, identity: str) -> None:
        key = code if code else identity
        if key not in groups:
            groups[key] = {'key': key, 'matchCode': code, 'owners': [], 'mine': [], 'needsReview': False}
        groups[key][side].append(row)
        groups[key]['needsReview'] |= row['needsReview']

    for row in mine_rows:
        values = row['values']
        code, version = normalize_file_code(values[2]), clean(values[5])
        item = {
            'name': clean(values[1]),
            'originalCode': code,
            'internalCode': clean(values[3]),
            'version': version,
            'status': clean(values[8]),
            'page': row['page'],
            'rowIndex': row['rowIndex'],
            'rowId': row.get('rowId') or f"{row['batchId']}:{row['rowIndex']}",
            'batchId': row['batchId'],
            'filename': row.get('filename') or '',
            'needsReview': not code or uncertain_suffix(code, version),
        }
        add(code, 'mine', item, f"missing:mine:{row['batchId']}:{row['rowIndex']}")
    for row in owner_rows():
        add(row['matchCode'], 'owners', row, f"missing:owner:{row['source']}:{row['recordKey']}")

    output = []
    for group in groups.values():
        owners, mine = len(group['owners']), len(group['mine'])
        if group['needsReview']:
            category = '待核对'
        elif owners and mine:
            category = '双方都有'
        elif mine:
            category = '仅我方有'
        else:
            category = '仅业主有'
        if owners and mine:
            relation = '一对一' if owners == mine == 1 else '一对多' if mine == 1 else '多对一' if owners == 1 else '多对多'
        else:
            relation = category
        group.update(category=category, relation=relation, ownerCount=owners, mineCount=mine)
        if q.strip() and q.strip() not in group['matchCode']:
            continue
        if view != '全部' and category != view:
            continue
        output.append(group)

    primary = selected[0] if len(selected) == 1 else None
    return {
        'hasPdf': True,
        'selectionRequired': False,
        'selectedBatches': selected,
        'batches': selected,
        'batch': primary,
        'selectedCount': len(selected),
        'message': '',
        'groups': output[(page - 1) * page_size:page * page_size],
        'total': len(output),
        'page': page,
        'pageSize': page_size,
    }


SECTION_KEYS = ('oneToMany', 'otherMatched', 'mineOnly', 'ownerOnly', 'review')


def compare_sections(q: str = '', pages: dict | None = None, page_size: int = 10, batch_ids_raw: str | None = None) -> dict:
    """Three visible buckets plus two expandable lists, with independent pagination.

    Full matching runs first (not truncated), then each section is sliced into pages of
    whole file-number groups so mine/owner rows in one group never split across pages.
    """
    pages = pages or {}
    page_size = max(1, int(page_size))
    result = compare(q=q, page=1, page_size=10_000_000, batch_ids_raw=batch_ids_raw)
    if not result.get('hasPdf'):
        return {
            'hasPdf': False,
            'selectionRequired': result.get('selectionRequired', False),
            'selectedBatches': result.get('selectedBatches') or [],
            'batches': result.get('batches') or [],
            'batch': result.get('batch'),
            'message': result.get('message') or '',
            'sections': {key: {'total': 0, 'page': 1, 'pageSize': page_size, 'pageCount': 1, 'groups': []} for key in SECTION_KEYS},
        }
    buckets = {key: [] for key in SECTION_KEYS}
    for group in result['groups']:
        if group['category'] == '待核对':
            key = 'review'
        elif group['ownerCount'] and group['mineCount']:
            # First box displays both 1-to-1 and 1-to-many (mineCount == 1); otherMatched keeps many-to-1 / many-to-many only.
            key = 'oneToMany' if group['mineCount'] == 1 else 'otherMatched'
        elif group['mineCount']:
            key = 'mineOnly'
        else:
            key = 'ownerOnly'
        buckets[key].append(group)
    sections = {}
    for key, groups in buckets.items():
        total = len(groups)
        page_count = max(1, (total + page_size - 1) // page_size) if total else 1
        page = max(1, int(pages.get(key, 1)))
        if page > page_count:
            page = page_count
        sections[key] = {
            'total': total,
            'page': page,
            'pageSize': page_size,
            'pageCount': page_count,
            'groups': groups[(page - 1) * page_size:page * page_size],
        }
    return {
        'hasPdf': True,
        'selectionRequired': False,
        'selectedBatches': result.get('selectedBatches') or [],
        'batches': result.get('batches') or [],
        'batch': result.get('batch'),
        'selectedCount': result.get('selectedCount') or 0,
        'message': '',
        'sections': sections,
    }
