"""Read-only overview payload for the dashboard. Never triggers a crawl."""
from __future__ import annotations

from .config import credentials_configured, env_file_path
from .status import build_sidebar_status
from .store import WINDOW_DAYS, connect, db_path, get_status, list_recent_events, plan

_SECRET_KEYS = frozenset({
    'account', 'password', 'token', 'cookie', 'authorization',
    'NQD_INTRANET_DOC_ACCOUNT', 'NQD_INTRANET_DOC_PASSWORD',
})


def _public_payload(payload: dict) -> dict:
    return {key: value for key, value in payload.items() if key not in _SECRET_KEYS}


def get_overview_section() -> dict:
    """Overview rename table + nested sidebar health. Failures must not break AE/CGN."""
    try:
        path = db_path()
        creds_ok = credentials_configured()
        env_path = str(env_file_path())
        health = build_sidebar_status()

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
                    message = '基线已建立，近 7 天暂无新增或名称变更（每文件仅展示最新一次发现）'
                elif baseline:
                    added_n = sum(1 for item in events if item.get('eventType') == 'added')
                    rename_n = sum(1 for item in events if item.get('eventType') != 'added')
                    message = (
                        f'近 {WINDOW_DAYS} 天 {len(events)} 个文件有更新'
                        f'（新增 {added_n} / 改名 {rename_n}；每文件仅最新一次发现）'
                    )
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
                    'events': events,
                    'fileCount': status.get('fileCount') or 0,
                    'folderCount': status.get('folderCount') or 0,
                    'lastSuccessAt': status.get('lastSuccessAt'),
                    'lastAttemptAt': status.get('lastAttemptAt'),
                    'baselineReady': bool(baseline),
                    'credentialsFile': env_path,
                    'health': health,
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
                'health': health,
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
            'health': health,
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
            'health': {
                'ok': False,
                'state': 'api_error',
                'label': '内网文档采集异常',
                'reason': '状态接口不可用',
                'detail': str(exc),
            },
        })


def get_health_only() -> dict:
    """Lightweight sidebar poll endpoint body."""
    return _public_payload(build_sidebar_status())


def migration_plan() -> dict:
    return plan()
