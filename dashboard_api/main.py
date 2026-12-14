from __future__ import annotations

import csv
import hmac
import io
import json
import os
import sqlite3
import tempfile
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, JSONResponse

from . import activity, queries, catalog, pdf_catalog, pdf_comparison
from .bootstrap import initialize_service_databases
from .db import resolve_db_path, SOURCES, active_source, available_sources
from .intranet_doc_monitor import get_health_only as intranet_doc_health
from .intranet_doc_monitor import get_overview_section as intranet_doc_overview


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Shared by `python -m dashboard_api.main` and systemd `uvicorn ...:app`.
    initialize_service_databases()
    yield


app = FastAPI(title="核电质量计划看板 API", version="1.0.0", lifespan=lifespan)
MAX_DATABASE_BYTES = 512 * 1024 * 1024
REQUIRED_DOCUMENT_COLUMNS = {
    "文件名称", "文件编号", "文件版本", "所属项目", "制造单位", "流程状态", "版本状态",
    "是否分章节", "创建时间", "发起人", "文件类别", "适用机组号", "供应商名称", "设备名称",
    "合同号", "核安全报送级别", "是否采购分包", "是否含SPV设备", "SPV位号", "总包方部门",
    "板块", "相关供方工作模式", "制造单位供方级别", "审查结论", "发起单位", "fetched_at",
}


def sync_status_path(source='ae') -> Path:
    return resolve_db_path(source).parent / ('sync_status.json' if source=='ae' else 'cgn_sync_status.json')

@app.middleware('http')
async def select_source(request, call_next):
    source = request.query_params.get('source','全部')
    if source not in ('全部',*SOURCES): return JSONResponse({'detail':'请选择有效的数据平台'},status_code=400)
    token = active_source.set(source)
    try: return await call_next(request)
    finally: active_source.reset(token)



app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/health")
def health() -> dict:
    sources=available_sources()
    return {'ok':any(s['available'] for s in sources),'sources':sources,'message':'ready' if any(s['available'] for s in sources) else '尚未收到平台数据'}

@app.get('/api/sync/status')
def sync_status():
    sources=[]
    for source,label in SOURCES.items():
        if active_source.get() not in ('全部',source): continue
        path=sync_status_path(source)
        item={'source':source,'label':label,'ok':False,'message':'尚未收到此平台的数据'}
        if path.exists():
            try: item.update(json.loads(path.read_text(encoding='utf-8')),ok=True)
            except (OSError,json.JSONDecodeError): item['message']='同步信息暂时无法读取'
        sources.append(item)
    good=[s for s in sources if s['ok']]
    return {'ok':bool(good),'sources':sources,'documentCount':sum(s.get('documentCount',0) for s in good),
            'receivedAt':max((s.get('receivedAt','') for s in good),default=''),'message':'' if good else '尚未收到平台数据'}


@app.put("/api/sync/database")
async def receive_database(request: Request, authorization: str = Header(default=""), source: str = Query("ae")) -> dict:
    expected = os.environ.get("LAN_SYNC_TOKEN", "").strip()
    supplied = authorization[7:].strip() if authorization.startswith("Bearer ") else ""
    if not expected or not supplied or not hmac.compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="unauthorized")

    if source not in SOURCES: raise HTTPException(400,'请选择数据平台')
    if resolve_db_path('ae').resolve() == resolve_db_path('cgn').resolve(): raise HTTPException(503,'两个平台的数据保存路径不能相同')
    db_path = resolve_db_path(source)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".ecs_receive_", suffix=".db", dir=db_path.parent)
    os.close(fd)
    temp_path = Path(temp_name)
    total_bytes = 0
    try:
        with temp_path.open("wb") as target:
            async for chunk in request.stream():
                total_bytes += len(chunk)
                if total_bytes > MAX_DATABASE_BYTES:
                    raise HTTPException(status_code=413, detail="database snapshot too large")
                target.write(chunk)
        if total_bytes < 100:
            raise HTTPException(status_code=400, detail="empty or invalid database snapshot")

        try:
            conn = sqlite3.connect(temp_path.resolve().as_uri() + "?mode=ro", uri=True)
            try:
                check = conn.execute("PRAGMA integrity_check").fetchone()
                if not check or check[0] != "ok":
                    raise ValueError("SQLite integrity check failed")
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not {"documents", "document_changes"}.issubset(tables):
                    raise ValueError("required dashboard tables are missing")
                columns = {row[1] for row in conn.execute("PRAGMA table_info(documents)")}
                missing = REQUIRED_DOCUMENT_COLUMNS - columns
                if missing:
                    raise ValueError(f"required document columns are missing: {', '.join(sorted(missing))}")
                if 'source_info' in tables:
                    identifiers = {r[0] for r in conn.execute('SELECT source_id FROM source_info')}
                    if identifiers != {source}: raise ValueError('snapshot source does not match destination')
                elif source != 'ae': raise ValueError('CGN source identity is missing')
                if source == 'cgn':
                    if not {'display_code','raw_data','completion_state','updated_at'}.issubset(columns): raise ValueError('CGN source columns missing')
                    keys = conn.execute('SELECT "文件编号",raw_data,completion_state FROM documents').fetchall()
                    for key,raw,state in keys:
                        if not key.startswith('cgn:') or state not in ('done','active','unknown') or not isinstance(json.loads(raw),list): raise ValueError('invalid CGN record')
                change_columns = {row[1] for row in conn.execute("PRAGMA table_info(document_changes)")}
                if not {"文件编号", "field_name", "old_value", "new_value", "changed_at", "source_file", "sync_batch_id"}.issubset(change_columns):
                    raise ValueError("required change tracking columns are missing")
                document_count = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
                latest_fetched_at = conn.execute("SELECT MAX(fetched_at) FROM documents").fetchone()[0]
            finally:
                conn.close()
        except (sqlite3.DatabaseError, ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=f"invalid dashboard database: {exc}") from exc

        received_at = datetime.now().astimezone().isoformat(timespec="seconds")
        pending_events = None
        had_previous = db_path.exists()
        if had_previous:
            try:
                pending_events = activity.diff_snapshots(source, db_path, temp_path, received_at, received_at)
            except Exception as exc:
                pending_events = None
                activity.log(f'{SOURCES[source]} 对比失败，快照仍将按原流程替换：{exc}')

        os.replace(temp_path, db_path)
        if had_previous and pending_events:
            try:
                activity.save_events(pending_events)
            except Exception as exc:
                activity.log(f'{SOURCES[source]} 动态写入失败，快照已替换，本批动态可能遗漏：{exc}')
        status = {
            "receivedAt": received_at,
            "documentCount": document_count,
            "latestFetchedAt": latest_fetched_at,
            "databaseBytes": total_bytes, "source":source, "label":SOURCES[source],
        }
        sync_status_path(source).write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"ok": True, **status}
    finally:
        temp_path.unlink(missing_ok=True)


@app.get("/api/filters")
def filters() -> dict:
    return queries.get_filter_options()


@app.get("/api/overview")
def overview(
    project: str = Query("全部"),
    group: str = Query("全部"),
    period: str = Query("全部"),
) -> dict:
    return queries.get_overview(project, group, period)


def _public_intranet_payload(payload: dict) -> dict:
    banned = {
        'account', 'password', 'token', 'cookie', 'authorization',
        'NQD_INTRANET_DOC_ACCOUNT', 'NQD_INTRANET_DOC_PASSWORD',
    }
    return {key: value for key, value in payload.items() if key not in banned}


@app.get("/api/intranet-doc-monitor")
def intranet_doc_monitor_section() -> dict:
    """Name-change monitor panel. Isolated: failures must not break overview/AE/CGN.

    Does not run the collector. Response must never include credentials/cookies/tokens.
    """
    try:
        payload = intranet_doc_overview()
    except Exception as exc:
        payload = {
            'ok': False,
            'configured': False,
            'status': 'error',
            'message': f'内网文档监控接口异常：{exc}',
            'windowDays': 7,
            'events': [],
            'fileCount': 0,
            'lastSuccessAt': None,
            'health': {
                'ok': False,
                'state': 'api_error',
                'label': '内网文档采集异常',
                'reason': '状态接口不可用',
            },
        }
    return _public_intranet_payload(payload)


@app.get("/api/intranet-doc-monitor/health")
def intranet_doc_monitor_health() -> dict:
    """Lightweight sidebar status. Never starts collection/login."""
    try:
        return _public_intranet_payload(intranet_doc_health())
    except Exception as exc:
        return {
            'ok': False,
            'state': 'api_error',
            'label': '内网文档采集异常',
            'reason': '状态接口不可用',
            'detail': str(exc),
        }


@app.get("/api/activity")
def plan_activity(
    project: str = Query("全部"),
    group: str = Query("全部"),
    page: int = Query(1, ge=1),
    pageSize: int = Query(0, ge=0, le=100),
) -> dict:
    """Read-only activity feed. pageSize=0 returns the full 7-day window (overview marquee)."""
    items = activity.list_recent(project, group)
    total = len(items)
    payload = {'items': items, 'total': total, 'windowDays': activity.WINDOW_DAYS}
    if pageSize > 0:
        start = (page - 1) * pageSize
        payload['items'] = items[start:start + pageSize]
        payload['page'] = page
        payload['pageSize'] = pageSize
    return payload


@app.get("/api/documents")
def documents(
    project: str = Query("全部"),
    group: str = Query("全部"),
    period: str = Query("全部"),
    status: str = Query("全部"),
    q: str = Query(""),
    reportLevel: str = Query(""),
    company: str = Query(""),
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=200),
) -> dict:
    return queries.get_documents(project, group, period, status, q, page, pageSize, reportLevel, company)


@app.get("/api/trace")
def trace(
    project: str = Query("全部"), group: str = Query("全部"), period: str = Query("全部"),
    q: str = Query(""), code: str = Query(""), page: int = Query(1, ge=1),
    pageSize: int = Query(15, ge=1, le=200), changePage: int = Query(1, ge=1),
) -> dict:
    return queries.get_trace(project, group, period, q, code, page, pageSize, changePage)


@app.get("/api/suppliers")
def suppliers(
    project: str = Query("全部"),
    group: str = Query("全部"),
    period: str = Query("全部"),
) -> dict:
    return queries.get_suppliers(project, group, period)


@app.get("/api/governance")
def governance() -> dict:
    return queries.get_governance()


@app.get("/api/export")
def export_csv(
    project: str = Query("全部"),
    group: str = Query("全部"),
    period: str = Query("全部"),
    status: str = Query("全部"),
    q: str = Query(""),
    reportLevel: str = Query(""), company: str = Query(""),
) -> StreamingResponse:
    rows = queries.export_rows(project, group, period, status, q, reportLevel, company)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["数据平台", "文件名称", "文件编号", "制造单位", "流程状态", "创建时间", "适用机组号", "报告类别", "合同号", "内部编号", "最近审批时间", "原平台完整信息"])
    for row in rows:
        writer.writerow(
            [csv_cell(value) for value in [
                row["sourceLabel"], row["name"],
                row.get("displayCode") or row["code"],
                row["company"],
                row["status"],
                row["date"],
                row["unit"],
                row["reportLevel"],
                row["contractNo"], row.get("internalCode"), row.get("latestApprovalAt"), row.get("rawData"),
            ]]
        )
    payload = "\ufeff" + buffer.getvalue()
    return StreamingResponse(
        iter([payload.encode("utf-8")]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="nuclear-quality-plans.csv"'},
    )


def csv_cell(value):
    value = str(value or '')
    return "'" + value if value.startswith(('=', '+', '-', '@', '\t', '\r')) else value


def authorize_catalog(authorization: str) -> None:
    expected = os.environ.get('DASHBOARD_ADMIN_TOKEN', '').strip()
    if not expected:
        raise HTTPException(503, '管理员尚未配置数据维护口令 DASHBOARD_ADMIN_TOKEN')
    supplied = authorization[7:] if authorization.startswith('Bearer ') else ''
    if not supplied or not hmac.compare_digest(supplied, expected):
        raise HTTPException(401, '数据维护口令不正确')


async def limited_body(request: Request, limit=10*1024*1024) -> bytes:
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(413, '导入内容不能超过 10 MB')
        chunks.append(chunk)
    return b''.join(chunks)


@app.post('/api/catalog/auth/verify')
def verify_catalog_auth(authorization: str = Header(default='')) -> dict:
    """Validate maintenance token without performing a write. Never echoes the token."""
    authorize_catalog(authorization)
    return {'ok': True}


@app.post('/api/catalog/preview')
async def preview_catalog(request: Request, filename: str = Query(...), sheet: str = Query(''), authorization: str = Header(default='')):
    authorize_catalog(authorization)
    payload = await limited_body(request)
    try:
        return catalog.preview_file(payload, filename, sheet)
    except Exception as exc:
        raise HTTPException(400, str(exc) if isinstance(exc, ValueError) else '文件读取失败，请检查文件格式和工作表内容') from exc


@app.post('/api/catalog/import')
async def import_catalog(request: Request, authorization: str = Header(default='')):
    authorize_catalog(authorization)
    payload = await limited_body(request)
    try:
        data = json.loads(payload)
        if not isinstance(data, dict):
            raise ValueError('导入请求格式无效')
        return catalog.import_rows(data.get('rows'), data.get('mapping'), str(data.get('filename', '清单')))
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post('/api/catalog/pdf/preview')
async def preview_pdf_catalog(request: Request, authorization: str = Header(default='')):
    authorize_catalog(authorization)
    payload = await limited_body(request)
    try:
        return pdf_catalog.extract(payload)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post('/api/catalog/pdf/import')
async def import_pdf_catalog(request: Request, filename: str = Query(...), authorization: str = Header(default='')):
    """Legacy path: re-extract PDF bytes. Prefer /api/catalog/pdf/commit for edited previews."""
    authorize_catalog(authorization)
    payload = await limited_body(request)
    try:
        return pdf_catalog.save(pdf_catalog.extract(payload), filename)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post('/api/catalog/pdf/commit')
async def commit_pdf_catalog(request: Request, authorization: str = Header(default='')):
    """Save user-confirmed preview rows (including edits) as a new batch. Does not re-parse PDF."""
    authorize_catalog(authorization)
    try:
        data = json.loads(await limited_body(request, 32 * 1024 * 1024))
        if not isinstance(data, dict):
            raise ValueError('导入请求格式无效')
        return pdf_catalog.save_from_preview(data)
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get('/api/catalog/pdf/batches')
def list_pdf_batches() -> dict:
    return pdf_catalog.list_batches()


@app.get('/api/catalog/pdf/batches/{batch_id}')
def get_pdf_batch(batch_id: int, page: int = Query(1, ge=1), pageSize: int = Query(50, ge=1, le=500)):
    result = pdf_catalog.get_batch(batch_id, page, pageSize)
    if result['batch'] is None:
        raise HTTPException(404, '清单不存在')
    return result


@app.post('/api/catalog/pdf/batches/{batch_id}/rows')
async def add_pdf_batch_row(batch_id: int, request: Request, authorization: str = Header(default='')):
    authorize_catalog(authorization)
    try:
        data = json.loads(await limited_body(request, 1024 * 1024))
        if not isinstance(data, dict):
            raise ValueError('行数据格式无效')
        return pdf_catalog.add_row(batch_id, data.get('values'))
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.put('/api/catalog/pdf/batches/{batch_id}/rows/{row_index}')
async def update_pdf_batch_row(batch_id: int, row_index: int, request: Request, authorization: str = Header(default='')):
    authorize_catalog(authorization)
    try:
        data = json.loads(await limited_body(request, 1024 * 1024))
        if not isinstance(data, dict):
            raise ValueError('行数据格式无效')
        values = data.get('values')
        return pdf_catalog.update_row(batch_id, row_index, values)
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.delete('/api/catalog/pdf/batches/{batch_id}')
def delete_pdf_batch(batch_id: int, authorization: str = Header(default='')):
    authorize_catalog(authorization)
    try:
        return pdf_catalog.delete_batch(batch_id)
    except ValueError as exc:
        raise HTTPException(404 if '不存在' in str(exc) else 400, str(exc)) from exc


@app.get('/api/catalog/pdf/latest')
def latest_pdf_catalog(page: int = Query(1, ge=1), pageSize: int = Query(50, ge=1, le=200)):
    return pdf_catalog.latest(page, pageSize)


@app.get('/api/catalog/pdf/comparison')
def compare_pdf_catalog(
    q: str = Query(''),
    view: str = Query('全部'),
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=100),
    batchIds: str | None = Query(default=None),
):
    if view not in ('全部', '双方都有', '仅我方有', '仅业主有', '待核对'):
        raise HTTPException(400, '对比筛选无效')
    return pdf_comparison.compare(q, view, page, pageSize, batch_ids_raw=batchIds)


@app.get('/api/catalog/pdf/comparison/sections')
def compare_pdf_sections(
    q: str = Query(''),
    oneToManyPage: int = Query(1, ge=1),
    otherMatchedPage: int = Query(1, ge=1),
    mineOnlyPage: int = Query(1, ge=1),
    ownerOnlyPage: int = Query(1, ge=1),
    reviewPage: int = Query(1, ge=1),
    pageSize: int = Query(10, ge=1, le=100),
    batchIds: str | None = Query(default=None),
):
    return pdf_comparison.compare_sections(
        q,
        {
            'oneToMany': oneToManyPage, 'otherMatched': otherMatchedPage,
            'mineOnly': mineOnlyPage, 'ownerOnly': ownerOnlyPage, 'review': reviewPage,
        },
        page_size=pageSize,
        batch_ids_raw=batchIds,
    )


@app.put('/api/documents/note')
async def update_document_note(request: Request, authorization: str = Header(default='')):
    authorize_catalog(authorization)
    try:
        data = json.loads(await limited_body(request, 4096))
        if not isinstance(data, dict):
            raise ValueError('备注格式无效')
        code, internal_code = data.get('code'), data.get('internalCode')
        if not isinstance(code, str) or not any(d['code'] == code for d in queries.document_items()):
            raise ValueError('文件编号不存在，请刷新台账')
        return catalog.save_note(code, internal_code)
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get('/api/documents/detail')
def document_detail(code: str = Query(...)):
    item = next((r for r in queries.document_items() if r['code']==code),None)
    if not item: raise HTTPException(404,'找不到这份计划，请刷新后重试')
    return {**item,'fields':json.loads(item.get('rawData') or '[]')}


@app.get('/api/catalog')
def plan_catalog(project: str = Query('全部'), group: str = Query('全部'), q: str = Query(''),
                 status: str = Query('全部'), company: str = Query(''), page: int = Query(1, ge=1), pageSize: int = Query(20, ge=1, le=200)):
    return catalog.compare(queries.document_items(), project, group, q, status, company, page, pageSize)


@app.get('/api/catalog/export')
def export_catalog(project: str = Query('全部'), group: str = Query('全部'), q: str = Query(''), status: str = Query('全部'), company: str = Query('')):
    documents = queries.document_items()
    result = catalog.compare(documents, project, group, q, status, company, 1, catalog.MAX_ROWS + len(documents))
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(['数据平台', '计划名称', '文件编号', '内部编号', '所属项目', '适用机组号', '制造单位', '计划完成时间', '对照结果', '实际文件编号', '当前流程', '最近审批时间', '对应方式'])
    for r in result['items']:
        actual = r.get('actual') or {}
        writer.writerow([csv_cell(v) for v in [SOURCES.get(r.get('dataSource') or actual.get('source'),'AE 协调平台'),r['name'], r.get('displayCode') or r['code'], actual.get('internalCode') or r.get('internalCode'), r['project'], r['unit'], r['company'] or actual.get('company'), r.get('plannedDate'), r['comparisonStatus'], actual.get('displayCode') or actual.get('code'), actual.get('status'), actual.get('latestApprovalAt') or r.get('latestApprovalAt'), r.get('matchMethod')]])
    return StreamingResponse(iter([('\ufeff' + buffer.getvalue()).encode('utf-8')]), media_type='text/csv; charset=utf-8', headers={'Content-Disposition': 'attachment; filename="plan-comparison.csv"'})


def main() -> None:
    import uvicorn

    host = os.environ.get("DASHBOARD_API_HOST", "0.0.0.0")
    port = int(os.environ.get("DASHBOARD_API_PORT", "8787"))
    uvicorn.run("dashboard_api.main:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    main()
