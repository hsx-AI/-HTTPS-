"""Runtime initialization for service-owned databases.

Runs from the FastAPI lifespan (covers both `python -m dashboard_api.main`
and `uvicorn dashboard_api.main:app`). Never creates AE/CGN snapshot DBs.
Must not run at module import time.
"""
from __future__ import annotations

import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from . import activity, migrations
from .db import SOURCES, resolve_db_path
from .intranet_doc_monitor import store as intranet_store


def _log(message: str) -> None:
    print(f'[nqd-bootstrap] {message}', file=sys.stderr, flush=True)


def _integrity_or_raise(path: Path, label: str) -> None:
    if not path.exists():
        return
    if not path.is_file():
        raise RuntimeError(f'{label} 路径不是文件：{path}')
    if path.stat().st_size == 0:
        raise RuntimeError(f'{label} 文件为空，拒绝继续：{path}')
    try:
        with closing(sqlite3.connect(f'file:{path.resolve().as_posix()}?mode=ro', uri=True)) as conn:
            row = conn.execute('PRAGMA integrity_check').fetchone()
    except sqlite3.Error as exc:
        raise RuntimeError(f'{label} 无法以只读方式打开（路径/权限/损坏）：{path}；{exc}') from exc
    if not row or row[0] != 'ok':
        raise RuntimeError(f'{label} SQLite 完整性检查失败：{path}；结果={row[0] if row else None}')


def resolve_runtime_paths() -> dict[str, Path]:
    """Resolve the effective DB paths for the current process environment."""
    ae = resolve_db_path('ae')
    cgn = resolve_db_path('cgn')
    catalog = Path(os.environ.get('PLAN_CATALOG_PATH') or (ae.parent / 'quality_plan_catalog.db'))
    if not catalog.is_absolute():
        catalog = Path(__file__).resolve().parents[1] / catalog
    activity_db = activity.activity_path()
    intranet = intranet_store.db_path()
    return {
        'ae': ae,
        'cgn': cgn,
        'catalog': catalog,
        'activity': activity_db,
        'intranet': intranet,
        'data_dir': ae.parent,
    }


def describe_snapshot_status(paths: dict[str, Path] | None = None) -> list[dict]:
    paths = paths or resolve_runtime_paths()
    items = []
    for source, label in SOURCES.items():
        path = paths['ae'] if source == 'ae' else paths['cgn']
        items.append({
            'source': source,
            'label': label,
            'path': str(path),
            'exists': path.exists(),
            'note': '采集快照；缺失时显示未收到数据，启动不会创建空库',
        })
    return items


def initialize_service_databases(*, backup_dir: Path | None = None) -> dict:
    """Create/migrate service-owned DBs only. Idempotent; preserves existing rows."""
    if os.environ.get('NQD_SKIP_RUNTIME_DB_INIT', '').strip() in ('1', 'true', 'yes'):
        _log('跳过运行时库初始化（NQD_SKIP_RUNTIME_DB_INIT）')
        return {'skipped': True, 'paths': {k: str(v) for k, v in resolve_runtime_paths().items()}}

    paths = resolve_runtime_paths()
    data_dir = paths['data_dir']
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f'无法创建数据目录 {data_dir}：{exc}') from exc

    # Never create empty AE/CGN snapshot databases on startup.
    for key, label in (('ae', 'AE 快照库'), ('cgn', '广核快照库')):
        path = paths[key]
        if path.exists():
            _integrity_or_raise(path, label)
            _log(f'{label} 已存在（只读核验通过）：{path}')
        else:
            _log(f'{label} 不存在，保持未收到数据状态：{path}')

    backup = Path(backup_dir) if backup_dir else (
        Path(os.environ['NQD_BACKUP_DIR']) if os.environ.get('NQD_BACKUP_DIR') else None
    )

    # Existing service DBs: integrity before migrate.
    for key, label in (
        ('catalog', '清单库'),
        ('activity', '动态库'),
        ('intranet', '内网监控库'),
    ):
        if paths[key].exists():
            _integrity_or_raise(paths[key], label)

    catalog_result = migrations.migrate(paths['catalog'], backup_dir=backup)
    activity_result = migrations.migrate_activity(paths['activity'], backup_dir=backup)
    intranet_result = intranet_store.migrate(paths['intranet'], backup_dir=backup)

    # Re-check after create/migrate.
    for key, label in (
        ('catalog', '清单库'),
        ('activity', '动态库'),
        ('intranet', '内网监控库'),
    ):
        if not paths[key].exists():
            raise RuntimeError(f'{label} 初始化后仍不存在：{paths[key]}')
        _integrity_or_raise(paths[key], label)

    result = {
        'skipped': False,
        'paths': {k: str(v) for k, v in paths.items()},
        'snapshots': describe_snapshot_status(paths),
        'catalog': catalog_result,
        'activity': activity_result,
        'intranetMonitor': intranet_result,
    }
    _log(
        '服务自有库就绪：'
        f"catalog applied={catalog_result.get('applied') or []}；"
        f"activity applied={activity_result.get('applied') or []}；"
        f"intranet applied={intranet_result.get('applied') or []}"
    )
    return result
