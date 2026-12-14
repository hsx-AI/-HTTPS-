"""Single-instance crawl, baseline, and rename detection for intranet documents."""
from __future__ import annotations

import hashlib
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from .client import IntranetDocClient, MonitorClientError
from .config import MonitorConfig, load_config, redact_error
from .store import (
    EVENT_TYPE_ADDED,
    EVENT_TYPE_RENAME,
    FileRecord,
    FolderRecord,
    NameChangeEvent,
    beijing_now_iso,
    commit_successful_collect,
    connect,
    ensure_migrated,
    get_status,
    load_file_snapshot,
    set_attempt,
)


class CollectSkipped(RuntimeError):
    """Not an error — credentials missing or lock held."""


@dataclass
class CollectResult:
    ok: bool
    status: str
    message: str
    file_count: int = 0
    folder_count: int = 0
    event_count: int = 0
    baseline: bool = False


class FileLock:
    """Best-effort single-instance lock using O_EXCL lock file."""

    def __init__(self, path: Path):
        self.path = path
        self._fd: int | None = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            os.write(self._fd, f'{os.getpid()}\n'.encode('ascii'))
            return True
        except FileExistsError:
            return False

    def release(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            finally:
                self._fd = None
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass

    def __enter__(self):
        if not self.acquire():
            raise CollectSkipped('已有采集任务在运行（锁文件存在）')
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


def lock_path(db: Path) -> Path:
    return db.with_suffix(db.suffix + '.lock')


def _text(value) -> str:
    return '' if value is None else str(value).strip()


def crawl_tree(client: IntranetDocClient, config: MonitorConfig) -> tuple[list[FileRecord], list[FolderRecord]]:
    """Recursively walk authorized root only; folder/file IDs tracked in separate namespaces."""
    root_id = str(config.root_folder_id)
    files: dict[str, FileRecord] = {}
    folders: dict[str, FolderRecord] = {}
    queue: list[str] = [root_id]
    seen_folders: set[str] = set()

    while queue:
        folder_id = queue.pop(0)
        if folder_id in seen_folders:
            continue
        seen_folders.add(folder_id)
        pages = client.iter_folder_pages(folder_id)
        if not pages:
            raise MonitorClientError(f'目录 {folder_id} 无分页结果')

        first = pages[0]
        if folder_id == root_id:
            if config.root_folder_name and first.folder_name and first.folder_name != config.root_folder_name:
                raise MonitorClientError(
                    f'根目录名称不匹配：期望 {config.root_folder_name}，实际 {first.folder_name}'
                )

        name_path = first.name_path or first.folder_name or ''
        folders[folder_id] = FolderRecord(
            folder_id=folder_id,
            name=first.folder_name or '',
            parent_folder_id='',
            path=name_path,
            name_path=name_path,
        )

        for page in pages:
            for item in page.folders:
                child_id = _text(item.get('id'))
                if not child_id:
                    raise MonitorClientError(f'目录 {folder_id} 存在缺少 id 的子文件夹')
                if child_id in folders and child_id != folder_id:
                    # Same folder id appearing under multiple parents is abnormal.
                    pass
                folders[child_id] = FolderRecord(
                    folder_id=child_id,
                    name=_text(item.get('name')),
                    parent_folder_id=_text(item.get('parentFolderId') or folder_id),
                    path=_text(item.get('path')),
                    name_path=_text(item.get('path')) or _text(item.get('name')),
                )
                if child_id not in seen_folders:
                    queue.append(child_id)

            for item in page.files:
                file_id = _text(item.get('id'))
                if not file_id:
                    raise MonitorClientError(f'目录 {folder_id} 存在缺少 id 的文件')
                if file_id in files:
                    raise MonitorClientError(f'文件 id 重复：{file_id}')
                folder_path = name_path or _text(item.get('path'))
                files[file_id] = FileRecord(
                    file_id=file_id,
                    file_guid=_text(item.get('fileGuid')),
                    name=_text(item.get('name')),
                    parent_folder_id=_text(item.get('parentFolderId') or folder_id),
                    folder_path=folder_path,
                    create_time_raw=_text(item.get('createTime')),
                    modify_time_raw=_text(item.get('modifyTime')),
                    last_ver_id=_text(item.get('lastVerId')),
                    last_ver_num=_text(item.get('lastVerNumStr')),
                )

    # Re-attach folder paths for files using parent folder name_path when available.
    enriched_files: list[FileRecord] = []
    for record in files.values():
        parent = folders.get(record.parent_folder_id)
        folder_path = (parent.name_path if parent and parent.name_path else record.folder_path) or record.folder_path
        enriched_files.append(
            FileRecord(
                file_id=record.file_id,
                file_guid=record.file_guid,
                name=record.name,
                parent_folder_id=record.parent_folder_id,
                folder_path=folder_path,
                create_time_raw=record.create_time_raw,
                modify_time_raw=record.modify_time_raw,
                last_ver_id=record.last_ver_id,
                last_ver_num=record.last_ver_num,
            )
        )
    return enriched_files, list(folders.values())


def detect_file_events(
    previous: dict[str, FileRecord],
    current: list[FileRecord],
    *,
    detected_at: str,
    batch_id: str,
    emit_events: bool,
) -> list[NameChangeEvent]:
    """Compare by stable file_id only.

    - file_id present now, absent in last successful snapshot → 新增文件
    - same file_id, different name → 名称变更
    Deletes/moves without rename do not emit events. First baseline must pass emit_events=False.
    """
    if not emit_events:
        return []
    events: list[NameChangeEvent] = []
    current_map = {item.file_id: item for item in current}
    for file_id, new_item in current_map.items():
        old_item = previous.get(file_id)
        if not old_item:
            events.append(
                NameChangeEvent(
                    detected_at=detected_at,
                    file_id=file_id,
                    file_guid=new_item.file_guid,
                    folder_path=new_item.folder_path,
                    old_name='',
                    new_name=new_item.name,
                    collect_batch_id=batch_id,
                    event_type=EVENT_TYPE_ADDED,
                )
            )
            continue
        if old_item.name != new_item.name:
            events.append(
                NameChangeEvent(
                    detected_at=detected_at,
                    file_id=file_id,
                    file_guid=new_item.file_guid or old_item.file_guid,
                    folder_path=new_item.folder_path,
                    old_name=old_item.name,
                    new_name=new_item.name,
                    collect_batch_id=batch_id,
                    event_type=EVENT_TYPE_RENAME,
                )
            )
    return events


def detect_renames(
    previous: dict[str, FileRecord],
    current: list[FileRecord],
    *,
    detected_at: str,
    batch_id: str,
    emit_events: bool,
) -> list[NameChangeEvent]:
    """Backward-compatible alias: full change detection (added + rename)."""
    return detect_file_events(
        previous,
        current,
        detected_at=detected_at,
        batch_id=batch_id,
        emit_events=emit_events,
    )


def fingerprint_files(files: list[FileRecord]) -> str:
    parts = sorted(f'{f.file_id}|{f.name}|{f.folder_path}|{f.file_guid}' for f in files)
    digest = hashlib.sha256('\n'.join(parts).encode('utf-8')).hexdigest()
    return digest


def run_collect(config: MonitorConfig | None = None, *, client: IntranetDocClient | None = None) -> CollectResult:
    cfg = config or load_config()
    if not cfg.configured:
        raise CollectSkipped('未配置内网文档监控凭据，跳过采集')

    db = ensure_migrated()
    owns_client = client is None
    http = client

    with FileLock(lock_path(db)):
        conn = connect(db)
        try:
            set_attempt(conn, status='running', message='采集进行中')
            conn.commit()
            previous = load_file_snapshot(conn)
            baseline_ready = bool(get_status(conn).get('baselineReady'))
            had_snapshot = bool(previous)

            if http is None:
                http = IntranetDocClient(cfg)
                http.login()

            files, folders = crawl_tree(http, cfg)
            collected_at = beijing_now_iso()
            batch_seed = fingerprint_files(files) + '|' + collected_at
            batch_id = hashlib.sha256(batch_seed.encode('utf-8')).hexdigest()[:32]

            # First successful full crawl establishes baseline without flooding 新增/改名.
            emit_events = had_snapshot and baseline_ready
            events = detect_file_events(
                previous,
                files,
                detected_at=collected_at,
                batch_id=batch_id,
                emit_events=emit_events,
            )
            added_n = sum(1 for e in events if e.event_type == EVENT_TYPE_ADDED)
            rename_n = sum(1 for e in events if e.event_type == EVENT_TYPE_RENAME)
            if not emit_events:
                message = '首次基线已建立，仅记录现状，不产生新增或名称变更事件'
            elif events:
                message = f'采集成功，新增文件 {added_n} 条，名称变更 {rename_n} 条'
            else:
                message = '采集成功，无新增文件或名称变更'
            commit_successful_collect(
                conn,
                batch_id=batch_id,
                files=files,
                folders=folders,
                events=events,
                collected_at=collected_at,
                baseline_ready=True,
                message=message,
            )
            return CollectResult(
                ok=True,
                status='ok',
                message=message,
                file_count=len(files),
                folder_count=len(folders),
                event_count=len(events),
                baseline=not emit_events,
            )
        except CollectSkipped:
            raise
        except Exception as exc:
            message = redact_error(str(exc))
            try:
                set_attempt(conn, status='error', message=message)
                conn.commit()
            except Exception:
                pass
            print(f'[intranet-doc-monitor] {message}', file=sys.stderr, flush=True)
            return CollectResult(ok=False, status='error', message=message)
        finally:
            conn.close()
            if owns_client and http is not None:
                http.close()


def log(message: str) -> None:
    print(f'[intranet-doc-monitor] {message}', file=sys.stderr, flush=True)
