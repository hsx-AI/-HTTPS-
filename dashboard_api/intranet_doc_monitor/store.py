"""SQLite persistence for intranet document snapshots and rename events."""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from ..db import resolve_db_path

WINDOW_DAYS = 7
BEIJING = timezone(timedelta(hours=8))

EVENT_TYPE_RENAME = 'rename'
EVENT_TYPE_ADDED = 'added'
EVENT_TYPE_LABELS = {
    EVENT_TYPE_RENAME: '名称变更',
    EVENT_TYPE_ADDED: '新增文件',
}

SCHEMA_MIGRATIONS: list[tuple[int, str, str]] = [
    (
        1,
        'intranet_doc_monitor_core',
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS collector_status (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            last_attempt_at TEXT,
            last_success_at TEXT,
            status TEXT NOT NULL DEFAULT 'never_run',
            message TEXT NOT NULL DEFAULT '',
            file_count INTEGER NOT NULL DEFAULT 0,
            folder_count INTEGER NOT NULL DEFAULT 0,
            baseline_ready INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        );
        INSERT OR IGNORE INTO collector_status (id, status, message, updated_at)
        VALUES (1, 'never_run', '尚未采集', '');
        CREATE TABLE IF NOT EXISTS file_snapshot (
            file_id TEXT PRIMARY KEY,
            file_guid TEXT NOT NULL DEFAULT '',
            name TEXT NOT NULL,
            parent_folder_id TEXT NOT NULL DEFAULT '',
            folder_path TEXT NOT NULL DEFAULT '',
            create_time_raw TEXT NOT NULL DEFAULT '',
            modify_time_raw TEXT NOT NULL DEFAULT '',
            last_ver_id TEXT NOT NULL DEFAULT '',
            last_ver_num TEXT NOT NULL DEFAULT '',
            collected_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_file_snapshot_parent ON file_snapshot (parent_folder_id);
        CREATE TABLE IF NOT EXISTS folder_snapshot (
            folder_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            parent_folder_id TEXT NOT NULL DEFAULT '',
            path TEXT NOT NULL DEFAULT '',
            name_path TEXT NOT NULL DEFAULT '',
            collected_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS name_change_events (
            id INTEGER PRIMARY KEY,
            detected_at TEXT NOT NULL,
            file_id TEXT NOT NULL,
            file_guid TEXT NOT NULL DEFAULT '',
            folder_path TEXT NOT NULL DEFAULT '',
            old_name TEXT NOT NULL,
            new_name TEXT NOT NULL,
            collect_batch_id TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_name_change_detected ON name_change_events (detected_at DESC, id DESC);
        CREATE INDEX IF NOT EXISTS idx_name_change_file ON name_change_events (file_id, detected_at DESC);
        CREATE TABLE IF NOT EXISTS processed_batches (
            batch_id TEXT PRIMARY KEY,
            completed_at TEXT NOT NULL,
            file_count INTEGER NOT NULL,
            event_count INTEGER NOT NULL
        );
        """,
    ),
    (
        2,
        'intranet_doc_event_type',
        """
        ALTER TABLE name_change_events ADD COLUMN event_type TEXT NOT NULL DEFAULT 'rename';
        CREATE INDEX IF NOT EXISTS idx_name_change_type ON name_change_events (event_type, detected_at DESC);
        """,
    ),
]


@dataclass(frozen=True)
class FileRecord:
    file_id: str
    file_guid: str
    name: str
    parent_folder_id: str
    folder_path: str
    create_time_raw: str
    modify_time_raw: str
    last_ver_id: str
    last_ver_num: str


@dataclass(frozen=True)
class FolderRecord:
    folder_id: str
    name: str
    parent_folder_id: str
    path: str
    name_path: str


@dataclass(frozen=True)
class NameChangeEvent:
    detected_at: str
    file_id: str
    file_guid: str
    folder_path: str
    old_name: str
    new_name: str
    collect_batch_id: str = ''
    event_type: str = EVENT_TYPE_RENAME


def db_path() -> Path:
    raw = os.environ.get('NQD_INTRANET_DOC_MONITOR_DB', '').strip()
    if raw:
        path = Path(raw)
        return path if path.is_absolute() else Path.cwd() / path
    formal = Path('/srv/nuclear-quality-dashboard/data') / 'intranet_document_monitor.db'
    # Prefer formal path on Ubuntu; otherwise sit next to AE snapshot locally.
    if formal.parent.is_dir() or os.environ.get('NQD_INTRANET_DOC_MONITOR_USE_FORMAL', '').strip() == '1':
        return formal
    return resolve_db_path('ae').parent / 'intranet_document_monitor.db'


def beijing_now_iso() -> str:
    return datetime.now(BEIJING).isoformat(timespec='seconds')


def window_start_iso(now: datetime | None = None) -> str:
    current = now or datetime.now(BEIJING)
    if current.tzinfo is None:
        current = current.replace(tzinfo=BEIJING)
    return (current.astimezone(BEIJING) - timedelta(days=WINDOW_DAYS)).isoformat(timespec='seconds')


def applied_versions(conn: sqlite3.Connection) -> set[int]:
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'schema_migrations' not in tables:
        return set()
    return {row[0] for row in conn.execute('SELECT version FROM schema_migrations')}


def plan(path: Path | None = None) -> dict:
    target = Path(path or db_path())
    if not target.exists():
        pending = [(version, name) for version, name, _ in SCHEMA_MIGRATIONS]
        return {
            'path': str(target),
            'exists': False,
            'applied': [],
            'pending': [{'version': version, 'name': name} for version, name in pending],
            'irreversible': bool(pending),
            'notes': 'Intranet monitor DB missing; first apply creates schema. Separate from AE/CGN/catalog.',
        }
    with closing(sqlite3.connect(f'file:{target.resolve().as_posix()}?mode=ro', uri=True)) as conn:
        applied = sorted(applied_versions(conn))
        pending = [(version, name) for version, name, _ in SCHEMA_MIGRATIONS if version not in set(applied)]
    return {
        'path': str(target),
        'exists': True,
        'applied': applied,
        'pending': [{'version': version, 'name': name} for version, name in pending],
        'irreversible': bool(pending),
        'notes': 'Pending intranet monitor migrations run only during --apply / migrate.',
    }


def migrate(path: Path | None = None, backup_dir: Path | None = None) -> dict:
    from ..migrations import backup_sqlite

    target = Path(path or db_path())
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(target)) as conn:
        current = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        applied = applied_versions(conn)
        pending = [(version, name, sql) for version, name, sql in SCHEMA_MIGRATIONS if version not in applied]
        if not pending:
            return {'applied': [], 'backup': None, 'path': str(target)}

        backup = None
        if target.exists() and target.stat().st_size and current:
            destination = Path(backup_dir) if backup_dir else target.parent / 'backups'
            destination.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime('%Y%m%d-%H%M%S-%f')
            backup = destination / f'{target.stem}-{stamp}.db'
            backup_sqlite(target, backup)
        try:
            # executescript auto-commits; run statements individually inside one transaction.
            conn.execute('BEGIN IMMEDIATE')
            conn.execute(
                'CREATE TABLE IF NOT EXISTS schema_migrations ('
                'version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)'
            )
            for version, name, sql in pending:
                for statement in _split_sql(sql):
                    conn.execute(statement)
                conn.execute(
                    'INSERT INTO schema_migrations VALUES (?, ?, ?)',
                    (version, name, beijing_now_iso()),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {'applied': [version for version, _, _ in pending], 'backup': str(backup) if backup else None, 'path': str(target)}


def _split_sql(script: str) -> list[str]:
    parts: list[str] = []
    for chunk in script.split(';'):
        statement = chunk.strip()
        if statement:
            parts.append(statement)
    return parts


def ensure_migrated(path: Path | None = None) -> Path:
    target = Path(path or db_path())
    migrate(target)
    return target


def connect(path: Path | None = None, *, readonly: bool = False) -> sqlite3.Connection:
    target = ensure_migrated(path) if not readonly else Path(path or db_path())
    if readonly:
        if not target.exists():
            raise FileNotFoundError(target)
        conn = sqlite3.connect(f'file:{target.resolve().as_posix()}?mode=ro', uri=True)
    else:
        conn = sqlite3.connect(target)
    conn.row_factory = sqlite3.Row
    return conn


def get_status(conn: sqlite3.Connection) -> dict:
    row = conn.execute('SELECT * FROM collector_status WHERE id = 1').fetchone()
    if not row:
        return {
            'status': 'never_run',
            'message': '尚未采集',
            'lastAttemptAt': None,
            'lastSuccessAt': None,
            'fileCount': 0,
            'folderCount': 0,
            'baselineReady': False,
        }
    return {
        'status': row['status'],
        'message': row['message'],
        'lastAttemptAt': row['last_attempt_at'],
        'lastSuccessAt': row['last_success_at'],
        'fileCount': int(row['file_count'] or 0),
        'folderCount': int(row['folder_count'] or 0),
        'baselineReady': bool(row['baseline_ready']),
    }


def set_attempt(conn: sqlite3.Connection, *, status: str, message: str) -> None:
    now = beijing_now_iso()
    conn.execute(
        """
        UPDATE collector_status
        SET last_attempt_at = ?, status = ?, message = ?, updated_at = ?
        WHERE id = 1
        """,
        (now, status, message, now),
    )


def load_file_snapshot(conn: sqlite3.Connection) -> dict[str, FileRecord]:
    rows = {}
    for row in conn.execute('SELECT * FROM file_snapshot'):
        rows[str(row['file_id'])] = FileRecord(
            file_id=str(row['file_id']),
            file_guid=row['file_guid'] or '',
            name=row['name'],
            parent_folder_id=str(row['parent_folder_id'] or ''),
            folder_path=row['folder_path'] or '',
            create_time_raw=row['create_time_raw'] or '',
            modify_time_raw=row['modify_time_raw'] or '',
            last_ver_id=str(row['last_ver_id'] or ''),
            last_ver_num=row['last_ver_num'] or '',
        )
    return rows


def commit_successful_collect(
    conn: sqlite3.Connection,
    *,
    batch_id: str,
    files: Iterable[FileRecord],
    folders: Iterable[FolderRecord],
    events: Iterable[NameChangeEvent],
    collected_at: str,
    baseline_ready: bool,
    message: str,
) -> None:
    """Replace snapshots and append rename events only after a complete successful crawl."""
    file_list = list(files)
    folder_list = list(folders)
    event_list = list(events)
    existing = conn.execute('SELECT 1 FROM processed_batches WHERE batch_id = ?', (batch_id,)).fetchone()
    if existing:
        return

    conn.execute('BEGIN IMMEDIATE')
    try:
        conn.execute('DELETE FROM file_snapshot')
        conn.execute('DELETE FROM folder_snapshot')
        conn.executemany(
            """
            INSERT INTO file_snapshot (
                file_id, file_guid, name, parent_folder_id, folder_path,
                create_time_raw, modify_time_raw, last_ver_id, last_ver_num, collected_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    f.file_id,
                    f.file_guid,
                    f.name,
                    f.parent_folder_id,
                    f.folder_path,
                    f.create_time_raw,
                    f.modify_time_raw,
                    f.last_ver_id,
                    f.last_ver_num,
                    collected_at,
                )
                for f in file_list
            ],
        )
        conn.executemany(
            """
            INSERT INTO folder_snapshot (
                folder_id, name, parent_folder_id, path, name_path, collected_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (f.folder_id, f.name, f.parent_folder_id, f.path, f.name_path, collected_at)
                for f in folder_list
            ],
        )
        conn.executemany(
            """
            INSERT INTO name_change_events (
                detected_at, file_id, file_guid, folder_path, old_name, new_name, collect_batch_id, event_type
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    e.detected_at,
                    e.file_id,
                    e.file_guid,
                    e.folder_path,
                    e.old_name,
                    e.new_name,
                    e.collect_batch_id or batch_id,
                    e.event_type or EVENT_TYPE_RENAME,
                )
                for e in event_list
            ],
        )
        conn.execute(
            """
            INSERT INTO processed_batches (batch_id, completed_at, file_count, event_count)
            VALUES (?, ?, ?, ?)
            """,
            (batch_id, collected_at, len(file_list), len(event_list)),
        )
        conn.execute(
            """
            UPDATE collector_status
            SET last_attempt_at = ?, last_success_at = ?, status = ?, message = ?,
                file_count = ?, folder_count = ?, baseline_ready = ?, updated_at = ?
            WHERE id = 1
            """,
            (
                collected_at,
                collected_at,
                'ok',
                message,
                len(file_list),
                len(folder_list),
                1 if baseline_ready else 0,
                collected_at,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def list_recent_events(conn: sqlite3.Connection, *, since: str | None = None) -> list[dict]:
    """Latest event per file_id (added or rename), kept when that latest event is within 7 days.

    History rows stay in the DB; only the overview payload is deduped. Display window
    restarts from the latest event's detected_at for that file — not from older ones.
    """
    cutoff = since or window_start_iso()
    # Latest event per file_id by (detected_at DESC, id DESC), then keep those still inside the window.
    columns = {row[1] for row in conn.execute('PRAGMA table_info(name_change_events)')}
    has_event_type = 'event_type' in columns
    type_select = 'e.event_type' if has_event_type else f"'{EVENT_TYPE_RENAME}' AS event_type"
    rows = conn.execute(
        f"""
        SELECT e.id, e.detected_at, e.folder_path, e.old_name, e.new_name, e.file_id, e.file_guid,
               {type_select}
        FROM name_change_events e
        WHERE NOT EXISTS (
            SELECT 1 FROM name_change_events newer
            WHERE newer.file_id = e.file_id
              AND (
                newer.detected_at > e.detected_at
                OR (newer.detected_at = e.detected_at AND newer.id > e.id)
              )
        )
        AND e.detected_at >= ?
        ORDER BY e.detected_at DESC, e.id DESC
        """,
        (cutoff,),
    ).fetchall()
    items = []
    for row in rows:
        event_type = (row['event_type'] or EVENT_TYPE_RENAME).strip() or EVENT_TYPE_RENAME
        items.append({
            'id': int(row['id']),
            'eventId': int(row['id']),
            'detectedAt': row['detected_at'],
            'folderPath': row['folder_path'],
            'oldName': row['old_name'] or '',
            'newName': row['new_name'] or '',
            'fileId': str(row['file_id']),
            'fileGuid': row['file_guid'] or '',
            'eventType': event_type,
            'eventTypeLabel': EVENT_TYPE_LABELS.get(event_type, event_type),
        })
    return items
