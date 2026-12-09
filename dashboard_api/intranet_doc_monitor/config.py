"""Load monitor settings from a protected env file. Never log secrets."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_BASE_URL = 'https://db.hec-china.com:30179'
DEFAULT_ROOT_FOLDER_ID = '28002'
DEFAULT_ROOT_FOLDER_NAME = '体管通字（核电）'
DEFAULT_ENV_FILE = '/etc/nqd-intranet-doc-monitor.env'
DEFAULT_TIMEOUT_SECONDS = 30
DEFAULT_MAX_RETRIES = 2
DEFAULT_REQUEST_INTERVAL_SECONDS = 0.35
ALLOWED_HOSTS = frozenset({'db.hec-china.com'})


@dataclass(frozen=True)
class MonitorConfig:
    base_url: str
    account: str
    password: str
    root_folder_id: str
    root_folder_name: str
    ca_bundle: str | None
    timeout_seconds: float
    max_retries: int
    request_interval_seconds: float
    env_file: Path
    configured: bool
    missing: tuple[str, ...]


def env_file_path() -> Path:
    raw = os.environ.get('NQD_INTRANET_DOC_MONITOR_ENV', '').strip()
    if raw:
        path = Path(raw)
        return path if path.is_absolute() else Path.cwd() / path
    return Path(DEFAULT_ENV_FILE)


def parse_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        values[key.strip()] = value.strip().strip('"\'')
    return values


def _host_allowed(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme != 'https':
        return False
    host = (parsed.hostname or '').lower()
    return host in ALLOWED_HOSTS


def credentials_configured(env_path: Path | None = None) -> bool:
    """True when account+password exist in the protected env file and/or process env.

    Used by the dashboard API (which does not load the collector EnvironmentFile via systemd).
    Reads the file from disk when present; never returns secret values.
    """
    path = Path(env_path) if env_path is not None else env_file_path()
    file_values = parse_env_file(path) if path.is_file() else {}
    account = (os.environ.get('NQD_INTRANET_DOC_ACCOUNT') or file_values.get('NQD_INTRANET_DOC_ACCOUNT') or '').strip()
    password = (os.environ.get('NQD_INTRANET_DOC_PASSWORD') or file_values.get('NQD_INTRANET_DOC_PASSWORD') or '').strip()
    return bool(account and password)


def load_config(env_path: Path | None = None) -> MonitorConfig:
    path = Path(env_path) if env_path is not None else env_file_path()
    file_values = parse_env_file(path) if path.is_file() else {}

    def get(key: str, default: str = '') -> str:
        return (os.environ.get(key) or file_values.get(key) or default).strip()

    base_url = get('NQD_INTRANET_DOC_BASE_URL', DEFAULT_BASE_URL).rstrip('/')
    account = get('NQD_INTRANET_DOC_ACCOUNT')
    password = get('NQD_INTRANET_DOC_PASSWORD')
    root_folder_id = get('NQD_INTRANET_DOC_ROOT_FOLDER_ID', DEFAULT_ROOT_FOLDER_ID)
    root_folder_name = get('NQD_INTRANET_DOC_ROOT_FOLDER_NAME', DEFAULT_ROOT_FOLDER_NAME)
    ca_bundle = get('NQD_INTRANET_DOC_CA_BUNDLE') or None
    timeout = float(get('NQD_INTRANET_DOC_TIMEOUT_SECONDS', str(DEFAULT_TIMEOUT_SECONDS)))
    retries = int(get('NQD_INTRANET_DOC_MAX_RETRIES', str(DEFAULT_MAX_RETRIES)))
    interval = float(get('NQD_INTRANET_DOC_REQUEST_INTERVAL', str(DEFAULT_REQUEST_INTERVAL_SECONDS)))

    missing: list[str] = []
    if not path.is_file() and not (account and password):
        missing.append('env_file')
    if not account:
        missing.append('account')
    if not password:
        missing.append('password')
    if not root_folder_id:
        missing.append('root_folder_id')
    if not _host_allowed(base_url):
        missing.append('base_url')

    configured = not missing
    return MonitorConfig(
        base_url=base_url,
        account=account,
        password=password,
        root_folder_id=root_folder_id,
        root_folder_name=root_folder_name,
        ca_bundle=ca_bundle,
        timeout_seconds=timeout,
        max_retries=max(0, retries),
        request_interval_seconds=max(0.0, interval),
        env_file=path,
        configured=configured,
        missing=tuple(missing),
    )


def redact_error(message: str) -> str:
    """Strip likely secrets from error text before persistence or logs."""
    text = str(message or '').replace('\n', ' ').strip()
    cfg = load_config()
    for secret in (cfg.password, cfg.account):
        if secret and secret in text:
            text = text.replace(secret, '***')
    if len(text) > 400:
        text = text[:400] + '…'
    return text or 'unknown error'
