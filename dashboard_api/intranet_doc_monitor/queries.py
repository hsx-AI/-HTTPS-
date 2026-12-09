"""Read-only overview payload for the dashboard. Never triggers a crawl."""
from __future__ import annotations

from .config import credentials_configured, env_file_path
from .store import WINDOW_DAYS, connect, db_path, get_status, list_recent_events, plan

_SECRET_KEYS = frozenset({
    'account', 'password', 'token', 'cookie', 'authorization',
    'NQD_INTRANET_DOC_ACCOUNT', 'NQD_INTRANET_DOC_PASSWORD',
})


def _public_payload(payload: dict) -> dict:
    """Drop any accidental secret-looking keys from the API response."""
    return {key: value for key, value in payload.items() if key not in _SECRET_KEYS}


def get_overview_section() -> dict:
    """Isolated section for 质量计划总览. Failures must not break the rest of overview.

    Display prefers the monitor SQLite status. The API process does not need collector
    credentials in its systemd EnvironmentFile; it only checks whether the protected
    env file (or process env) contains account+password to report configured=true/false.
    """
    try:
        path = db_path()
        creds_ok = credentials_configured()
        env_path = str(env_file_path())

        if path.exists():
            conn = connect(path, readonly=True)
            try:
                status = get_status(conn)
                events = list_recent_events(conn)
                baseline = status.get('baselineReady')
                state = status.get('status') or 'never_run'
                if state == 'never_run':
                    message = '尚未采集，等待首次基线'
                elif state == 'error':
                    message = status.get('message') or '最近一次采集失败，已保留上次有效基线'
                elif baseline and not events:
                    message = '基线已建立，近 7 天暂无名称变更'
                elif baseline:
                    message = f'近 {WINDOW_DAYS} 天检测到 {len(events)} 条名称变更'
                else:
                    message = status.get('message') or '采集状态未知'
                if not creds_ok and baseline:
                    message = f'{message}（当前未见可用凭据文件，定时采集将跳过）'
                return _public_payload({
                    'ok': state != 'error',
                    'configured': creds_ok,
                    'status': state,
                    'message': message,
                    'windowDays': WINDOW_DAYS,
                    'events': [
                        {
                            'detectedAt': item['detectedAt'],
                            'folderPath': item['folderPath'],
                            'oldName': item['oldName'],
                            'newName': item['newName'],
                        }
                        for item in events
                    ],
                    'fileCount': status.get('fileCount') or 0,
                    'folderCount': status.get('folderCount') or 0,
                    'lastSuccessAt': status.get('lastSuccessAt'),
                    'lastAttemptAt': status.get('lastAttemptAt'),
                    'baselineReady': bool(baseline),
                    'credentialsFile': env_path,
                })
            finally:
                conn.close()

        if not creds_ok:
            return _public_payload({
                'ok': False,
                'configured': False,
                'status': 'unconfigured',
                'message': '未配置内网文档监控凭据',
                'windowDays': WINDOW_DAYS,
                'events': [],
                'fileCount': 0,
                'lastSuccessAt': None,
                'credentialsFile': env_path,
            })

        return _public_payload({
            'ok': True,
            'configured': True,
            'status': 'never_run',
            'message': '尚未采集，等待首次基线',
            'windowDays': WINDOW_DAYS,
            'events': [],
            'fileCount': 0,
            'lastSuccessAt': None,
            'credentialsFile': env_path,
        })
    except Exception as exc:
        return _public_payload({
            'ok': False,
            'configured': False,
            'status': 'error',
            'message': f'内网文档监控区域读取失败：{exc}',
            'windowDays': WINDOW_DAYS,
            'events': [],
            'fileCount': 0,
            'lastSuccessAt': None,
        })


def migration_plan() -> dict:
    return plan()
