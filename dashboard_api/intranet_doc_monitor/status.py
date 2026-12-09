"""Lightweight intranet-doc collector health for the sidebar. Never starts a crawl."""
from __future__ import annotations

import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import credentials_configured, env_file_path, redact_error
from .store import connect, db_path, get_status

BEIJING = timezone(timedelta(hours=8))
TIMER_UNIT = 'nqd-intranet-doc-monitor.timer'
SERVICE_UNIT = 'nqd-intranet-doc-monitor.service'
DEFAULT_SCHEDULE_HOUR = 8
DEFAULT_SCHEDULE_MINUTE = 0
DEFAULT_GRACE_MINUTES = 60
SYSTEMD_TIMEOUT_SECONDS = 2.0


def _grace_minutes() -> int:
    raw = os.environ.get('NQD_INTRANET_DOC_OVERDUE_GRACE_MINUTES', '').strip()
    try:
        return max(0, int(raw)) if raw else DEFAULT_GRACE_MINUTES
    except ValueError:
        return DEFAULT_GRACE_MINUTES


def _schedule_hm() -> tuple[int, int]:
    hour = DEFAULT_SCHEDULE_HOUR
    minute = DEFAULT_SCHEDULE_MINUTE
    raw = os.environ.get('NQD_INTRANET_DOC_SCHEDULE', '').strip()  # HH:MM Beijing
    if raw and ':' in raw:
        try:
            h, m = raw.split(':', 1)
            hour, minute = int(h), int(m)
        except ValueError:
            pass
    return hour, minute


def _now_beijing() -> datetime:
    return datetime.now(BEIJING)


def _parse_iso(value: str | None) -> datetime | None:
    text = (value or '').strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=BEIJING)
    return parsed.astimezone(BEIJING)


def _systemctl_available() -> bool:
    return shutil.which('systemctl') is not None


def _systemctl_show(unit: str) -> dict[str, str]:
    if not _systemctl_available():
        return {}
    try:
        proc = subprocess.run(
            ['systemctl', 'show', unit, '--no-page', '--property=LoadState,ActiveState,SubState,UnitFileState,Result,ExecMainStatus'],
            capture_output=True,
            text=True,
            timeout=SYSTEMD_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {'_error': 'systemd_query_failed'}
    if proc.returncode != 0:
        return {'_error': 'systemd_query_failed'}
    values: dict[str, str] = {}
    for line in (proc.stdout or '').splitlines():
        if '=' in line:
            key, value = line.split('=', 1)
            values[key.strip()] = value.strip()
    return values


def _short_reason_from_message(message: str) -> str:
    text = redact_error(message or '').lower()
    if '登录' in text or 'auth' in text or 'successed' in text:
        return '登录失败'
    if '未配置' in text or '凭据' in text:
        return '尚未配置'
    return '最近采集失败'


def build_sidebar_status() -> dict:
    """Return compact ok/label/reason for the left sidebar. Never triggers collection."""
    try:
        return _build_sidebar_status()
    except Exception as exc:
        return {
            'ok': False,
            'state': 'api_error',
            'label': '内网文档采集异常',
            'reason': '状态接口不可用',
            'detail': redact_error(str(exc)),
            'scheduler': {'available': _systemctl_available()},
        }


def _build_sidebar_status() -> dict:
    creds = credentials_configured()
    path = db_path()
    scheduler = _scheduler_snapshot()
    now = _now_beijing()

    if not creds:
        return _result(False, 'unconfigured', '内网文档采集异常', '尚未配置', scheduler=scheduler)

    db_status = {
        'status': 'never_run',
        'message': '',
        'lastAttemptAt': None,
        'lastSuccessAt': None,
        'baselineReady': False,
        'fileCount': 0,
    }
    if path.exists():
        conn = connect(path, readonly=True)
        try:
            db_status = get_status(conn)
        finally:
            conn.close()

    state = (db_status.get('status') or 'never_run').strip()
    message = redact_error(db_status.get('message') or '')

    if state == 'running':
        return _result(True, 'running', '内网文档采集正常', '正在采集', detail=message, scheduler=scheduler, db=db_status)

    if state == 'error':
        return _result(
            False,
            'collect_error',
            '内网文档采集异常',
            _short_reason_from_message(message),
            detail=message or '最近采集失败',
            scheduler=scheduler,
            db=db_status,
        )

    if not db_status.get('baselineReady') or state == 'never_run':
        return _result(False, 'never_run', '内网文档采集异常', '尚未完成首次采集', scheduler=scheduler, db=db_status)

    # Scheduler problems (Linux with systemd expected). Mac/dev: skip unit checks.
    if scheduler.get('available'):
        if scheduler.get('timerLoadState') == 'not-found' or scheduler.get('serviceLoadState') == 'not-found':
            return _result(False, 'unit_missing', '内网文档采集异常', '定时任务未启用', detail='监控单元不存在', scheduler=scheduler, db=db_status)
        if scheduler.get('timerUnitFileState') not in ('enabled', 'enabled-runtime', 'static'):
            # disabled / bad
            if scheduler.get('timerUnitFileState') in ('disabled', 'masked', 'bad', ''):
                return _result(False, 'timer_disabled', '内网文档采集异常', '定时任务未启用', scheduler=scheduler, db=db_status)
        if scheduler.get('queryError'):
            return _result(False, 'scheduler_unknown', '内网文档采集异常', '状态接口不可用', detail='无法读取 systemd 状态', scheduler=scheduler, db=db_status)

    # Overdue relative to today's Beijing schedule + grace.
    if _is_overdue(now, db_status.get('lastSuccessAt')):
        return _result(
            False,
            'overdue',
            '内网文档采集异常',
            '已超过应采集时间',
            detail=f'计划每日 {_schedule_label()}，最近成功 {db_status.get("lastSuccessAt") or "无"}',
            scheduler=scheduler,
            db=db_status,
        )

    return _result(True, 'ok', '内网文档采集正常', '', scheduler=scheduler, db=db_status)


def _schedule_label() -> str:
    hour, minute = _schedule_hm()
    return f'{hour:02d}:{minute:02d}'


def _is_overdue(now: datetime, last_success_at: str | None) -> bool:
    hour, minute = _schedule_hm()
    due = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    grace = timedelta(minutes=_grace_minutes())
    if now < due + grace:
        return False
    last = _parse_iso(last_success_at)
    if last is None:
        return True
    return last < due


def _scheduler_snapshot() -> dict:
    if not _systemctl_available():
        return {
            'available': False,
            'platform': 'no-systemd',
            'note': '开发环境无 systemd，仅根据采集库状态判断',
        }
    timer = _systemctl_show(TIMER_UNIT)
    service = _systemctl_show(SERVICE_UNIT)
    if timer.get('_error') or service.get('_error'):
        return {'available': True, 'queryError': True}
    return {
        'available': True,
        'timerLoadState': timer.get('LoadState', ''),
        'timerActiveState': timer.get('ActiveState', ''),
        'timerSubState': timer.get('SubState', ''),
        'timerUnitFileState': timer.get('UnitFileState', ''),
        'serviceLoadState': service.get('LoadState', ''),
        'serviceActiveState': service.get('ActiveState', ''),
        'serviceSubState': service.get('SubState', ''),
        'serviceResult': service.get('Result', ''),
        # oneshot inactive/dead after a finished run is normal; not treated as a crawl failure by itself.
        'oneshotIdleNormal': service.get('ActiveState') in ('inactive', 'dead', ''),
    }


def _result(ok: bool, state: str, label: str, reason: str, *, detail: str = '', scheduler: dict | None = None, db: dict | None = None) -> dict:
    payload = {
        'ok': ok,
        'state': state,
        'label': label,
        'reason': reason,
        'detail': detail or reason,
        'schedule': {
            'timezone': 'Asia/Shanghai',
            'dailyAt': _schedule_label(),
            'graceMinutes': _grace_minutes(),
        },
        'scheduler': scheduler or {},
        'credentialsFile': str(env_file_path()),
    }
    if db:
        payload['lastSuccessAt'] = db.get('lastSuccessAt')
        payload['lastAttemptAt'] = db.get('lastAttemptAt')
        payload['fileCount'] = db.get('fileCount') or 0
        payload['collectStatus'] = db.get('status')
        payload['baselineReady'] = bool(db.get('baselineReady'))
    return payload
